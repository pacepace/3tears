"""
integration: which deliveries may be handed over now, the same on both stores.

each case runs on the in-memory store and on the collection store over a real Postgres, so the two answer alike:
one recipient's rows in the order they were recorded, one at a time within a conversation, a claim the recipient
never confirmed taken over once its time passes, and a confirmation counted only for the hand-over it names.
v006 is also run over a schema that held waiting rows before it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

import asyncpg
import pytest

from threetears.conversations.requests import (
    Address,
    CollectionRequestStore,
    ConversationRequestsCollection,
    DeliveryStatus,
    MemoryRequestStore,
    NewRequest,
    RequestAnswersCollection,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestKind,
    RequestStore,
    SessionVerifier,
    register_requests,
)
from threetears.conversations.requests.collections import READY_PAGE
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.captured import CapturedL3
from threetears.core.testing.plans import explain_statement, plan_uses_index

from .conftest import AsyncpgStore
from .static_resolver import StaticAddressResolver

pytestmark = pytest.mark.integration

_CUSTOMER = uuid7()
_ASKER = Address.agent(uuid7())
_HELPER = Address.agent(uuid7())
_OTHER = Address.agent(uuid7())
_WITHIN = timedelta(seconds=30)


class _Clock:
    """a clock the test moves; each reading is a microsecond after the last, as two writes are."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(microseconds=1)
        return self.now


@pytest.fixture
async def pool(pg_schema: tuple[str, str]) -> AsyncIterator[Any]:
    """a pool on a fresh schema holding the request tables."""
    url, schema = pg_schema
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        runner = MigrationRunner()
        register_requests(runner)
        await runner.apply_for_agent_schema(AsyncpgStore(conn))
    finally:
        await conn.close()
    made = await asyncpg.create_pool(
        url, min_size=1, max_size=4, server_settings={"search_path": f'"{schema}",public'}, init=init_connection
    )
    assert made is not None
    try:
        yield made
    finally:
        await made.close()


def _collection_store(pool: Any) -> CollectionRequestStore:
    registry = CollectionRegistry()
    registry.configure(l3_pool=SqlL3Backend(pool))
    config = DefaultCoreConfig()
    return CollectionRequestStore(
        requests=ConversationRequestsCollection(registry, config, pool),
        answers=RequestAnswersCollection(registry, config, pool),
        deliveries=RequestDeliveriesCollection(registry, config, pool),
    )


@pytest.fixture(params=["memory", "collection"])
def store(request: pytest.FixtureRequest, pool: Any) -> RequestStore:
    """each tier in turn."""
    return MemoryRequestStore() if request.param == "memory" else _collection_store(pool)


class _World:
    """a broker on one store, and the short ways a test speaks to it."""

    def __init__(self, store: RequestStore) -> None:
        self.store = store
        self.clock = _Clock()
        self.broker = RequestBroker(
            store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier(), clock=self.clock
        )

    async def say(self, conversation: UUID | None, to: Address = _HELPER) -> UUID:
        request = await self.broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=RequestKind.MESSAGE,
                asker=_ASKER,
                to=[to],
                text="hello",
                conversation_id=conversation,
            )
        )
        return request.request_id

    async def ready(self, limit: int = 100) -> list[UUID]:
        rows = await self.store.ready_deliveries(_HELPER, now=self.clock(), limit=limit)
        return [row.request_id for row in rows]

    async def claim(self, request_id: UUID, worker: str = "pod-a") -> Any:
        return await self.broker.claim_delivery(_CUSTOMER, request_id, _HELPER, worker=worker, confirm_within=_WITHIN)

    async def confirm(self, request_id: UUID, handover: int) -> Any:
        return await self.broker.confirm_delivery(_CUSTOMER, request_id, _HELPER, handover=handover, channel="stream")


async def test_a_conversation_goes_one_at_a_time_in_the_order_recorded(store: RequestStore) -> None:
    world = _World(store)
    talk = uuid7()
    first, second = await world.say(talk), await world.say(talk)
    await world.say(talk, to=_OTHER)
    assert await world.ready() == [first]
    claimed = await world.claim(first)
    assert await world.ready() == []  # it is out: the next waits for it
    sent = await world.confirm(first, claimed.handover)
    assert sent.status is DeliveryStatus.SENT and sent.channel == "stream" and sent.confirm_by is None
    assert await world.ready() == [second]


async def test_conversations_do_not_wait_for_each_other(store: RequestStore) -> None:
    world = _World(store)
    one, two = uuid7(), uuid7()
    first = await world.say(one)
    await world.say(one)
    other = await world.say(two)
    alone, also_alone = await world.say(None), await world.say(None)
    assert await world.ready() == [first, other, alone, also_alone]
    await world.claim(first)
    assert await world.ready() == [other, alone, also_alone]


async def test_a_long_held_conversation_hides_nobody_behind_it(store: RequestStore) -> None:
    """the limit counts rows that may go, never the rows held back in front of them."""
    world = _World(store)
    talk = uuid7()
    first = await world.say(talk)
    for _ in range(4):
        await world.say(talk)
    other = await world.say(uuid7())
    assert await world.ready(limit=2) == [first, other]


async def test_a_released_row_keeps_its_place(store: RequestStore) -> None:
    world = _World(store)
    first, second = await world.say(None), await world.say(None)
    await world.broker.release_delivery(await world.claim(first))
    assert await world.ready() == [first, second]


async def test_a_claim_nobody_confirmed_is_taken_over_and_its_number_moves(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7())
    lost = await world.claim(request_id)
    assert lost.handover == 1 and lost.confirm_by is not None
    assert await world.claim(request_id, worker="pod-b") is None  # still in its time
    world.clock.now += _WITHIN + timedelta(seconds=1)
    assert await world.ready() == [request_id]
    again = await world.claim(request_id, worker="pod-b")
    assert again is not None and again.handover == 2 and again.claimed_by == "pod-b"
    assert await world.confirm(request_id, lost.handover) is None  # the hand-over it names is over
    assert (await world.confirm(request_id, again.handover)).status is DeliveryStatus.SENT


async def test_a_confirmation_given_twice_is_answered_the_same(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7())
    claimed = await world.claim(request_id)
    first = await world.confirm(request_id, claimed.handover)
    assert await world.confirm(request_id, claimed.handover) == first
    assert await world.broker.confirm_delivery(_CUSTOMER, uuid7(), _HELPER, handover=1, channel="stream") is None


async def test_a_claim_that_asks_no_confirmation_is_never_taken_over(store: RequestStore) -> None:
    """an app's own channel claims as it always has: only ``reopen_claims_of`` gives its claim back."""
    world = _World(store)
    request_id = await world.say(uuid7())
    plain = await world.broker.claim_delivery(_CUSTOMER, request_id, _HELPER, worker="pod-a")
    assert plain is not None and plain.confirm_by is None
    world.clock.now += timedelta(days=1)
    assert await world.ready() == [] and await world.claim(request_id) is None


async def test_a_long_conversation_is_not_read_through_to_find_what_waits_behind_it(pool: Any) -> None:
    """a page finds the conversation held; the next leaves it out. read through, this took a statement a page."""
    now, talk, behind, alone = datetime.now(UTC), uuid7(), uuid7(), uuid7()
    rows = [(uuid7(), talk) for _ in range(5 * READY_PAGE)] + [(behind, uuid7()), (alone, None)]
    await pool.executemany(
        "INSERT INTO conversation_request_deliveries (customer_id, request_id, recipient, status, conversation_id,"
        " date_created, date_updated) VALUES ($1, $2, $3, 'pending', $4, $5, $5)",
        [(_CUSTOMER, key, str(_HELPER), talks, now + timedelta(seconds=n)) for n, (key, talks) in enumerate(rows)],
    )
    captured = CapturedL3(real=pool)
    ready = await _collection_store(captured).ready_deliveries(_HELPER, now=now, limit=100)
    assert [row.request_id for row in ready] == [rows[0][0], behind, alone]
    assert len(captured.asked) == 2


async def test_only_the_tenant_asked_for_is_read(store: RequestStore) -> None:
    world = _World(store)
    mine = await world.say(uuid7())
    for customer_id, expected in ((_CUSTOMER, [mine]), (uuid7(), []), (None, [mine])):
        rows = await store.ready_deliveries(_HELPER, now=world.clock(), limit=10, customer_id=customer_id)
        assert [row.request_id for row in rows] == expected


async def test_a_claim_nothing_ends_holds_back_no_one_else(store: RequestStore) -> None:
    """one left by a pod that died, or that ran before confirmations: its conversation goes on without it."""
    world = _World(store)
    talk = uuid7()
    lost = await world.say(talk)
    assert await world.broker.claim_delivery(_CUSTOMER, lost, _HELPER, worker="an-old-pod") is not None
    second, third = await world.say(talk), await world.say(talk)
    assert await world.ready() == [second]  # and still one at a time
    assert await world.claim(second) is not None
    assert await world.ready() == [] and third is not None


async def test_v006_leaves_every_row_as_it_was_and_reruns_as_a_no_op(pg_schema: tuple[str, str]) -> None:
    """a row written before v006, or by a pod still running the code before it, names no conversation: it is
    delivered as it was then, held back by nothing and holding nothing back."""
    url, schema = pg_schema
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        versions = register_requests(MigrationRunner()).versions
        data = AsyncpgStore(conn)
        for version in range(1, 6):
            await versions[version](data)  # type: ignore[arg-type]
        talk, now = uuid7(), datetime.now(UTC)
        for status in ("pending", "claimed", "sent"):
            request_id = uuid7()
            await conn.execute(
                "INSERT INTO conversation_requests (customer_id, request_id, kind, status, conversation_id, asker,"
                " to_addresses, recipients, policy, policy_args, allow_agent_approvers, never_skippable, answer_shape,"
                " payload, held, auto_approved, on_timeout, date_created, date_updated) VALUES ($1, $2, 'message',"
                " 'sent', $3, $4, '[]', '[]', 'any_one', '{}', false, false, '{}', '{}', false, false, 'expire', $5, $5)",
                _CUSTOMER,
                request_id,
                talk,
                str(_ASKER),
                now,
            )
            await conn.execute(
                "INSERT INTO conversation_request_deliveries (customer_id, request_id, recipient, status,"
                " date_created, date_updated) VALUES ($1, $2, $3, $4, $5, $5)",
                _CUSTOMER,
                request_id,
                str(_HELPER),
                status,
                now,
            )
        for _ in range(2):
            await versions[6](data)  # type: ignore[arg-type]
            rows = await conn.fetch(
                "SELECT status, conversation_id, handover, confirm_by, date_updated FROM conversation_request_deliveries"
            )
            assert sorted(row["status"] for row in rows) == ["claimed", "pending", "sent"]
            assert all(row["conversation_id"] is None for row in rows)
            assert all(r["handover"] == 0 and r["confirm_by"] is None and r["date_updated"] == now for r in rows)
    finally:
        await conn.close()


async def test_idx_conv_request_deliveries_waiting(pool: Any) -> None:
    """Flips if ``CollectionRequestStore.ready_deliveries`` stops reading idx_conv_request_deliveries_waiting: among
    thousands of rows that went, one recipient's waiting rows are a few index entries."""
    now = datetime.now(UTC)
    await pool.executemany(
        "INSERT INTO conversation_request_deliveries (customer_id, request_id, recipient, status, date_created,"
        " date_updated) VALUES ($1, $2, $3, $4, $5, $5)",
        [
            (_CUSTOMER, uuid7(), str(_HELPER), "pending" if n % 1000 == 0 else "sent", now + timedelta(seconds=n))
            for n in range(6000)
        ],
    )
    await pool.execute("ANALYZE conversation_request_deliveries")
    captured = CapturedL3(real=pool)
    store = _collection_store(captured)
    assert len(await store.ready_deliveries(_HELPER, now=now, limit=100)) == 6
    (query, args), *rest = captured.asked
    assert not rest, captured.asked
    async with pool.acquire() as conn:
        plan = await explain_statement(conn, query, *args)
    assert plan_uses_index(plan, "idx_conv_request_deliveries_waiting"), json.dumps(plan.plan)
