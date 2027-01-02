"""how this package reads a row to decide on and writes it back.

Each read asks the database itself, never a row some cache still holds, and each change is only over the version read.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg

from threetears.core.collections.schema_backed import SchemaBackedCollection
from threetears.core.exceptions import ConcurrentModificationError
from threetears.core.keyed import read_by
from threetears.core.utils.serialization_retry import retry_serialization_conflicts

from threetears.messaging.collections import (
    DirectoryCollection,
    MessageAgentKeysCollection,
    MessageAgentsCollection,
    MessageClaimsCollection,
    MessageConversationsCollection,
    MessagePersonKeysCollection,
    MessageSpacesCollection,
)

__all__ = [
    "add_row",
    "again",
    "agent_row",
    "change_row",
    "claim_row",
    "conversation_row",
    "key_row",
    "key_rows",
    "person_key_row",
    "person_key_rows",
    "person_row",
]


async def conversation_row(
    conversations: MessageConversationsCollection, customer_id: UUID, conversation_id: UUID
) -> dict[str, Any] | None:
    """a conversation's row, a closed one's too.

    :param conversations: the conversations
    :ptype conversations: MessageConversationsCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param conversation_id: the conversation
    :ptype conversation_id: UUID
    :return: the row, or ``None``
    :rtype: dict[str, Any] | None
    """
    found = await read_by(
        conversations.required_l3_pool,
        "message_conversations",
        by={"customer_id": customer_id, "conversation_id": conversation_id},
    )
    return next(iter(conversations.coerced(found)), None)


async def agent_row(agents: MessageAgentsCollection, customer_id: UUID, agent_id: UUID) -> dict[str, Any] | None:
    """an agent's row, a removed one's too.

    :param agents: the agents
    :ptype agents: MessageAgentsCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param agent_id: the agent
    :ptype agent_id: UUID
    :return: the row, or ``None``
    :rtype: dict[str, Any] | None
    """
    found = await read_by(
        agents.required_l3_pool, "message_agents", by={"customer_id": customer_id, "agent_id": agent_id}
    )
    return next(iter(agents.coerced(found)), None)


async def key_rows(keys: MessageAgentKeysCollection, customer_id: UUID, agent_id: UUID) -> list[dict[str, Any]]:
    """the rows of every key an agent was given, revoked ones too.

    :param keys: the keys
    :ptype keys: MessageAgentKeysCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param agent_id: the agent
    :ptype agent_id: UUID
    :return: the rows
    :rtype: list[dict[str, Any]]
    """
    found = await read_by(
        keys.required_l3_pool, "message_agent_keys", by={"customer_id": customer_id, "agent_id": agent_id}
    )
    return keys.coerced(found)


async def key_row(
    keys: MessageAgentKeysCollection, customer_id: UUID, agent_id: UUID, thumbprint: str
) -> dict[str, Any] | None:
    """the row of one key of an agent, a revoked one's too.

    :param keys: the keys
    :ptype keys: MessageAgentKeysCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param agent_id: the agent
    :ptype agent_id: UUID
    :param thumbprint: the key
    :ptype thumbprint: str
    :return: the row, or ``None``
    :rtype: dict[str, Any] | None
    """
    found = await read_by(
        keys.required_l3_pool,
        "message_agent_keys",
        by={"customer_id": customer_id, "agent_id": agent_id, "thumbprint": thumbprint},
    )
    return next(iter(keys.coerced(found)), None)


async def person_row(spaces: MessageSpacesCollection, customer_id: UUID, user_id: UUID) -> dict[str, Any] | None:
    """the row of a person's space, a removed person's too.

    :param spaces: the spaces
    :ptype spaces: MessageSpacesCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param user_id: the person
    :ptype user_id: UUID
    :return: the row, or ``None`` for somebody never added
    :rtype: dict[str, Any] | None
    """
    found = await read_by(
        spaces.required_l3_pool, "message_spaces", by={"customer_id": customer_id, "owner_user_id": user_id}
    )
    return next(iter(spaces.coerced(found)), None)


async def person_key_rows(
    keys: MessagePersonKeysCollection, customer_id: UUID, user_id: UUID, *, conn: Any = None
) -> list[dict[str, Any]]:
    """the rows of every key a person was given, revoked ones too.

    :param keys: the keys
    :ptype keys: MessagePersonKeysCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param user_id: the person
    :ptype user_id: UUID
    :param conn: a transaction's connection to read on, or ``None`` for the pool
    :ptype conn: Any
    :return: the rows
    :rtype: list[dict[str, Any]]
    """
    found = await read_by(
        conn or keys.required_l3_pool, "message_person_keys", by={"customer_id": customer_id, "user_id": user_id}
    )
    return keys.coerced(found)


async def person_key_row(
    keys: MessagePersonKeysCollection, customer_id: UUID, user_id: UUID, thumbprint: str
) -> dict[str, Any] | None:
    """the row of one key of a person, a revoked one's too.

    :param keys: the keys
    :ptype keys: MessagePersonKeysCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param user_id: the person
    :ptype user_id: UUID
    :param thumbprint: the key
    :ptype thumbprint: str
    :return: the row, or ``None``
    :rtype: dict[str, Any] | None
    """
    found = await read_by(
        keys.required_l3_pool,
        "message_person_keys",
        by={"customer_id": customer_id, "user_id": user_id, "thumbprint": thumbprint},
    )
    return next(iter(keys.coerced(found)), None)


async def claim_row(claims: MessageClaimsCollection, customer_id: UUID, agent_id: UUID) -> dict[str, Any] | None:
    """the row of an agent's newest claim, over or not.

    :param claims: the claims
    :ptype claims: MessageClaimsCollection
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param agent_id: the agent
    :ptype agent_id: UUID
    :return: the row, or ``None`` when nobody ever claimed it
    :rtype: dict[str, Any] | None
    """
    found = await read_by(
        claims.required_l3_pool, "message_claims", by={"customer_id": customer_id, "agent_id": agent_id}
    )
    return next(iter(claims.coerced(found)), None)


async def add_row(conn: Any, collection: SchemaBackedCollection[Any], customer_id: UUID, **row: Any) -> None:
    """write a new row of a customer.

    :param conn: the connection, in a caller's transaction
    :ptype conn: Any
    :param collection: the table's collection
    :ptype collection: SchemaBackedCollection[Any]
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param row: its columns, the customer and the dates aside
    :ptype row: Any
    :return: nothing
    :rtype: None
    """
    columns = {column.name for column in collection.schema.columns}
    now = datetime.now(UTC)
    dates: dict[str, Any] = {name: now for name in ("date_created", "date_updated") if name in columns}
    await collection.save_entity(collection.create({"customer_id": customer_id, **dates, **row}), conn=conn)


async def change_row(conn: Any, collection: DirectoryCollection, row: Mapping[str, Any], **to: Any) -> None:
    """change a row, if it is still what was read.

    :param conn: the connection, in a caller's transaction
    :ptype conn: Any
    :param collection: the table's collection
    :ptype collection: DirectoryCollection
    :param row: the row as it was read, its ``date_updated`` included
    :ptype row: Mapping[str, Any]
    :param to: the columns changed
    :ptype to: Any
    :return: nothing
    :rtype: None
    :raises ConcurrentModificationError: when it was changed since
    """
    entity = collection.entity_class(dict(row), is_new=False, collection=collection)
    entity.original_date_updated = row["date_updated"]
    for column, value in to.items():
        setattr(entity, column, value)
    await collection.save_entity(entity, conn=conn)


async def again[T](once: Callable[[], Awaitable[T]], *, tries: int = 30) -> T:
    """run a command until no other got in between what it read and what it wrote.

    :param once: one try, its checks included
    :ptype once: Callable[[], Awaitable[T]]
    :param tries: how often it is tried
    :ptype tries: int
    :return: its answer
    :rtype: T
    :raises ConcurrentModificationError: when others got in first every time
    """
    for tried in range(1, tries + 1):
        try:
            return await retry_serialization_conflicts(
                once, attempts=8, first_wait=0.02, what="a messaging directory command"
            )
        except ConcurrentModificationError, asyncpg.UniqueViolationError:
            if tried == tries:
                raise
            # spread out, so that two that met do not meet again
            await asyncio.sleep(random.uniform(0, 0.02 * tried))  # noqa: S311 - a wait, not a secret
    raise AssertionError("unreachable: the last try returns or raises")
