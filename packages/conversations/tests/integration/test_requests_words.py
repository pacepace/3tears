"""
integration: the words of what settled long ago go, and who, whom, when and what came of it stay, on both stores.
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
    Answerer,
    AnswerShape,
    AnswerShapeType,
    CollectionRequestStore,
    ConversationRequest,
    ConversationRequestsCollection,
    DeliveryStatus,
    MemoryRequestStore,
    NewRequest,
    RequestAnswersCollection,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestKind,
    RequestRefused,
    RequestStatus,
    RequestStore,
    SessionVerifier,
    register_requests,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.captured import CapturedL3
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.testing.plans import explain_statement, plan_uses_index
from threetears.nats import set_default_namespace

from .conftest import AsyncpgStore
from .static_resolver import StaticAddressResolver

pytestmark = pytest.mark.integration

_CUSTOMER = uuid7()
_ASKER, _ANN = Address.agent(uuid7()), Address.agent(uuid7())
_KEPT = timedelta(days=90)
_SECRET = "the-words-themselves"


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
    """one pod's store, whose second cache is a shared one."""
    set_default_namespace("test")
    nats = FakeNatsClient()
    registry = CollectionRegistry()
    registry.configure(l3_pool=SqlL3Backend(pool), l2_client=nats, kv_key_scope="pods")
    config = DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
    return CollectionRequestStore(
        requests=ConversationRequestsCollection(registry, config, pool, nats_client=nats),
        answers=RequestAnswersCollection(registry, config, pool, nats_client=nats),
        deliveries=RequestDeliveriesCollection(registry, config, pool, nats_client=nats),
    )


@pytest.fixture(params=["memory", "collection"])
def store(request: pytest.FixtureRequest, pool: Any) -> RequestStore:
    """each tier in turn."""
    return MemoryRequestStore() if request.param == "memory" else _collection_store(pool)


class _World:
    """a broker whose clock the test moves."""

    def __init__(self, store: RequestStore) -> None:
        self.store = store
        self.now = datetime.now(UTC)
        self.broker = RequestBroker(
            store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier(), clock=self.clock
        )

    def clock(self) -> datetime:
        """a microsecond after the last reading."""
        self.now += timedelta(microseconds=1)
        return self.now

    async def asks(self, kind: RequestKind = RequestKind.QUESTION, **more: Any) -> ConversationRequest:
        """something with words everywhere it may have them."""
        return await self.broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=kind,
                asker=_ASKER,
                to=(_ANN,),
                text=_SECRET,
                details={"note": _SECRET},
                payload={"kept": {"for": "an id"}, "extra": _SECRET, **more.pop("payload", {})},
                **more,
            )
        )

    async def answers(self, request_id: UUID, **said: Any) -> None:
        """the answer of whoever it went to."""
        await self.broker.answer(_CUSTOMER, request_id, Answerer(_ANN, "session"), **said)

    async def reads(self, request_id: UUID) -> None:
        """whoever it went to is given it and reads it."""
        claimed = await self.broker.claim_delivery(_CUSTOMER, request_id, _ANN, worker="pod")
        assert claimed is not None
        await self.broker.mark_sent(claimed)
        await self.broker.mark_read(_CUSTOMER, request_id, _ANN)

    async def has(self, request_id: UUID) -> ConversationRequest:
        """a request as it is now."""
        found = await self.broker.get(_CUSTOMER, request_id)
        assert found is not None
        return found


async def _all_words(pool: Any) -> str:
    """everything the three tables hold, as text."""
    tables = ("conversation_requests", "conversation_request_answers", "conversation_request_deliveries")
    rows = [row["all"] for table in tables for row in await pool.fetch(f"SELECT t::text AS all FROM {table} t")]
    return "\n".join(rows)


async def test_the_words_go_and_the_record_stays(store: RequestStore, pool: Any) -> None:
    """a question with choices, answered with a note and closed with one: nothing of it can be read, and who can."""
    world = _World(store)
    shape = AnswerShape(type=AnswerShapeType.CHOOSE_ONE, choices=(f"{_SECRET}-1", f"{_SECRET}-2"))
    asked = (await world.asks(answer_shape=shape)).request_id
    await world.answers(asked, value=f"{_SECRET}-2", text=_SECRET, details={"note": _SECRET})
    await world.broker.close(_CUSTOMER, asked, Answerer(_ASKER, "session"), note=_SECRET)
    before = await world.has(asked)  # which leaves it in every cache
    assert await world.broker.forget_words(_KEPT) == 0
    world.now += _KEPT + timedelta(seconds=1)
    assert await world.broker.forget_words(_KEPT, keep=("kept",)) == 1

    after = await world.has(asked)
    assert _SECRET not in str(after) + str(await world.store.answers(_CUSTOMER, asked))
    if isinstance(store, CollectionRequestStore):
        assert _SECRET not in await _all_words(pool)
    stays = ("kind", "status", "asker", "to", "recipients", "settled_by", "date_settled", "date_created", "closed_by")
    assert [getattr(after, name) for name in stays] == [getattr(before, name) for name in stays]
    assert after.payload["kept"] == {"for": "an id"} and len(after.answer_shape.choices) == 2
    assert after.date_words_gone is not None and after.version > before.version
    answer = (await world.store.answers(_CUSTOMER, asked))[0]
    assert (answer.answerer, answer.text, answer.value) == (_ANN, None, None)
    assert after.outcome == {"answers": [{"answer_id": str(answer.answer_id), "answerer": str(_ANN)}]}
    assert await world.broker.forget_words(_KEPT) == 0  # once is enough


async def test_what_is_open_and_what_nobody_was_given_keep_theirs(store: RequestStore) -> None:
    """an open question is still to be answered and an undelivered message still to be read, however old they are."""
    world = _World(store)
    question, waiting = (await world.asks()).request_id, (await world.asks(RequestKind.MESSAGE)).request_id
    given = (await world.asks(RequestKind.MESSAGE)).request_id
    claimed = await world.broker.claim_delivery(_CUSTOMER, given, _ANN, worker="pod-a")
    assert claimed is not None
    await world.broker.mark_sent(claimed, channel="stream")
    world.now += _KEPT + timedelta(seconds=1)
    assert await world.broker.forget_words(_KEPT, limit=1) == 1
    texts = [(await world.has(each)).payload["request"].get("text") for each in (question, waiting, given)]
    assert texts == [_SECRET, _SECRET, None]


async def test_a_decision_stays_without_what_was_said_with_it(store: RequestStore) -> None:
    """of an approval it can still be read what was decided, and not the call or the reason."""
    world = _World(store)
    call = {"action_requests": [{"name": "run", "args": {"what": _SECRET}}]}
    asked = (await world.asks(RequestKind.APPROVAL, payload=call, allow_agent_approvers=True)).request_id
    await world.answers(asked, decisions=[{"type": "reject", "message": _SECRET}])
    world.now += _KEPT + timedelta(seconds=1)
    assert await world.broker.forget_words(_KEPT) == 1
    after = await world.has(asked)
    assert after.status is RequestStatus.DENIED and after.outcome == {"decisions": [{"type": "reject"}]}
    assert _SECRET not in str(after) + str(await world.store.answers(_CUSTOMER, asked))


async def test_a_question_without_words_is_not_opened_again(store: RequestStore) -> None:
    """nobody could answer it: they would be asked nothing."""
    world = _World(store)
    asked = (await world.asks(answer_shape=AnswerShape(type=AnswerShapeType.YES_NO))).request_id
    await world.answers(asked, value=True)
    world.now += _KEPT + timedelta(seconds=1)
    await world.broker.forget_words(_KEPT)
    with pytest.raises(RequestRefused, match="words are gone"):
        await world.broker.reopen(_CUSTOMER, asked, Answerer(_ANN, "session"))


async def test_a_message_nobody_took_ends_and_its_sender_is_told(store: RequestStore) -> None:
    """once, and then its words go as any other's. One that was read is left alone."""
    world = _World(store)
    unread = (await world.asks(RequestKind.MESSAGE)).request_id
    read = (await world.asks(RequestKind.MESSAGE)).request_id
    await world.reads(read)
    world.now += _KEPT - timedelta(minutes=1)
    assert await world.broker.end_unread(_KEPT) == 0
    world.now += timedelta(minutes=2)
    assert await world.broker.end_unread(_KEPT) == 1 and await world.broker.end_unread(_KEPT) == 0
    [copy] = await world.broker.deliveries(_CUSTOMER, unread)
    assert (copy.status, copy.failure) == (DeliveryStatus.FAILED, "nobody took it in 90 days")
    assert await world.broker.forget_words(_KEPT) == 2
    assert _SECRET not in str(await world.has(unread))


async def test_an_old_question_nobody_read_loses_its_words_as_it_ends(store: RequestStore) -> None:
    """they were kept as long already. One that somebody read keeps them from the day it ended, as all do."""
    world = _World(store)
    ends = world.now + _KEPT
    unread, read = [(await world.asks(expires_at=ends)).request_id for _ in range(2)]
    await world.reads(read)
    world.now += _KEPT + timedelta(seconds=1)
    for ended in await world.broker.expire_due():
        await world.broker.forget_if_unread(ended.request, _KEPT)
    assert (await world.has(unread)).date_words_gone is not None and (await world.has(read)).date_words_gone is None


async def test_idx_conv_requests_words(pool: Any) -> None:
    """Flips if ``CollectionRequestStore._with_words`` stops reading idx_conv_requests_words: of a tenant's many
    requests whose words went long ago, the few that still have theirs."""
    world = _World(_collection_store(pool))
    await world.asks(RequestKind.MESSAGE)  # nobody was given it yet, so the sweep looks at it and writes nothing
    columns = [row["attname"] for row in await pool.fetch(
        "SELECT attname FROM pg_attribute WHERE attrelid = 'conversation_requests'::regclass AND attnum > 0"
    )]  # fmt: skip
    copied = ", ".join("gen_random_uuid()" if name == "request_id" else
                       "now()" if name == "date_words_gone" else f'"{name}"' for name in columns)  # fmt: skip
    await pool.execute(
        f"INSERT INTO conversation_requests ({', '.join(columns)}) SELECT {copied} FROM conversation_requests,"  # noqa: S608
        " generate_series(1, 5000)"
    )
    await pool.execute("ANALYZE conversation_requests")
    captured = CapturedL3(real=pool)
    far = world.now + _KEPT
    assert len(await _collection_store(captured).forget_words(far, 10, now=far)) == 0
    query, args = next((query, args) for query, args in captured.asked if '"date_words_gone" IS NULL' in query)
    async with pool.acquire() as conn:
        plan = await explain_statement(conn, query, *args)
    assert plan_uses_index(plan, "idx_conv_requests_words"), json.dumps(plan.plan)
