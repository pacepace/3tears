"""
the production tier: waiting messages in one 3tears collection.

:class:`CollectionTurnLineStore` implements :class:`~threetears.conversations.turnline.store.TurnLineStore`
over :class:`WaitingMessagesCollection`, a ``SchemaBackedCollection`` partitioned on ``customer_id``. a
consumer runs it against its own database: the table comes from
:func:`~threetears.conversations.turnline.migrations.register_turn_line`.

how the store's guarantees are met here:

- **a message leaves once.** ``remove`` and ``take_all`` are each one ``DELETE ... RETURNING`` in L3: of a
  take-back and a turn racing for the same message, the database gives the row to one statement, and the
  other's ``RETURNING`` comes back without it. the statement runs under the collection's
  ``bypassing_write``, which evicts each removed row from every cache tier and tells the other pods.
- **lists** (a conversation's waiting messages, the conversations a restart resumes) read L3 directly and
  are not cached, as every scan in the family does.
"""

from __future__ import annotations

from typing import Any, Final
from uuid import UUID

from threetears.conversations.turnline.store import Waiting, sent_order
from threetears.core.collections.flush import WriteBuffer
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    Index as SchemaIndex,
    SchemaBackedCollection,
    TableSchema,
    spans_partitions,
)
from threetears.core.config import CoreConfig
from threetears.core.eviction import Declared, Policy
from threetears.core.entities.base import BaseEntity
from threetears.core.keyed import Sort, delete_keyed, keyset_rows
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.observe import get_logger

__all__ = [
    "CollectionTurnLineStore",
    "WaitingMessagesCollection",
]

log = get_logger(__name__)

#: the waiting messages table.
WAITING_TABLE: Final[str] = "conversation_waiting_messages"


class _WaitingRow(BaseEntity):
    """one ``conversation_waiting_messages`` row; read through :meth:`BaseEntity.to_dict`."""

    primary_key_field: str = "message_id"


class WaitingMessagesCollection(SchemaBackedCollection[Any]):
    """three-tier collection over ``conversation_waiting_messages``: rows are written once and deleted."""

    tenancy = TENANT_BY_SCHEMA
    primary_key_column: str | tuple[str, ...] = ("customer_id", "conversation_id", "message_id")
    schema = TableSchema(
        name=WAITING_TABLE,
        primary_key=("customer_id", "conversation_id", "message_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("conversation_id", STRING_TYPE),
            Column("message_id", UUID_TYPE),
            Column("text", STRING_TYPE, immutable=True),
            Column("sent_by", STRING_TYPE, immutable=True),
            Column("metadata", JSONB_TYPE, immutable=True),
            Column("date_queued", DATETIMETZ_TYPE, immutable=True),
        ],
        indexes=(SchemaIndex("idx_conv_waiting_messages_order", "customer_id", "conversation_id", "date_queued"),),
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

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
        :param postgres_pool: asyncpg pool bound to the schema holding the table
        :ptype postgres_pool: Any
        :param nats_client: optional connected NATS client
        :ptype nats_client: Any
        :param write_buffer: optional shared write buffer
        :ptype write_buffer: WriteBuffer | None
        """
        super().__init__(registry, config, nats_client, write_buffer)
        self.l3_pool = postgres_pool

    @property
    def table_name(self) -> str:
        """
        the table.

        :return: ``"conversation_waiting_messages"``
        :rtype: str
        """
        return WAITING_TABLE

    @property
    def entity_class(self) -> type[BaseEntity]:
        """
        the row entity.

        :return: the waiting row class
        :rtype: type[BaseEntity]
        """
        return _WaitingRow

    async def read_conversation(self, customer_id: UUID, conversation_id: str) -> list[dict[str, Any]]:
        """
        a conversation's rows from L3, oldest first, coerced as the tiers store them; nothing is cached.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        rows = await keyset_rows(
            self.required_l3_pool,
            "conversation_waiting_messages",
            columns=_WAITING_COLUMNS,
            by={"customer_id": customer_id, "conversation_id": conversation_id},
            order=[Sort("date_queued", cast="timestamptz"), Sort("message_id", cast="uuid")],
        )
        return [self._coerce_row(dict(row)) for row in rows]

    async def delete_returning(
        self, customer_id: UUID, conversation_id: str, message_id: UUID | None = None
    ) -> list[dict[str, Any]]:
        """
        delete one row, or all of a conversation's, in one statement; each removed row leaves every cache tier.

        the statement's ``RETURNING`` holds only the rows it removed, so of two deletes racing for a row
        exactly one returns it.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param message_id: the one message, or ``None`` for every message of the conversation
        :ptype message_id: UUID | None
        :return: the rows removed, coerced
        :rtype: list[dict[str, Any]]
        """
        async with self.bypassing_write() as write:
            # cache-bypass: one DELETE ... RETURNING, so a racing delete never gets the same row; each row it
            # removed is evicted from every tier once it lands.
            if message_id is None:
                deleted = await delete_keyed(
                    self.required_l3_pool,
                    "conversation_waiting_messages",
                    by={"customer_id": customer_id, "conversation_id": conversation_id},
                    returning=_WAITING_COLUMNS,
                )
            else:
                deleted = await delete_keyed(
                    self.required_l3_pool,
                    "conversation_waiting_messages",
                    by={"customer_id": customer_id, "conversation_id": conversation_id, "message_id": message_id},
                    returning=_WAITING_COLUMNS,
                )
            removed = [self._coerce_row(dict(row)) for row in deleted.rows]
            write.touches(*((row["customer_id"], row["conversation_id"], row["message_id"]) for row in removed))
            if not removed:
                write.unchanged()
        return removed

    # every tenant on purpose: a restart resumes every conversation that has a message waiting
    @spans_partitions(marker_only=True)
    async def conversations_waiting(self) -> list[tuple[UUID, str]]:
        """
        every conversation with a row, of every tenant, the one waiting longest first, read from L3.

        :return: ``(customer_id, conversation_id)`` pairs
        :rtype: list[tuple[UUID, str]]
        """
        rows = await keyset_rows(
            self.required_l3_pool,
            "conversation_waiting_messages",
            columns=("customer_id", "conversation_id", "message_id", "date_queued"),
            by={},
            order=[
                Sort("customer_id", cast="uuid"),
                Sort("conversation_id"),
                Sort("message_id", cast="uuid"),
            ],
        )
        first: dict[tuple[UUID, str], Any] = {}
        for row in rows:
            key = (UUID(str(row["customer_id"])), str(row["conversation_id"]))
            if key not in first or row["date_queued"] < first[key]:
                first[key] = row["date_queued"]
        return sorted(first, key=lambda key: (first[key], str(key[0]), key[1]))


#: every column of the table, as its keyed reads select them
_WAITING_COLUMNS: Final[tuple[str, ...]] = tuple(column.name for column in WaitingMessagesCollection.schema.columns)


def _waiting_row(item: Waiting) -> dict[str, Any]:
    """
    a waiting message as its table row.

    :param item: the message
    :ptype item: Waiting
    :return: the row
    :rtype: dict[str, Any]
    """
    return {
        "customer_id": item.customer_id,
        "conversation_id": item.conversation_id,
        "message_id": item.message_id,
        "text": item.text,
        "sent_by": item.by,
        "metadata": dict(item.metadata),
        "date_queued": item.date_queued,
    }


def _waiting_of(row: dict[str, Any]) -> Waiting:
    """
    a table row as a waiting message.

    :param row: the row
    :ptype row: dict[str, Any]
    :return: the message
    :rtype: Waiting
    """
    return Waiting(
        message_id=UUID(str(row["message_id"])),
        customer_id=UUID(str(row["customer_id"])),
        conversation_id=str(row["conversation_id"]),
        text=row["text"],
        by=row["sent_by"],
        metadata=dict(row.get("metadata") or {}),
        date_queued=row["date_queued"],
    )


class CollectionTurnLineStore:
    """the production :class:`~threetears.conversations.turnline.store.TurnLineStore`.

    :param waiting: the waiting messages collection
    :ptype waiting: WaitingMessagesCollection
    """

    def __init__(self, *, waiting: WaitingMessagesCollection) -> None:
        """
        keep the collection.

        :param waiting: the waiting messages collection
        :ptype waiting: WaitingMessagesCollection
        """
        self._waiting = waiting

    async def add(self, w: Waiting) -> None:
        """
        keep a waiting message.

        :param w: the message
        :ptype w: Waiting
        :return: nothing
        :rtype: None
        """
        await self._waiting.save_entity(self._waiting.create(_waiting_row(w)))

    async def remove(self, customer_id: UUID, conversation_id: str, message_id: UUID) -> bool:
        """
        take one message back, unless a turn took it first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param message_id: the message
        :ptype message_id: UUID
        :return: whether this call removed it
        :rtype: bool
        """
        removed = await self._waiting.delete_returning(customer_id, conversation_id, message_id)
        return bool(removed)

    async def waiting(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        a conversation's waiting messages, oldest first, read from L3.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages
        :rtype: list[Waiting]
        """
        rows = await self._waiting.read_conversation(customer_id, conversation_id)
        return [_waiting_of(row) for row in rows]

    async def take_all(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        remove and return a conversation's waiting messages, oldest first, in one statement.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages this call removed
        :rtype: list[Waiting]
        """
        rows = await self._waiting.delete_returning(customer_id, conversation_id)
        return sorted((_waiting_of(row) for row in rows), key=sent_order)

    async def conversations_with_waiting(self) -> list[tuple[UUID, str]]:
        """
        every conversation with a waiting message, the one waiting longest first.

        :return: ``(customer_id, conversation_id)`` pairs
        :rtype: list[tuple[UUID, str]]
        """
        return await self._waiting.conversations_waiting()
