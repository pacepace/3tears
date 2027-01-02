"""how this package reads a row to decide on and writes it back: from the database, and only over the version it read."""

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

from threetears.messaging.collections import DirectoryCollection

__all__ = ["add_row", "again", "change_row", "read_row", "read_rows"]


async def read_rows(collection: DirectoryCollection, **by: Any) -> list[dict[str, Any]]:
    """rows, from the database itself and never ones some cache still holds.

    :param collection: the table's collection
    :ptype collection: DirectoryCollection
    :param by: the columns of its key they share, from the first
    :ptype by: Any
    :return: the rows
    :rtype: list[dict[str, Any]]
    """
    return collection.coerced(await read_by(collection.required_l3_pool, collection.table_name, by=by))


async def read_row(collection: DirectoryCollection, **by: Any) -> dict[str, Any] | None:
    """one row, read as :func:`read_rows` reads.

    :param collection: the table's collection
    :ptype collection: DirectoryCollection
    :param by: the whole of its key
    :ptype by: Any
    :return: the row, or ``None``
    :rtype: dict[str, Any] | None
    """
    return next(iter(await read_rows(collection, **by)), None)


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
