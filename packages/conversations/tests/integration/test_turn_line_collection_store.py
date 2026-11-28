"""integration: the turn line's waiting messages on their production tier, against a real Postgres.

pins what only a database can: the table's migration applies and replays; messages read back in the order
sent with their metadata; a take-back racing a turn's take gets each message once; the conversations a
restart resumes are found across tenants; and a line over the store resumes what a closed line left.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import asyncpg
import pytest

from threetears.conversations.turnline import (
    CollectionTurnLineStore,
    TurnLine,
    Waiting,
    WaitingMessagesCollection,
    register_turn_line,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner

from .conftest import AsyncpgStore

pytestmark = pytest.mark.integration

_CUSTOMER = uuid7()
_START = datetime(2026, 11, 28, 12, tzinfo=UTC)


@pytest.fixture
async def store(pg_schema: tuple[str, str]) -> AsyncIterator[CollectionTurnLineStore]:
    """migrate a fresh schema and build the collection store over it.

    :param pg_schema: (url, schema) tuple
    :ptype pg_schema: tuple[str, str]
    :return: the store
    :rtype: CollectionTurnLineStore
    """
    url, schema = pg_schema
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        runner = MigrationRunner()
        register_turn_line(runner)
        await runner.apply_for_agent_schema(AsyncpgStore(conn))  # type: ignore[arg-type]
        assert await runner.apply_for_agent_schema(AsyncpgStore(conn)) == 0  # type: ignore[arg-type]
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(
        url,
        min_size=1,
        max_size=4,
        server_settings={"search_path": f'"{schema}",public'},
        init=init_connection,
    )
    assert pool is not None
    registry = CollectionRegistry()
    registry.configure(l3_pool=SqlL3Backend(pool))
    try:
        yield CollectionTurnLineStore(waiting=WaitingMessagesCollection(registry, DefaultCoreConfig(), pool))
    finally:
        await pool.close()


def _message(text: str, seconds: int, *, conversation_id: str = "c1", customer_id: UUID = _CUSTOMER) -> Waiting:
    return Waiting(
        message_id=uuid7(),
        customer_id=customer_id,
        conversation_id=conversation_id,
        text=text,
        by="user:1",
        metadata={"model": "m", "n": seconds},
        date_queued=_START + timedelta(seconds=seconds),
    )


async def test_messages_read_back_in_the_order_sent(store: CollectionTurnLineStore) -> None:
    late, early = _message("late", 5), _message("early", 1)
    await store.add(late)
    await store.add(early)
    assert await store.waiting(_CUSTOMER, "c1") == [early, late]
    assert await store.waiting(uuid7(), "c1") == []


async def test_remove_then_take_all(store: CollectionTurnLineStore) -> None:
    items = [_message(str(n), n) for n in range(3)]
    for item in items:
        await store.add(item)
    assert await store.remove(_CUSTOMER, "c1", items[1].message_id)
    assert not await store.remove(_CUSTOMER, "c1", items[1].message_id)
    assert await store.take_all(_CUSTOMER, "c1") == [items[0], items[2]]
    assert await store.take_all(_CUSTOMER, "c1") == []
    assert not await store.remove(_CUSTOMER, "c1", items[0].message_id)


async def test_a_take_back_racing_a_take_gets_each_message_once(store: CollectionTurnLineStore) -> None:
    items = [_message(str(n), n) for n in range(6)]
    for item in items:
        await store.add(item)
    removed, taken = await asyncio.gather(
        asyncio.gather(*(store.remove(_CUSTOMER, "c1", item.message_id) for item in items)),
        store.take_all(_CUSTOMER, "c1"),
    )
    by_remove = {item.message_id for item, ok in zip(items, removed, strict=True) if ok}
    assert by_remove.isdisjoint(item.message_id for item in taken)
    assert len(by_remove) + len(taken) == len(items)
    assert await store.waiting(_CUSTOMER, "c1") == []


async def test_conversations_with_waiting_spans_tenants(store: CollectionTurnLineStore) -> None:
    other = uuid7()
    await store.add(_message("b", 3, conversation_id="c2"))
    await store.add(_message("a", 1, conversation_id="c1", customer_id=other))
    assert await store.conversations_with_waiting() == [(other, "c1"), (_CUSTOMER, "c2")]


async def test_a_line_resumes_what_a_closed_line_cut_off(store: CollectionTurnLineStore) -> None:
    gate = asyncio.Event()
    runs: list[list[str]] = []

    async def held(customer_id: UUID, conversation_id: str, messages: list[Waiting]) -> None:
        runs.append([item.text for item in messages])
        await gate.wait()

    first = TurnLine(store, held)
    await first.submit(_CUSTOMER, "c1", "cut off", by="user:1")
    while not runs:
        await asyncio.sleep(0.01)
    await first.submit(_CUSTOMER, "c1", "behind it", by="user:1")
    await first.close()
    assert [item.text for item in await store.waiting(_CUSTOMER, "c1")] == ["cut off", "behind it"]

    resumed: list[list[str]] = []

    async def run(customer_id: UUID, conversation_id: str, messages: list[Waiting]) -> None:
        resumed.append([item.text for item in messages])

    second = TurnLine(store, run)
    await second.resume()
    await asyncio.wait_for(second.after("c1"), timeout=5)
    assert resumed == [["cut off", "behind it"]]
    assert await store.conversations_with_waiting() == []
    await second.close()
