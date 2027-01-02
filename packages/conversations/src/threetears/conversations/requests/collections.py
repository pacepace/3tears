"""
the production tier: requests, answers and deliveries in three 3tears collections.

:class:`CollectionRequestStore` implements
:class:`~threetears.conversations.requests.store.RequestStore` over
:class:`ConversationRequestsCollection`, :class:`RequestAnswersCollection` and
:class:`RequestDeliveriesCollection`, each a ``SchemaBackedCollection``
partitioned on ``customer_id``. a consumer runs it against its own database:
the tables come from :func:`~threetears.conversations.requests.migrations.register_requests`.

how the store's guarantees are met here:

- **compare-and-set.** requests and deliveries are fenced on ``date_updated``
  (``cas_column``). a change is saved through ``save_entity`` with the version it
  was read at as the fence; a write that lost raises
  :class:`~threetears.core.exceptions.ConcurrentModificationError`, which the
  store turns into :class:`StaleRequestError`. the fence needs a write-through
  collection: a deferred flush would replay the write without it.
- **one answer per answerer per revision.** an answer's id is derived from the
  request, the answerer and the revision it answers, and the answers table
  inserts with a plain ``INSERT``: the primary key refuses a second answer from
  the same answerer to the same revision, however close the two. a reopen bumps
  the revision, so the answerer answers again without rewriting the old answer.
- **one pending request per key.** a write that would leave a request with a ``dedupe_key`` pending and unclosed
  (recording it, or reopening it) is refused by the partial unique index ``uq_conv_requests_unclosed_dedupe`` (v005)
  while another with the same key is pending and unclosed in the tenant, however close the two; the store reads that
  one back and raises :class:`~threetears.conversations.requests.store.DuplicatePendingError` naming it. a closed
  request stays pending but holds no key.
- **a request lands whole.** ``insert`` writes the request and its delivery rows in one transaction, the caller's
  (``conn``) or one of its own on a pooled connection: a refused row leaves none of them.
- **an answer and the reading it was given from.** ``add_answer`` handed ``read`` saves the copy, fenced on its version,
  in the answer's transaction or savepoint: a copy that changed stores no answer, a refused answer leaves the copy.
- **joining a caller's transaction.** handed ``conn``, ``insert``, ``replace`` and ``add_answer`` write on it
  through ``save_entity(conn=)``, and ``get`` and ``answers`` read on it, so the caller's transaction sees its
  own uncommitted request and answer. the writes the database may refuse (a duplicate pending key, on an insert
  or on a write that leaves a keyed request pending; a second answer) run in a savepoint (a nested
  ``CallerTransaction``), so the refusal rolls back that write and leaves the caller's transaction usable.
- **lists** (a conversation's open requests, due requests, a dead sender's
  claims) read L3 directly and are not cached, as every scan in the family does.
- **fresh reads.** ``get`` reloads the row from L3: the broker decides on it, and
  in a consumer of several processes another one's write may have left this
  process's L1 copy stale (the CAS would still refuse a stale write, but a
  reopen or a close could pass on a re-read that is itself stale).
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any, Final
from uuid import NAMESPACE_URL, UUID, uuid5

import asyncpg

from threetears.conversations.requests.model import (
    Address,
    Answer,
    AnswerShape,
    ConversationRequest,
    Delivery,
    DeliveryStatus,
    OnTimeout,
    Recipient,
    RequestKind,
    RequestStatus,
)
from threetears.conversations.requests.store import (
    ConversationGate,
    DuplicatePendingError,
    StaleRequestError,
    StoredNotice,
    duplicate_pending,
)
from threetears.conversations.requests.forgetting import answer_without_words, request_without_words
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.flush import WriteBuffer
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import (
    BOOL_TYPE,
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    Index as SchemaIndex,
    SchemaBackedCollection,
    TableSchema,
)
from threetears.core.config import CoreConfig
from threetears.core.eviction import Declared, Policy
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import ConcurrentModificationError
from threetears.core.keyed import (
    AnyOf,
    Fragment,
    Sort,
    keyset_page,
    keyset_rows,
    latest_per_key,
    read_row,
    read_step,
    update_keyed,
)
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.observe import get_logger

__all__ = [
    "CollectionRequestStore",
    "ConversationRequestsCollection",
    "RequestAnswersCollection",
    "RequestDeliveriesCollection",
]

log = get_logger(__name__)

#: the request table.
REQUESTS_TABLE: Final[str] = "conversation_requests"

#: the answers table.
ANSWERS_TABLE: Final[str] = "conversation_request_answers"

#: the delivery ledger table.
DELIVERIES_TABLE: Final[str] = "conversation_request_deliveries"

#: the waiting rows :meth:`CollectionRequestStore.ready_deliveries` reads a statement. a recipient rarely has more
#: waiting; a conversation with more held back is read past a page at a time, so it never hides another's rows
READY_PAGE: Final[int] = 200

#: the partial unique index that keeps one pending, unclosed request per ``(customer_id, dedupe_key)`` (v005).
PENDING_DEDUPE_INDEX: Final[str] = "uq_conv_requests_unclosed_dedupe"


def _refused_by(exc: asyncpg.UniqueViolationError, index: str) -> bool:
    """whether a unique violation is ``index`` refusing the row.

    Postgres names the index in ``constraint_name``; YugabyteDB raises the violation without it, and its message names
    the index, quoted, as Postgres's does.

    :param exc: the violation
    :ptype exc: asyncpg.UniqueViolationError
    :param index: the unique index's name
    :ptype index: str
    :return: ``True`` only for a refusal by ``index``
    :rtype: bool
    """
    if exc.constraint_name is not None:
        return bool(exc.constraint_name == index)
    return f'"{index}"' in str(exc)


class _RequestRow(BaseEntity):
    """one ``conversation_requests`` row; read through :meth:`BaseEntity.to_dict`."""

    primary_key_field: str = "request_id"


class _AnswerRow(BaseEntity):
    """one ``conversation_request_answers`` row."""

    primary_key_field: str = "answer_id"


class _DeliveryRow(BaseEntity):
    """one ``conversation_request_deliveries`` row."""

    primary_key_field: str = "recipient"


class _RequestCollectionBase(SchemaBackedCollection[Any]):
    """the shared constructor: an asyncpg pool bound to the consumer's schema, like every sibling."""

    def __init__(
        self,
        registry: CollectionRegistry,
        config: CoreConfig,
        postgres_pool: Any,
        nats_client: Any = None,
        write_buffer: WriteBuffer | None = None,
    ) -> None:
        """
        initialize the collection and register it with the registry.

        :param registry: shared collection registry
        :ptype registry: CollectionRegistry
        :param config: core config driving flush behaviour
        :ptype config: CoreConfig
        :param postgres_pool: asyncpg pool bound to the schema holding the tables
        :ptype postgres_pool: Any
        :param nats_client: optional connected NATS client
        :ptype nats_client: Any
        :param write_buffer: optional shared write buffer
        :ptype write_buffer: WriteBuffer | None
        """
        super().__init__(registry, config, nats_client, write_buffer)
        self.l3_pool = postgres_pool

    def coerced(self, rows: Iterable[Any]) -> list[dict[str, Any]]:
        """
        rows read from L3 by a keyed helper, coerced as the tiers store them; nothing is cached.

        a row read by a listing can be older than a write that landed after the query, so it is not
        put in L1 or L2; the next by-key read caches under the key's fence instead.

        :param rows: the rows the helper answered
        :ptype rows: Iterable[Any]
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        return [self._coerce_row(dict(row)) for row in rows]


class ConversationRequestsCollection(_RequestCollectionBase):
    """three-tier collection over ``conversation_requests``, fenced on ``date_updated``."""

    tenancy = TENANT_BY_SCHEMA
    primary_key_column: str | tuple[str, ...] = ("customer_id", "request_id")
    schema = TableSchema(
        name=REQUESTS_TABLE,
        primary_key=("customer_id", "request_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("request_id", UUID_TYPE),
            Column("kind", STRING_TYPE, immutable=True),
            Column("status", STRING_TYPE),
            Column("conversation_id", UUID_TYPE, nullable=True, immutable=True),
            Column("interrupt_id", STRING_TYPE, nullable=True, immutable=True),
            Column("asker", STRING_TYPE, immutable=True),
            Column("to_addresses", JSONB_TYPE, immutable=True),
            Column("recipients", JSONB_TYPE, immutable=True),
            Column("policy", STRING_TYPE, immutable=True),
            Column("policy_args", JSONB_TYPE, immutable=True),
            Column("allow_agent_approvers", BOOL_TYPE, immutable=True),
            Column("never_skippable", BOOL_TYPE, immutable=True),
            Column("answer_shape", JSONB_TYPE, immutable=True),
            Column("payload", JSONB_TYPE, immutable=True),
            # the app's own fields: changed after recording through RequestBroker.update_details
            Column("details", JSONB_TYPE, nullable=True),
            Column("held", BOOL_TYPE, immutable=True),
            Column("made_against", JSONB_TYPE, nullable=True, immutable=True),
            Column("outcome", JSONB_TYPE, nullable=True),
            Column("auto_approved", BOOL_TYPE, immutable=True),
            Column("yolo_by", STRING_TYPE, nullable=True, immutable=True),
            Column("expires_at", DATETIMETZ_TYPE, nullable=True, immutable=True),
            Column("on_timeout", STRING_TYPE, immutable=True),
            Column("settled_by", STRING_TYPE, nullable=True),
            Column("date_settled", DATETIMETZ_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
            # v002 adds these two NOT NULL with a default, so rows written before it read 0 and [];
            # the declaration carries the same defaults so it is the migrated table
            Column("revision", INT_TYPE, server_default="0"),  # v002
            Column("closers", JSONB_TYPE, immutable=True, server_default="'[]'::jsonb"),  # v002
            Column("closed_by", STRING_TYPE, nullable=True),  # v002
            Column("date_closed", DATETIMETZ_TYPE, nullable=True),  # v002
            Column("close_note", STRING_TYPE, nullable=True),  # v002
            Column("dedupe_key", STRING_TYPE, nullable=True, immutable=True),  # v004
            Column("asker_inbox", STRING_TYPE, nullable=True, immutable=True),  # v007
            Column("date_words_gone", DATETIMETZ_TYPE, nullable=True),  # v007
        ],
        cas_column="date_updated",
        indexes=(
            SchemaIndex("idx_conv_requests_open", "customer_id", "conversation_id", "status"),
            SchemaIndex("idx_conv_requests_due", "status", "expires_at"),
            SchemaIndex("idx_conv_requests_addressed", "customer_id", "status", "date_created", "request_id"),  # v003
            SchemaIndex(
                "idx_conv_requests_asked",
                "customer_id",
                "asker",
                "date_created",
                "request_id",
                where="status = 'pending'",
            ),  # v007
            SchemaIndex(
                "idx_conv_requests_words",
                "date_settled",
                "customer_id",
                "request_id",
                where="date_settled IS NOT NULL AND date_words_gone IS NULL",
                asc=("date_settled",),
            ),  # v007
            SchemaIndex(
                "idx_conv_requests_in_conversation", "customer_id", "conversation_id", "date_created", "request_id"
            ),  # v008
            SchemaIndex(
                PENDING_DEDUPE_INDEX,
                "customer_id",
                "dedupe_key",
                unique=True,
                where="status = 'pending' AND dedupe_key IS NOT NULL AND closed_by IS NULL",
            ),  # v005
        ),
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """
        the table.

        :return: ``"conversation_requests"``
        :rtype: str
        """
        return REQUESTS_TABLE

    @property
    def entity_class(self) -> type[BaseEntity]:
        """
        the row entity.

        :return: the request row class
        :rtype: type[BaseEntity]
        """
        return _RequestRow


class RequestAnswersCollection(_RequestCollectionBase):
    """three-tier collection over ``conversation_request_answers``: append-only, one row per answerer."""

    tenancy = TENANT_BY_SCHEMA
    primary_key_column: str | tuple[str, ...] = ("customer_id", "request_id", "answer_id")
    schema = TableSchema(
        name=ANSWERS_TABLE,
        primary_key=("customer_id", "request_id", "answer_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("request_id", UUID_TYPE),
            Column("answer_id", UUID_TYPE),
            Column("answerer", STRING_TYPE, immutable=True),
            Column("fills", STRING_TYPE, immutable=True),
            Column("proved_by", STRING_TYPE, immutable=True),
            Column("decisions", JSONB_TYPE, nullable=True, immutable=True),
            Column("value", JSONB_TYPE, nullable=True, immutable=True),
            Column("text", STRING_TYPE, nullable=True, immutable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            # v002 adds it NOT NULL DEFAULT 0, so answers written before it read revision 0
            Column("revision", INT_TYPE, immutable=True, server_default="0"),  # v002
            Column("details", JSONB_TYPE, nullable=True, immutable=True),  # v002
        ],
        on_conflict="raise",
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """
        the table.

        :return: ``"conversation_request_answers"``
        :rtype: str
        """
        return ANSWERS_TABLE

    @property
    def entity_class(self) -> type[BaseEntity]:
        """
        the row entity.

        :return: the answer row class
        :rtype: type[BaseEntity]
        """
        return _AnswerRow


class RequestDeliveriesCollection(_RequestCollectionBase):
    """three-tier collection over ``conversation_request_deliveries``, fenced on ``date_updated``."""

    tenancy = TENANT_BY_SCHEMA
    primary_key_column: str | tuple[str, ...] = ("customer_id", "request_id", "recipient")
    schema = TableSchema(
        name=DELIVERIES_TABLE,
        primary_key=("customer_id", "request_id", "recipient"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("request_id", UUID_TYPE),
            Column("recipient", STRING_TYPE),
            Column("status", STRING_TYPE),
            Column("claimed_by", STRING_TYPE, nullable=True),
            Column("channel", STRING_TYPE, nullable=True),
            Column("date_claimed", DATETIMETZ_TYPE, nullable=True),
            Column("date_sent", DATETIMETZ_TYPE, nullable=True),
            Column("date_read", DATETIMETZ_TYPE, nullable=True),
            Column("failure", STRING_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
            Column("conversation_id", UUID_TYPE, nullable=True, immutable=True),  # v006
            Column("handover", INT_TYPE, server_default="0"),  # v006
            Column("confirm_by", DATETIMETZ_TYPE, nullable=True),  # v006
            Column("taken_by", STRING_TYPE, nullable=True),  # v007
            Column("recipient_customer_id", UUID_TYPE, nullable=True, immutable=True),  # v007
            Column("needs_answer", BOOL_TYPE, nullable=True, immutable=True),  # v007
            Column("attempts", INT_TYPE, nullable=True),  # v007
            Column("look_at", DATETIMETZ_TYPE, nullable=True),  # v007
            Column("told", STRING_TYPE, nullable=True),  # v007
        ],
        cas_column="date_updated",
        # a pod hearing that a row changed knows from it whether there is anything for its recipient's stream to do
        invalidation_columns=("status",),
        indexes=(
            SchemaIndex("idx_conv_request_deliveries_claimed", "status", "claimed_by"),
            SchemaIndex("idx_conv_request_deliveries_pending", "status", "date_updated"),  # v003
            SchemaIndex(
                "idx_conv_request_deliveries_unread", "customer_id", "recipient", "status", "date_sent"
            ),  # v003
            SchemaIndex(
                "idx_conv_request_deliveries_waiting",
                "recipient",
                "date_created",
                "customer_id",
                "request_id",
                where="status IN ('pending', 'claimed')",
            ),  # v006
            SchemaIndex(
                "idx_conv_request_deliveries_taken",
                "recipient",
                "date_created",
                "customer_id",
                "request_id",
                where="taken_by IS NOT NULL AND status IN ('claimed', 'sent')",
            ),  # v007
            SchemaIndex(
                "idx_conv_request_deliveries_takers",
                "recipient",
                "conversation_id",
                "date_sent",
                where="taken_by IS NOT NULL AND date_sent IS NOT NULL",
            ),  # v007
            SchemaIndex(
                "idx_conv_request_deliveries_silent",
                "look_at",
                "customer_id",
                "request_id",
                "recipient",
                asc=("look_at",),
                where="look_at IS NOT NULL",
            ),  # v007
        ),
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """
        the table.

        :return: ``"conversation_request_deliveries"``
        :rtype: str
        """
        return DELIVERIES_TABLE

    @property
    def entity_class(self) -> type[BaseEntity]:
        """
        the row entity.

        :return: the delivery row class
        :rtype: type[BaseEntity]
        """
        return _DeliveryRow


#: every column of each table, as its keyed reads select them
_REQUEST_COLUMNS: Final[tuple[str, ...]] = tuple(
    column.name for column in ConversationRequestsCollection.schema.columns
)
#: what changes of a request, and of an answer, when its words go
_WORDS_OF_A_REQUEST: Final[tuple[str, ...]] = (
    "payload",
    "answer_shape",
    "details",
    "made_against",
    "outcome",
    "close_note",
    "date_words_gone",
    "date_updated",
)
_WORDS_OF_AN_ANSWER: Final[tuple[str, ...]] = ("decisions", "value", "text", "details")
_ANSWER_COLUMNS: Final[tuple[str, ...]] = tuple(column.name for column in RequestAnswersCollection.schema.columns)
_DELIVERY_COLUMNS: Final[tuple[str, ...]] = tuple(column.name for column in RequestDeliveriesCollection.schema.columns)


def _request_row(request: ConversationRequest) -> dict[str, Any]:
    """
    a request as its table row.

    :param request: the request
    :ptype request: ConversationRequest
    :return: the row
    :rtype: dict[str, Any]
    """
    return {
        "customer_id": request.customer_id,
        "request_id": request.request_id,
        "kind": request.kind.value,
        "status": request.status.value,
        "conversation_id": request.conversation_id,
        "interrupt_id": request.interrupt_id,
        "asker": str(request.asker),
        "to_addresses": [str(address) for address in request.to],
        "recipients": [recipient.to_json() for recipient in request.recipients],
        "policy": request.policy,
        "policy_args": dict(request.policy_args),
        "allow_agent_approvers": request.allow_agent_approvers,
        "never_skippable": request.never_skippable,
        "answer_shape": request.answer_shape.to_json(),
        "payload": dict(request.payload),
        "details": dict(request.details),
        "held": request.held,
        "made_against": {"value": request.made_against} if request.made_against is not None else None,
        "outcome": dict(request.outcome) if request.outcome is not None else None,
        "auto_approved": request.auto_approved,
        "yolo_by": str(request.yolo_by) if request.yolo_by is not None else None,
        "expires_at": request.expires_at,
        "on_timeout": request.on_timeout.value,
        "settled_by": request.settled_by,
        "date_settled": request.date_settled,
        "date_created": request.date_created,
        "date_updated": request.version,
        "revision": request.revision,
        "closers": [str(address) for address in request.closers],
        "closed_by": str(request.closed_by) if request.closed_by is not None else None,
        "date_closed": request.date_closed,
        "close_note": request.close_note,
        "dedupe_key": request.dedupe_key,
        "asker_inbox": str(request.asker_inbox) if request.asker_inbox is not None else None,
        "date_words_gone": request.date_words_gone,
    }


def _request_of(row: dict[str, Any]) -> ConversationRequest:
    """
    a table row as a request.

    :param row: the row
    :ptype row: dict[str, Any]
    :return: the request
    :rtype: ConversationRequest
    """
    made_against = row.get("made_against")
    yolo_by = row.get("yolo_by")
    closed_by = row.get("closed_by")
    asker_inbox = row.get("asker_inbox")
    return ConversationRequest(
        customer_id=UUID(str(row["customer_id"])),
        request_id=UUID(str(row["request_id"])),
        kind=RequestKind(row["kind"]),
        status=RequestStatus(row["status"]),
        asker=Address.parse(row["asker"]),
        to=tuple(Address.parse(str(text)) for text in row.get("to_addresses") or ()),
        recipients=tuple(Recipient.from_json(item) for item in row.get("recipients") or ()),
        policy=row["policy"],
        policy_args=dict(row.get("policy_args") or {}),
        answer_shape=AnswerShape.from_json(row["answer_shape"]),
        payload=dict(row.get("payload") or {}),
        conversation_id=UUID(str(row["conversation_id"])) if row.get("conversation_id") else None,
        interrupt_id=row.get("interrupt_id"),
        allow_agent_approvers=bool(row.get("allow_agent_approvers")),
        never_skippable=bool(row.get("never_skippable")),
        details=dict(row.get("details") or {}),
        held=bool(row.get("held")),
        made_against=made_against.get("value") if isinstance(made_against, dict) else None,
        outcome=row.get("outcome"),
        auto_approved=bool(row.get("auto_approved")),
        yolo_by=Address.parse(yolo_by) if yolo_by else None,
        expires_at=row.get("expires_at"),
        on_timeout=OnTimeout(row["on_timeout"]),
        settled_by=row.get("settled_by"),
        date_settled=row.get("date_settled"),
        date_created=row["date_created"],
        version=row["date_updated"],
        revision=int(row.get("revision") or 0),
        closers=tuple(Address.parse(str(text)) for text in row.get("closers") or ()),
        closed_by=Address.parse(closed_by) if closed_by else None,
        date_closed=row.get("date_closed"),
        close_note=row.get("close_note"),
        dedupe_key=row.get("dedupe_key"),
        asker_inbox=Address.parse(asker_inbox) if asker_inbox else None,
        date_words_gone=row.get("date_words_gone"),
    )


def _answer_row(answer: Answer) -> dict[str, Any]:
    """
    an answer as its table row.

    :param answer: the answer
    :ptype answer: Answer
    :return: the row
    :rtype: dict[str, Any]
    """
    return {
        "customer_id": answer.customer_id,
        "request_id": answer.request_id,
        "answer_id": answer.answer_id,
        "answerer": str(answer.answerer),
        "fills": str(answer.fills),
        "proved_by": answer.proved_by,
        "decisions": [dict(item) for item in answer.decisions] if answer.decisions is not None else None,
        "value": {"value": answer.value} if answer.value is not None else None,
        "text": answer.text,
        "date_created": answer.date_created,
        "revision": answer.revision,
        "details": dict(answer.details) if answer.details else None,
    }


def _answer_of(row: dict[str, Any]) -> Answer:
    """
    a table row as an answer.

    :param row: the row
    :ptype row: dict[str, Any]
    :return: the answer
    :rtype: Answer
    """
    decisions = row.get("decisions")
    value = row.get("value")
    return Answer(
        customer_id=UUID(str(row["customer_id"])),
        request_id=UUID(str(row["request_id"])),
        answer_id=UUID(str(row["answer_id"])),
        answerer=Address.parse(row["answerer"]),
        fills=Address.parse(row["fills"]),
        proved_by=row["proved_by"],
        decisions=tuple(dict(item) for item in decisions) if decisions is not None else None,
        value=value.get("value") if isinstance(value, dict) else None,
        text=row.get("text"),
        date_created=row["date_created"],
        revision=int(row.get("revision") or 0),
        details=dict(row.get("details") or {}),
    )


def _delivery_row(delivery: Delivery, *, date_created: datetime, conversation_id: UUID | None) -> dict[str, Any]:
    """
    a delivery as its table row.

    :param delivery: the delivery
    :ptype delivery: Delivery
    :param date_created: when the row was first written
    :ptype date_created: datetime
    :param conversation_id: the request's conversation
    :ptype conversation_id: UUID | None
    :return: the row
    :rtype: dict[str, Any]
    """
    return {
        "customer_id": delivery.customer_id,
        "request_id": delivery.request_id,
        "recipient": str(delivery.recipient),
        "status": delivery.status.value,
        "claimed_by": delivery.claimed_by,
        "channel": delivery.channel,
        "date_claimed": delivery.date_claimed,
        "date_sent": delivery.date_sent,
        "date_read": delivery.date_read,
        "failure": delivery.failure,
        "date_created": date_created,
        "date_updated": delivery.version,
        "conversation_id": conversation_id,
        "handover": delivery.handover,
        "confirm_by": delivery.confirm_by,
        "taken_by": str(delivery.taken_by) if delivery.taken_by is not None else None,
        "recipient_customer_id": delivery.recipient_customer_id,
        "needs_answer": delivery.needs_answer,
        "attempts": delivery.attempts,
        "look_at": delivery.look_at,
        "told": delivery.told,
    }


def _read_in(customer_id: UUID) -> Fragment:
    """
    the delivery rows whose recipient is in a tenant. a row that names none was written when the two were always one.

    :param customer_id: the recipient's tenant
    :ptype customer_id: UUID
    :return: the condition
    :rtype: Fragment
    """
    return Fragment('COALESCE(t."recipient_customer_id", t."customer_id") = $1', (customer_id,))


def _in_lane(recipient: Address, asking: bool) -> Fragment:
    """
    a recipient's waiting rows of the conversations in which a question waits, or of all the others.

    a row of no conversation is one by itself. one that does not say whether it needs an answer is taken to.

    :param recipient: whose rows
    :ptype recipient: Address
    :param asking: the conversations in which a question waits, or the others
    :ptype asking: bool
    :return: the condition
    :rtype: Fragment
    """
    asks = (
        '(COALESCE(t."needs_answer", TRUE) OR t."conversation_id" IN ('
        'SELECT q."conversation_id" FROM conversation_request_deliveries q WHERE q."recipient" = $1'
        " AND q.\"status\" IN ('pending', 'claimed') AND COALESCE(q.\"needs_answer\", TRUE)))"
    )
    # no conversation to look for, or a question of none in the list, makes the second half unknown and not false
    return Fragment(asks if asking else f"NOT COALESCE({asks}, FALSE)", (str(recipient),))


def _delivery_of(row: dict[str, Any]) -> Delivery:
    """
    a table row as a delivery.

    :param row: the row
    :ptype row: dict[str, Any]
    :return: the delivery
    :rtype: Delivery
    """
    conversation_id, taken_by = row.get("conversation_id"), row.get("taken_by")
    recipient_customer_id = row.get("recipient_customer_id")
    return Delivery(
        customer_id=UUID(str(row["customer_id"])),
        request_id=UUID(str(row["request_id"])),
        recipient=Address.parse(row["recipient"]),
        status=DeliveryStatus(row["status"]),
        claimed_by=row.get("claimed_by"),
        channel=row.get("channel"),
        date_claimed=row.get("date_claimed"),
        date_sent=row.get("date_sent"),
        date_read=row.get("date_read"),
        failure=row.get("failure"),
        version=row["date_updated"],
        handover=int(row.get("handover") or 0),
        confirm_by=row.get("confirm_by"),
        conversation_id=UUID(str(conversation_id)) if conversation_id else None,
        taken_by=Address.parse(taken_by) if taken_by else None,
        recipient_customer_id=UUID(str(recipient_customer_id)) if recipient_customer_id else None,
        needs_answer=row.get("needs_answer"),
        attempts=int(row.get("attempts") or 0),
        look_at=row.get("look_at"),
        told=row.get("told"),
    )


def answer_id_for(request_id: UUID, answerer: Address, revision: int = 0) -> UUID:
    """
    the one id an answerer's answer to one revision of a request can have.

    revision 0 keeps the id the pair always had, so answers stored before
    revisions existed keep theirs.

    :param request_id: the request
    :ptype request_id: UUID
    :param answerer: who answers
    :ptype answerer: Address
    :param revision: the revision answered
    :ptype revision: int
    :return: a name-based UUID of the request, answerer and revision
    :rtype: UUID
    """
    name = f"conversation-request:{request_id}:{answerer}"
    if revision:
        name += f":{revision}"
    return uuid5(NAMESPACE_URL, name)


class CollectionRequestStore:
    """the production :class:`~threetears.conversations.requests.store.RequestStore`.

    :param requests: the requests collection
    :ptype requests: ConversationRequestsCollection
    :param answers: the answers collection
    :ptype answers: RequestAnswersCollection
    :param deliveries: the deliveries collection
    :ptype deliveries: RequestDeliveriesCollection
    """

    def __init__(
        self,
        *,
        requests: ConversationRequestsCollection,
        answers: RequestAnswersCollection,
        deliveries: RequestDeliveriesCollection,
    ) -> None:
        """
        keep the collections.

        :param requests: the requests collection
        :ptype requests: ConversationRequestsCollection
        :param answers: the answers collection
        :ptype answers: RequestAnswersCollection
        :param deliveries: the deliveries collection
        :ptype deliveries: RequestDeliveriesCollection
        """
        self._requests = requests
        self._answers = answers
        self._deliveries = deliveries

    async def insert(self, request: ConversationRequest, deliveries: Sequence[Delivery], *, conn: Any = None) -> None:
        """
        store a new request and its delivery rows, all of them or none.

        on ``conn`` the rows are written in a savepoint of the caller's transaction: all of them land with it, and
        a refused row rolls back the savepoint alone. without ``conn`` they are written in a transaction of the
        store's own, on a connection from the pool, so a refused row (a duplicate pending key, a delivery row) leaves
        no row of the request behind.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: one row per recipient
        :ptype deliveries: Sequence[Delivery]
        :param conn: the connection of a ``CallerTransaction`` the rows join, or ``None`` for the pool
        :ptype conn: Any
        :return: nothing
        :rtype: None
        :raises DuplicatePendingError: when its ``dedupe_key`` is held by a pending request
        :raises StaleRequestError: when the key is taken
        """
        key = (request.customer_id, request.request_id)
        taken = (
            await self._requests.get(key)
            if conn is None
            else await self._requests.fetch_from_store_in_transaction(key, conn=conn)
        )
        if taken is not None:
            raise StaleRequestError(f"request {request.request_id} exists")
        try:
            async with self._together(conn) as joined:
                await self._write_new(request, deliveries, conn=joined)
        except asyncpg.UniqueViolationError as exc:
            raise await self._held_key(request, exc, conn=conn) from exc

    @asynccontextmanager
    async def _together(self, conn: Any) -> AsyncIterator[Any]:
        """
        write several rows, all of them or none: a savepoint of the caller's transaction, or one of the store's own.

        :param conn: the connection of a ``CallerTransaction``, or ``None`` for a connection from the pool
        :ptype conn: Any
        :return: the connection to write on
        :rtype: AsyncIterator[Any]
        """
        if conn is not None:
            async with CallerTransaction(conn):
                yield conn
        else:
            async with self._requests.required_l3_pool.acquire() as own, CallerTransaction(own):
                yield own

    async def _held_key(
        self, request: ConversationRequest, exc: asyncpg.UniqueViolationError, *, conn: Any
    ) -> DuplicatePendingError:
        """
        the refusal a write of ``request`` met in ``uq_conv_requests_unclosed_dedupe``, naming the request holding it.

        :param request: the request whose write was refused
        :ptype request: ConversationRequest
        :param exc: the violation
        :ptype exc: asyncpg.UniqueViolationError
        :param conn: the connection the write was made on (its savepoint rolled back), or ``None`` for the pool
        :ptype conn: Any
        :return: the error to raise
        :rtype: DuplicatePendingError
        :raises asyncpg.UniqueViolationError: ``exc`` itself, when another index refused the row
        """
        if not _refused_by(exc, PENDING_DEDUPE_INDEX) or request.dedupe_key is None:
            raise exc
        holder = await self.pending_with_key(request.customer_id, request.dedupe_key, conn=conn)
        return duplicate_pending(request.dedupe_key, holder)

    async def _write_new(self, request: ConversationRequest, deliveries: Sequence[Delivery], *, conn: Any) -> None:
        """
        write a new request's row, then its delivery rows.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: one row per recipient
        :ptype deliveries: Sequence[Delivery]
        :param conn: the connection of the transaction the rows join
        :ptype conn: Any
        :return: nothing
        :rtype: None
        """
        await self._requests.save_entity(self._requests.create(_request_row(request)), conn=conn)
        for delivery in deliveries:
            await self._deliveries.save_entity(
                self._deliveries.create(
                    _delivery_row(delivery, date_created=request.date_created, conversation_id=request.conversation_id)
                ),
                conn=conn,
            )

    async def pending_with_key(self, customer_id: UUID, dedupe_key: str, *, conn: Any = None) -> UUID | None:
        """
        the request pending and unclosed in the tenant under ``dedupe_key``, read through the index that keeps it one.

        how a refused ``duplicate_pending`` names the request in its way, and how an app finds the request it would
        have duplicated.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param dedupe_key: the key
        :ptype dedupe_key: str
        :param conn: a connection to read on (a caller's transaction's), or ``None`` for the pool
        :ptype conn: Any
        :return: its id, or ``None`` when none is pending
        :rtype: UUID | None
        """
        row = await read_row(
            conn if conn is not None else self._requests.required_l3_pool,
            REQUESTS_TABLE,
            by={"customer_id": customer_id, "dedupe_key": dedupe_key},
            columns=("request_id",),
            # literals, not parameters: the partial index's predicate is proved from them on every plan
            where=[Fragment(f"t.\"status\" = '{RequestStatus.PENDING.value}'"), Fragment('t."closed_by" IS NULL')],
        )
        return UUID(str(row["request_id"])) if row is not None else None

    async def get(self, customer_id: UUID, request_id: UUID, *, conn: Any = None) -> ConversationRequest | None:
        """
        read one request as L3 holds it now.

        every broker decision starts from this read (is it open, closed, settled), so it is
        never answered from a copy another process's write left stale in this one's L1: the
        row is found through the tiers, then reloaded from L3, which refreshes L1 too. on
        ``conn`` it is read as the caller's transaction sees it, its own uncommitted writes
        included, and nothing is cached.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param conn: the caller's transaction's connection, or ``None``
        :ptype conn: Any
        :return: the request, or ``None``
        :rtype: ConversationRequest | None
        """
        if conn is not None:
            row = await self._requests.fetch_from_store_in_transaction((customer_id, request_id), conn=conn)
            return _request_of(row) if row is not None else None
        entity = await self._requests.get((customer_id, request_id))
        if entity is None:
            return None
        await self._requests.reload_entity(entity)
        return _request_of(entity.to_dict())

    async def replace(
        self,
        request: ConversationRequest,
        *,
        expected: datetime,
        conn: Any = None,
        notice: StoredNotice | None = None,
    ) -> ConversationRequest:
        """
        compare-and-set one request on ``date_updated``.

        a write that leaves a keyed request pending can be refused by the pending-key index; on ``conn`` it runs in
        a savepoint, so the refusal rolls back that write alone and leaves the caller's transaction usable.

        :param request: the changed request
        :ptype request: ConversationRequest
        :param expected: the version it was read at
        :ptype expected: datetime
        :param conn: the connection of a ``CallerTransaction`` the write joins, or ``None`` for the pool
        :ptype conn: Any
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :return: the stored request
        :rtype: ConversationRequest
        :raises DuplicatePendingError: when it leaves the request pending while another pending request holds its
            ``dedupe_key``
        :raises StaleRequestError: when the stored version moved on
        """
        row = _request_row(request)
        keyed = request.dedupe_key is not None and request.status is RequestStatus.PENDING and not request.is_closed
        try:
            if notice is None and (conn is None or not keyed):
                version = await self._fenced_save(self._requests, row, expected, conn=conn)
            else:
                async with self._together(conn) as joined:
                    version = await self._fenced_save(self._requests, row, expected, conn=joined)
                    if notice is not None:
                        await self._write_new(notice.request, notice.deliveries, conn=joined)
        except asyncpg.UniqueViolationError as exc:
            raise await self._held_key(request, exc, conn=conn) from exc
        return replace(request, version=version)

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

        on ``conn`` the insert runs in a savepoint, so the table refusing a second answer leaves the caller's
        transaction usable.

        :param answer: the answer; its id is replaced by the answerer's one id for the request's revision
        :ptype answer: Answer
        :param conn: the connection of a ``CallerTransaction`` the write joins, or ``None`` for the pool
        :ptype conn: Any
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :param read: the inbox's copy it was given from, marked read, its ``version`` the one it was read at: stored with
            the answer or not at all; ``None`` for an answer given from no inbox
        :ptype read: Delivery | None
        :return: whether this answer was the one stored
        :rtype: bool
        :raises StaleRequestError: when the copy's stored version moved on; nothing is stored
        """
        answer_id = answer_id_for(answer.request_id, answer.answerer, answer.revision)
        held = await read_row(
            conn if conn is not None else self._answers.required_l3_pool,
            "conversation_request_answers",
            by={"customer_id": answer.customer_id, "request_id": answer.request_id, "answer_id": answer_id},
            columns=("answer_id",),
        )
        if held is not None:
            return False
        entity = self._answers.create(_answer_row(replace(answer, answer_id=answer_id)))
        row = None if read is None else await self._changed_row(read)  # before a transaction holds a connection
        try:
            if conn is None and notice is None and row is None:
                await self._answers.save_entity(entity)
            else:
                async with self._together(conn) as joined:
                    if read is not None and row is not None:
                        await self._fenced_save(self._deliveries, row, read.version, conn=joined)
                    await self._answers.save_entity(entity, conn=joined)
                    if notice is not None:
                        await self._write_new(notice.request, notice.deliveries, conn=joined)
        except asyncpg.UniqueViolationError:
            # the same answerer's other answer landed between the read and this insert
            return False
        return True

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
        rows = await keyset_rows(
            conn if conn is not None else self._answers.required_l3_pool,
            "conversation_request_answers",
            columns=_ANSWER_COLUMNS,
            by={"customer_id": customer_id, "request_id": request_id},
            order=[Sort("date_created", cast="timestamptz"), Sort("answer_id", cast="uuid")],
        )
        return [_answer_of(row) for row in self._answers.coerced(rows)]

    async def deliveries(self, customer_id: UUID, request_id: UUID) -> list[Delivery]:
        """
        a request's delivery rows, read from L3.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: the rows
        :rtype: list[Delivery]
        """
        rows = await keyset_rows(
            self._deliveries.required_l3_pool,
            "conversation_request_deliveries",
            columns=_DELIVERY_COLUMNS,
            by={"customer_id": customer_id, "request_id": request_id},
            order=[Sort("recipient")],
        )
        return [_delivery_of(row) for row in self._deliveries.coerced(rows)]

    async def replace_delivery(
        self, delivery: Delivery, *, expected: datetime, notice: StoredNotice | None = None
    ) -> Delivery:
        """
        compare-and-set one delivery row on ``date_updated``.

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
        row = await self._changed_row(delivery)
        if notice is None:
            version = await self._fenced_save(self._deliveries, row, expected)
        else:
            async with self._together(None) as joined:
                version = await self._fenced_save(self._deliveries, row, expected, conn=joined)
                await self._write_new(notice.request, notice.deliveries, conn=joined)
        return replace(delivery, version=version)

    async def _changed_row(self, delivery: Delivery) -> dict[str, Any]:
        """
        the whole row a changed delivery is written as, with what only the stored row holds.

        :param delivery: the changed delivery
        :ptype delivery: Delivery
        :return: the row
        :rtype: dict[str, Any]
        :raises StaleRequestError: when there is no such row any more
        """
        current = await self._deliveries.get((delivery.customer_id, delivery.request_id, str(delivery.recipient)))
        if current is None:
            raise StaleRequestError(f"delivery {delivery.request_id}/{delivery.recipient} is gone")
        held = current.to_dict()
        return _delivery_row(delivery, date_created=held["date_created"], conversation_id=held.get("conversation_id"))

    async def asked_by(self, customer_id: UUID, asker: Address) -> list[ConversationRequest]:
        """
        what somebody asked that is pending and not closed, oldest first, read from L3.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param asker: who asked
        :ptype asker: Address
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        rows = await keyset_rows(
            self._requests.required_l3_pool,
            "conversation_requests",
            columns=_REQUEST_COLUMNS,
            by={"customer_id": customer_id, "asker": str(asker)},
            # literals, not parameters: the partial index's predicate is proved from them on every plan
            where=[Fragment("t.\"status\" = 'pending'"), Fragment('t."closed_by" IS NULL')],
            order=[Sort("date_created", cast="timestamptz"), Sort("request_id", cast="uuid")],
        )
        return [_request_of(row) for row in self._requests.coerced(rows)]

    async def open_requests(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        *,
        statuses: Collection[RequestStatus] = (RequestStatus.PENDING,),
    ) -> list[ConversationRequest]:
        """
        a conversation's requests in these statuses, oldest first, read from L3.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param statuses: the statuses wanted; only pending by default
        :ptype statuses: Collection[RequestStatus]
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        rows = await keyset_rows(
            self._requests.required_l3_pool,
            "conversation_requests",
            columns=_REQUEST_COLUMNS,
            by={
                "customer_id": customer_id,
                "conversation_id": conversation_id,
                "status": AnyOf([status.value for status in statuses]),
            },
            order=[Sort("date_created", cast="timestamptz"), Sort("request_id", cast="uuid")],
        )
        return [_request_of(row) for row in self._requests.coerced(rows)]

    async def due(self, now: datetime, limit: int) -> list[ConversationRequest]:
        """
        pending requests past their time, earliest first, every tenant.

        :param now: the instant to compare against
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the due requests
        :rtype: list[ConversationRequest]
        """
        # every tenant on purpose: the expiry sweep settles whichever request is due first
        page = await keyset_page(
            self._requests.required_l3_pool,
            "conversation_requests",
            columns=_REQUEST_COLUMNS,
            by={"status": RequestStatus.PENDING.value},
            where=[Fragment('t."expires_at" <= $1', (now,)), Fragment('t."closed_by" IS NULL')],
            order=[
                Sort("expires_at", cast="timestamptz"),
                Sort("customer_id", cast="uuid"),
                Sort("request_id", cast="uuid"),
            ],
            limit=limit,
        )
        return [_request_of(row) for row in self._requests.coerced(page.rows)]

    async def addressed_to(
        self,
        customer_id: UUID,
        address: Address | None,
        statuses: Sequence[RequestStatus],
    ) -> list[ConversationRequest]:
        """
        the tenant's requests in these statuses that went to ``address``, oldest first, read from L3.

        a recipient is matched by the recorded expansion, so a person reached through a
        group finds the request; a ``right:`` address finds the requests sent to that right.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param address: the recipient, or ``None`` for every request in the tenant
        :ptype address: Address | None
        :param statuses: the statuses wanted
        :ptype statuses: Sequence[RequestStatus]
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        wanted = AnyOf([status.value for status in statuses])
        order = [Sort("date_created", cast="timestamptz"), Sort("request_id", cast="uuid")]
        if address is None:
            rows = await keyset_rows(
                self._requests.required_l3_pool,
                "conversation_requests",
                columns=_REQUEST_COLUMNS,
                by={"customer_id": customer_id, "status": wanted},
                order=order,
            )
        else:
            # sent as text and cast, so the match holds whether or not the pool has a jsonb codec
            rows = await keyset_rows(
                self._requests.required_l3_pool,
                "conversation_requests",
                columns=_REQUEST_COLUMNS,
                by={"customer_id": customer_id, "status": wanted},
                where=[Fragment('t."recipients" @> $1::text::jsonb', (json.dumps([{"address": str(address)}]),))],
                order=order,
            )
        return [_request_of(row) for row in self._requests.coerced(rows)]

    async def forget_words(
        self, before: datetime, limit: int, *, now: datetime, keep: Collection[str] = ()
    ) -> list[ConversationRequest]:
        """
        take away the words of requests that settled before an instant, the longest settled first, every tenant.

        each is changed with its answers in a transaction of its own, over the version read. a message that nobody has
        been given yet is left as it is: its words are still to be read.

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
        done: list[ConversationRequest] = []
        async with aclosing(self._with_words(before, limit)) as found:
            async for request, waits in found:
                if not waits and (left := await self.forget_words_of(request, now=now, keep=keep)) is not None:
                    done.append(left)
                if len(done) == limit:
                    break
        return done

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
        unread: list[ConversationRequest] = []
        async with aclosing(self._with_words(before, limit)) as found:
            async for request, waits in found:
                if waits:
                    unread.append(request)
                if len(unread) == limit:
                    break
        return unread

    async def _with_words(self, before: datetime, page_of: int) -> AsyncGenerator[tuple[ConversationRequest, bool]]:
        """
        the requests that settled before an instant and still have their words, the longest settled first.

        :param before: the instant
        :ptype before: datetime
        :param page_of: how many one statement reads
        :ptype page_of: int
        :return: each, and whether it is a message somebody was not given yet
        :rtype: AsyncGenerator[tuple[ConversationRequest, bool]]
        """
        cursor: str | None = None
        while True:
            # every tenant on purpose: one sweep takes whichever settled longest ago
            page = await keyset_page(
                self._requests.required_l3_pool,
                "conversation_requests",
                columns=_REQUEST_COLUMNS,
                by={},
                where=[
                    Fragment('t."date_settled" IS NOT NULL'),
                    Fragment('t."date_words_gone" IS NULL'),
                    Fragment('t."date_settled" < $1', (before,)),
                ],
                order=[
                    Sort("date_settled", cast="timestamptz"),
                    Sort("customer_id", cast="uuid"),
                    Sort("request_id", cast="uuid"),
                ],
                limit=page_of,
                cursor=cursor,
            )
            for request in map(_request_of, self._requests.coerced(page.rows)):
                waits = request.kind is RequestKind.MESSAGE and any(
                    copy.status in (DeliveryStatus.PENDING, DeliveryStatus.CLAIMED)
                    for copy in await self.deliveries(request.customer_id, request.request_id)
                )
                yield request, waits
            cursor = page.next_cursor
            if cursor is None:
                return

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
        :return: the request as it is now, or ``None`` when it was changed meanwhile; the next sweep looks again
        :rtype: ConversationRequest | None
        """
        key = (request.customer_id, request.request_id)
        without = request_without_words(request, now=now, keep=keep)
        left = _request_row(without)
        async with self._together(None) as conn:
            async with self._requests.bypassing_write(key, conn=conn):
                # cache-bypass: columns no other write may change; the row leaves every cache once it lands
                written = await update_keyed(
                    conn,
                    REQUESTS_TABLE,
                    values={name: left[name] for name in _WORDS_OF_A_REQUEST},
                    by={"customer_id": key[0], "request_id": key[1], "date_updated": request.version},
                )
            if written.count:
                for answer in await self.answers(*key, conn=conn):
                    kept = _answer_row(answer_without_words(answer))
                    async with self._answers.bypassing_write((*key, answer.answer_id), conn=conn):
                        # cache-bypass: as above
                        await update_keyed(
                            conn,
                            ANSWERS_TABLE,
                            values={name: kept[name] for name in _WORDS_OF_AN_ANSWER},
                            by={"customer_id": key[0], "request_id": key[1], "answer_id": answer.answer_id},
                        )
        return without if written.count else None

    async def claims_of(self, workers: Iterable[str]) -> list[Delivery]:
        """
        unsent rows claimed by any of ``workers``, read from L3.

        :param workers: sender ids
        :ptype workers: Iterable[str]
        :return: the claimed rows
        :rtype: list[Delivery]
        """
        names = sorted(set(workers))
        if not names:
            return []
        rows = await keyset_rows(
            self._deliveries.required_l3_pool,
            "conversation_request_deliveries",
            columns=_DELIVERY_COLUMNS,
            by={"status": DeliveryStatus.CLAIMED.value, "claimed_by": AnyOf(names)},
            order=[Sort("customer_id", cast="uuid"), Sort("request_id", cast="uuid"), Sort("recipient")],
        )
        return [_delivery_of(row) for row in self._deliveries.coerced(rows)]

    async def pending_deliveries(
        self,
        *,
        limit: int,
        recipient: Address | None = None,
        routed: Collection[str] | None = None,
        besides: Collection[str] = (),
    ) -> list[Delivery]:
        """
        rows no sender has taken yet, oldest first, read from L3.

        :param limit: the most to return
        :ptype limit: int
        :param recipient: only this recipient's, or ``None`` for everyone's
        :ptype recipient: Address | None
        :param routed: only rows for these addresses or address kinds (an address is ``kind:value``), or ``None``
            for any
        :ptype routed: Collection[str] | None
        :param besides: addresses left out of ``routed``: another path sends theirs
        :ptype besides: Collection[str]
        :return: the pending rows
        :rtype: list[Delivery]
        """
        # every tenant on purpose: a sender takes whichever row waits longest
        order = [
            Sort("date_updated", cast="timestamptz"),
            Sort("customer_id", cast="uuid"),
            Sort("request_id", cast="uuid"),
            Sort("recipient"),
        ]
        if recipient is None and routed is not None:
            page = await keyset_page(
                self._deliveries.required_l3_pool,
                "conversation_request_deliveries",
                columns=_DELIVERY_COLUMNS,
                by={"status": DeliveryStatus.PENDING.value},
                where=[
                    Fragment(
                        '(t."recipient" = ANY($1::text[]) OR split_part(t."recipient", \':\', 1) = ANY($1::text[]))',
                        (sorted(routed),),
                    ),
                    Fragment('NOT (t."recipient" = ANY($1::text[]))', (sorted(besides),)),
                ],
                order=order,
                limit=limit,
            )
        elif recipient is None:
            page = await keyset_page(
                self._deliveries.required_l3_pool,
                "conversation_request_deliveries",
                columns=_DELIVERY_COLUMNS,
                by={"status": DeliveryStatus.PENDING.value},
                order=order,
                limit=limit,
            )
        else:
            page = await keyset_page(
                self._deliveries.required_l3_pool,
                "conversation_request_deliveries",
                columns=_DELIVERY_COLUMNS,
                by={"status": DeliveryStatus.PENDING.value},
                where=[Fragment('t."recipient" = $1', (str(recipient),))],
                order=order,
                limit=limit,
            )
        return [_delivery_of(row) for row in self._deliveries.coerced(page.rows)]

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
        one recipient's rows that may be handed over now, in the order they were recorded, read from L3.

        a page after the first leaves out the conversations already held back, so a long conversation is not read
        through to find what waits behind it.

        :param recipient: whose rows
        :ptype recipient: Address
        :param now: the instant a claim's confirmation time is compared against
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :param customer_id: only this tenant's rows, or ``None`` for every tenant's
        :ptype customer_id: UUID | None
        :param asking: only the conversations in which a question waits, or only the others; ``None`` for all
        :ptype asking: bool | None
        :return: the rows, at most one of a conversation
        :rtype: list[Delivery]
        """
        ready: list[Delivery] = []
        gate = ConversationGate(now)
        # literals, not parameters: the partial index's predicate is proved from them on every plan
        waiting = Fragment("t.\"status\" IN ('pending', 'claimed')")
        only = [] if customer_id is None else [_read_in(customer_id)]
        if asking is not None:
            only.append(_in_lane(recipient, asking))
        cursor: str | None = None
        held: list[Fragment] = []
        while True:
            page = await keyset_page(
                self._deliveries.required_l3_pool,
                "conversation_request_deliveries",
                columns=_DELIVERY_COLUMNS,
                by={"recipient": str(recipient)},
                where=[waiting, *only, *held],
                order=[
                    Sort("date_created", cast="timestamptz"),
                    Sort("customer_id", cast="uuid"),
                    Sort("request_id", cast="uuid"),
                ],
                limit=READY_PAGE,
                cursor=cursor,
            )
            for row in self._deliveries.coerced(page.rows):
                delivery = _delivery_of(row)
                if gate.passes(delivery, row.get("conversation_id")):
                    ready.append(delivery)
                    if len(ready) >= limit:
                        return ready
            cursor = page.next_cursor
            if cursor is None:
                return ready
            held = [
                Fragment(
                    '(t."conversation_id" IS NULL OR t."conversation_id" <> ALL($1::uuid[]))', (list(gate.holding),)
                )
            ]

    async def unread_deliveries(self, customer_id: UUID, recipient: Address, *, limit: int) -> list[Delivery]:
        """
        one recipient's sent, unread rows, oldest sent first, read from L3.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param recipient: whose rows
        :ptype recipient: Address
        :param limit: the most to return
        :ptype limit: int
        :return: the rows
        :rtype: list[Delivery]
        """
        page = await keyset_page(
            self._deliveries.required_l3_pool,
            "conversation_request_deliveries",
            columns=_DELIVERY_COLUMNS,
            by={"customer_id": customer_id, "recipient": str(recipient), "status": DeliveryStatus.SENT.value},
            order=[
                Sort("date_sent", cast="timestamptz", nullable=True),
                Sort("date_updated", cast="timestamptz"),
                Sort("request_id", cast="uuid"),
            ],
            limit=limit,
        )
        return [_delivery_of(row) for row in self._deliveries.coerced(page.rows)]

    async def silent_deliveries(self, now: datetime, limit: int) -> list[Delivery]:
        """
        rows whose ``look_at`` has passed, earliest first, every tenant, read from L3.

        :param now: the current instant
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the rows
        :rtype: list[Delivery]
        """
        # every tenant on purpose: one sweep looks at whichever has been silent longest
        page = await keyset_page(
            self._deliveries.required_l3_pool,
            "conversation_request_deliveries",
            columns=_DELIVERY_COLUMNS,
            by={},
            where=[Fragment('t."look_at" IS NOT NULL'), Fragment('t."look_at" <= $1', (now,))],
            order=[
                Sort("look_at", cast="timestamptz"),
                Sort("customer_id", cast="uuid"),
                Sort("request_id", cast="uuid"),
                Sort("recipient"),
            ],
            limit=limit,
        )
        return [_delivery_of(row) for row in self._deliveries.coerced(page.rows)]

    async def taken_deliveries(self, customer_id: UUID, inbox: Address) -> list[Delivery]:
        """
        an inbox's rows that an agent has and has not read, in the order they were recorded, read from L3.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: whose rows
        :ptype inbox: Address
        :return: the rows
        :rtype: list[Delivery]
        """
        rows = await keyset_rows(
            self._deliveries.required_l3_pool,
            "conversation_request_deliveries",
            columns=_DELIVERY_COLUMNS,
            by={"recipient": str(inbox)},
            where=[
                Fragment('t."taken_by" IS NOT NULL'),
                Fragment("t.\"status\" IN ('claimed', 'sent')"),
                _read_in(customer_id),
            ],
            order=[
                Sort("date_created", cast="timestamptz"),
                Sort("customer_id", cast="uuid"),
                Sort("request_id", cast="uuid"),
            ],
        )
        return [_delivery_of(row) for row in self._deliveries.coerced(rows)]

    async def takers(
        self, customer_id: UUID, inbox: Address, conversations: Collection[UUID]
    ) -> Mapping[UUID, Address]:
        """
        who was last given a message of each conversation in an inbox, read from L3.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param conversations: the conversations asked about
        :ptype conversations: Collection[UUID]
        :return: the agent by conversation
        :rtype: Mapping[UUID, Address]
        """
        if not conversations:
            return {}
        last = latest_per_key(
            "conversation_request_deliveries",
            key=["conversation_id"],
            order=[Sort("date_sent", descending=True)],
            columns=["conversation_id", "taken_by"],
            where=[
                Fragment('t."recipient" = $1', (str(inbox),)),
                Fragment('t."conversation_id" = ANY($1::uuid[])', (sorted(conversations),)),
                Fragment('t."taken_by" IS NOT NULL'),
                Fragment('t."date_sent" IS NOT NULL'),
                _read_in(customer_id),
            ],
        )
        rows = await read_step(self._deliveries.required_l3_pool, last)
        return {UUID(str(row["conversation_id"])): Address.parse(row["taken_by"]) for row in rows}

    @staticmethod
    async def _fenced_save(
        collection: _RequestCollectionBase, row: dict[str, Any], expected: datetime, *, conn: Any = None
    ) -> datetime:
        """
        save ``row`` over the stored one only if its ``date_updated`` is still ``expected``.

        the save stamps ``date_updated`` itself, so the version the row now carries is read back
        off the saved entity rather than taken from ``row``.

        :param collection: the collection
        :ptype collection: _RequestCollectionBase
        :param row: the whole new row
        :ptype row: dict[str, Any]
        :param expected: the fence
        :ptype expected: datetime
        :param conn: the connection of a ``CallerTransaction`` the write joins, or ``None`` for the pool
        :ptype conn: Any
        :return: the row's new version
        :rtype: datetime
        :raises StaleRequestError: when the fence did not hold
        """
        entity = collection.entity_class({**row, "date_updated": expected}, is_new=False, collection=collection)
        entity.original_date_updated = expected
        for column in collection.schema.mutable_columns():
            setattr(entity, column.name, row[column.name])
        try:
            await collection.save_entity(entity, conn=conn)
        except ConcurrentModificationError as exc:
            raise StaleRequestError(f"{collection.table_name} row changed") from exc
        version: datetime = entity.to_dict()["date_updated"]
        return version
