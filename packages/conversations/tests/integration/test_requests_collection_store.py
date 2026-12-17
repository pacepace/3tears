"""integration: the conversation-request broker on its production tier, against a real Postgres.

pins what only a database can: the request tables' migration applies and replays; the collection
store's compare-and-set holds under concurrent writers (an approval settles once, one sender claims a
copy, a held call runs once); an answerer's second answer is dropped by the table; the scans (open,
due, a dead sender's claims) read what was written; v016's yolo pair round-trips; and each request
collection's ``TableSchema`` is the table its migrations build (every column, type, nullability, default
and the primary key).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid7

import asyncpg
import pytest
import sqlalchemy as sa

from threetears.conversations import ConversationsCollection
from threetears.conversations.migrations import register as register_conversations
from threetears.conversations.requests import (
    Address,
    Answerer,
    AnswerShape,
    AnswerShapeType,
    CollectionRequestStore,
    ConversationRequest,
    ConversationRequestsCollection,
    NewRequest,
    RequestAnswersCollection,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestKind,
    RequestRefused,
    RequestStatus,
    SessionVerifier,
    register_requests,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.tier_parity import live_tier_parity_findings

from .conftest import AsyncpgStore
from .static_resolver import StaticAddressResolver

pytestmark = pytest.mark.integration

_CUSTOMER = uuid7()
_CONVERSATION = uuid7()
_AGENT = Address.agent(uuid7())
_ALICE = Address.user(uuid7())
_BOB = Address.user(uuid7())


class _Runner:
    """a held-call runner that counts its runs."""

    def __init__(self) -> None:
        self.runs = 0

    async def is_stale(self, request: ConversationRequest) -> bool:
        return False

    async def run(self, request: ConversationRequest) -> Any:
        self.runs += 1
        return "ran"

    async def post_result(self, request: ConversationRequest, result: Any, failure: BaseException | None) -> None:
        return None


@pytest.fixture
async def store(pg_schema: tuple[str, str]) -> AsyncIterator[CollectionRequestStore]:
    """migrate a fresh schema and build the collection store over it.

    :param pg_schema: (url, schema) tuple
    :ptype pg_schema: tuple[str, str]
    :return: the store
    :rtype: CollectionRequestStore
    """
    url, schema = pg_schema
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        runner = MigrationRunner()
        register_requests(runner)
        register_conversations(runner)
        await runner.apply_for_agent_schema(AsyncpgStore(conn))
        assert await runner.apply_for_agent_schema(AsyncpgStore(conn)) == 0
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
    config = DefaultCoreConfig()
    try:
        yield CollectionRequestStore(
            requests=ConversationRequestsCollection(registry, config, pool),
            answers=RequestAnswersCollection(registry, config, pool),
            deliveries=RequestDeliveriesCollection(registry, config, pool),
        )
    finally:
        await pool.close()


def _broker(store: CollectionRequestStore, **kwargs: Any) -> RequestBroker:
    return RequestBroker(store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier(), **kwargs)


def _approval(**overrides: Any) -> NewRequest:
    fields: dict[str, Any] = {
        "customer_id": _CUSTOMER,
        "kind": RequestKind.APPROVAL,
        "asker": _AGENT,
        "to": [_ALICE, _BOB],
        "payload": {"action_requests": [{"name": "send_mail", "args": {"to": "x"}}]},
        "conversation_id": _CONVERSATION,
        "interrupt_id": "i-1",
    }
    fields.update(overrides)
    return NewRequest(**fields)


async def test_round_trip_and_settle_once(store: CollectionRequestStore) -> None:
    """a recorded approval reads back whole, and two approvers at once settle it once."""
    broker = _broker(store)
    request = await broker.record(_approval(details={"ask_id": "kept"}))
    stored = await store.get(_CUSTOMER, request.request_id)
    assert stored is not None
    assert stored.payload["request"]["kind"] == "approval"
    assert stored.details == {"ask_id": "kept"} and stored.recipients == request.recipients
    assert [r.request_id for r in await store.open_requests(_CUSTOMER, _CONVERSATION)] == [request.request_id]

    results = await asyncio.gather(
        *(
            broker.answer(_CUSTOMER, request.request_id, Answerer(address=p, proved_by="session"), text="approve")
            for p in (_ALICE, _BOB)
        ),
        return_exceptions=True,
    )
    resumed = [r for r in results if not isinstance(r, BaseException) and r.resume is not None]
    assert len(resumed) == 1
    final = await store.get(_CUSTOMER, request.request_id)
    assert final is not None and final.status is RequestStatus.APPROVED
    assert await store.open_requests(_CUSTOMER, _CONVERSATION) == []


async def test_an_answerer_answers_once(store: CollectionRequestStore) -> None:
    """the second answer from the same answerer is dropped by the table, and refused."""
    broker = _broker(store)
    request = await broker.record(_approval(policy="n_of", policy_args={"n": 2}))
    alice = Answerer(address=_ALICE, proved_by="session")
    await broker.answer(_CUSTOMER, request.request_id, alice, text="approve")
    with pytest.raises(RequestRefused, match="already_answered"):
        await broker.answer(_CUSTOMER, request.request_id, alice, text="approve")
    assert len(await store.answers(_CUSTOMER, request.request_id)) == 1


async def test_one_claim_wins_and_a_dead_senders_claims_reopen(store: CollectionRequestStore) -> None:
    """of many senders one claims a copy; a dead sender's claim goes back to pending."""
    broker = _broker(store)
    request = await broker.record(_approval())
    claims = await asyncio.gather(
        *(broker.claim_delivery(_CUSTOMER, request.request_id, _ALICE, worker=f"w{i}") for i in range(6))
    )
    assert sum(1 for claim in claims if claim is not None) == 1
    reopened = await broker.reopen_claims_of([claim.claimed_by for claim in claims if claim is not None])  # type: ignore[misc]
    assert [row.recipient for row in reopened] == [_ALICE]
    again = await broker.claim_delivery(_CUSTOMER, request.request_id, _ALICE, worker="live")
    assert again is not None
    sent = await broker.mark_sent(again, channel="web")
    assert [row.request_id for _, row in await broker.unread(_CUSTOMER, _ALICE)] == [request.request_id]
    read = await broker.mark_read(_CUSTOMER, request.request_id, _ALICE)
    assert sent.date_sent is not None and read is not None and read.date_read is not None
    assert await broker.unread(_CUSTOMER, _ALICE) == []


async def test_a_held_call_runs_once(store: CollectionRequestStore) -> None:
    """two approvals of a held call at once run it once."""
    runner = _Runner()
    broker = _broker(store, held_runner=runner)
    request = await broker.record(_approval(held=True, interrupt_id=None))
    await asyncio.gather(
        *(
            broker.answer(_CUSTOMER, request.request_id, Answerer(address=p, proved_by="session"), text="yes")
            for p in (_ALICE, _BOB)
        ),
        return_exceptions=True,
    )
    assert runner.runs == 1


async def test_due_requests_expire(store: CollectionRequestStore) -> None:
    """a request past its time is found by the sweep and settles denied."""
    now = [datetime.now(UTC)]
    broker = RequestBroker(
        store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier(), clock=lambda: now[0]
    )
    request = await broker.record(_approval(expires_at=now[0] + timedelta(seconds=30)))
    assert await store.due(now[0], 10) == []
    now[0] += timedelta(minutes=1)
    results = await broker.expire_due()
    assert [r.request.request_id for r in results] == [request.request_id]
    assert results[0].request.status is RequestStatus.DENIED


async def test_yolo_round_trips_on_the_conversation(pg_schema: tuple[str, str], store: CollectionRequestStore) -> None:
    """v016's pair round-trips through ConversationsCollection, and its check refuses half a pair."""
    url, schema = pg_schema
    pool = await asyncpg.create_pool(
        url, min_size=1, max_size=2, server_settings={"search_path": f'"{schema}",public'}, init=init_connection
    )
    assert pool is not None
    try:
        registry = CollectionRegistry()
        registry.configure(l3_pool=SqlL3Backend(pool))
        conversations = ConversationsCollection(registry, DefaultCoreConfig(), pool)
        now = datetime.now(UTC)
        conversation = conversations.create(
            {
                "agent_id": uuid7(),
                "conversation_id": uuid7(),
                "customer_id": _CUSTOMER,
                "user_id": _ALICE.id,
                "channel_type": "web",
                "status": "active",
                "date_created": now,
                "date_updated": now,
                "message_count": 0,
            }
        )
        conversation.turn_yolo_on(_ALICE)
        await conversations.save_entity(conversation)
        row = await pool.fetchrow("SELECT yolo_by, yolo_since FROM conversations")
        assert row is not None and row["yolo_by"] == str(_ALICE) and row["yolo_since"] is not None
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE conversations SET yolo_since = NULL")
    finally:
        await pool.close()


def _question(**overrides: Any) -> NewRequest:
    fields: dict[str, Any] = {
        "customer_id": _CUSTOMER,
        "kind": RequestKind.QUESTION,
        "asker": _AGENT,
        "to": [_ALICE],
        "text": "Which tiles keep?",
        "details": {"order": 3},
    }
    fields.update(overrides)
    return NewRequest(**fields)


async def test_details_change_under_the_fence(store: CollectionRequestStore) -> None:
    """the app's details change after recording, and two changes at once both land."""
    broker = _broker(store)
    request = await broker.record(_question())
    await asyncio.gather(
        broker.update_details(_CUSTOMER, request.request_id, {"order": 9}, by=_ALICE),
        broker.update_details(_CUSTOMER, request.request_id, {"pinned": True}, by=_ALICE),
    )
    stored = await store.get(_CUSTOMER, request.request_id)
    assert stored is not None and stored.details == {"order": 9, "pinned": True}


async def test_a_reopen_takes_a_second_answer_and_keeps_the_first(store: CollectionRequestStore) -> None:
    """a revised answer is a new row under the next revision; the first stays."""
    broker = _broker(store)
    request = await broker.record(_question())
    alice = Answerer(address=_ALICE, proved_by="session")
    await broker.answer(_CUSTOMER, request.request_id, alice, value="3 and 7")
    revised = await broker.revise(_CUSTOMER, request.request_id, alice, value="only 7")
    assert revised.settled and revised.request.revision == 1
    stored = await store.get(_CUSTOMER, request.request_id)
    assert stored is not None and stored.revision == 1
    assert [item["value"] for item in (stored.outcome or {})["answers"]] == ["only 7"]
    kept = await store.answers(_CUSTOMER, request.request_id)
    assert [(item.revision, item.value) for item in kept] == [(0, "3 and 7"), (1, "only 7")]


async def test_an_answers_details_round_trip(store: CollectionRequestStore) -> None:
    """the app's own part of an answer is stored whole with it."""
    broker = _broker(store)
    request = await broker.record(_question(answer_shape=AnswerShape(type=AnswerShapeType.DETAILS)))
    tapped = {"picks": [{"tile": 3, "note": "hand looks off"}]}
    await broker.answer(_CUSTOMER, request.request_id, Answerer(address=_ALICE, proved_by="session"), details=tapped)
    (answer,) = await store.answers(_CUSTOMER, request.request_id)
    assert answer.details == tapped and answer.value is None


async def test_close_round_trips_and_stops_expiry(store: CollectionRequestStore) -> None:
    """the close stamp is stored apart from the status; a closed pending request is not due."""
    broker = _broker(store)
    soon = datetime.now(UTC) + timedelta(milliseconds=200)
    request = await broker.record(_question(expires_at=soon, closers=[_BOB]))
    closed = await broker.close(
        _CUSTOMER, request.request_id, Answerer(address=_BOB, proved_by="session"), note="the spell ended"
    )
    stored = await store.get(_CUSTOMER, request.request_id)
    assert stored == closed
    assert stored is not None and stored.closed_by == _BOB and stored.close_note == "the spell ended"
    assert stored.status is RequestStatus.PENDING and stored.closers == (_BOB,)
    await asyncio.sleep(0.3)
    assert await store.due(datetime.now(UTC), 10) == []


async def test_addressed_to_reads_the_recipients(store: CollectionRequestStore) -> None:
    """requests by recipient and status, from L3."""
    broker = _broker(store)
    to_alice = await broker.record(_question())
    to_bob = await broker.record(_question(to=[_BOB]))
    await broker.answer(_CUSTOMER, to_bob.request_id, Answerer(address=_BOB, proved_by="session"), value="ok")
    pending = await store.addressed_to(_CUSTOMER, _ALICE, [RequestStatus.PENDING])
    assert [item.request_id for item in pending] == [to_alice.request_id]
    assert await store.addressed_to(_CUSTOMER, _BOB, [RequestStatus.PENDING]) == []
    answered = await store.addressed_to(_CUSTOMER, None, [RequestStatus.ANSWERED])
    assert [item.request_id for item in answered] == [to_bob.request_id]


async def test_a_second_process_decides_on_what_the_first_wrote(
    pg_schema: tuple[str, str], store: CollectionRequestStore
) -> None:
    """two processes, each with its own L1: one closes a request the other read before; the other then sees
    it closed, so an answer is refused instead of passing on its stale copy."""
    url, schema = pg_schema
    pool = await asyncpg.create_pool(
        url, min_size=1, max_size=2, server_settings={"search_path": f'"{schema}",public'}, init=init_connection
    )
    assert pool is not None
    l1 = SQLiteBackend(db_name=f"requests_l1_{uuid7().hex}")
    metadata = sa.MetaData()
    for collection in (ConversationRequestsCollection, RequestAnswersCollection, RequestDeliveriesCollection):
        collection.schema.to_sqlalchemy_table(metadata)
    l1.initialize(metadata)
    registry = CollectionRegistry()
    registry.configure(l1_backend=l1, l3_pool=SqlL3Backend(pool))
    config = DefaultCoreConfig(collection_flush="ALWAYS")
    other = CollectionRequestStore(
        requests=ConversationRequestsCollection(registry, config, pool),
        answers=RequestAnswersCollection(registry, config, pool),
        deliveries=RequestDeliveriesCollection(registry, config, pool),
    )
    try:
        mine, theirs = _broker(store), _broker(other)
        request = await mine.record(_question())
        assert (await theirs.get(_CUSTOMER, request.request_id)) is not None  # now in the other's L1
        await mine.close(_CUSTOMER, request.request_id, Answerer(address=_AGENT, proved_by="session"), note="done")
        seen = await theirs.get(_CUSTOMER, request.request_id)
        assert seen is not None and seen.is_closed
        with pytest.raises(RequestRefused, match="closed"):
            await theirs.answer(_CUSTOMER, request.request_id, Answerer(address=_ALICE, proved_by="session"), value="x")
    finally:
        await pool.close()
        l1.reset()


async def test_each_request_schema_is_its_migrated_table(
    pg_schema: tuple[str, str], store: CollectionRequestStore
) -> None:
    """each request collection's declaration is the table v001-v003 leave: a column the migration gives a
    default the declaration lacks is a finding (a consumer's tier-parity check found three, 2026-12-04)."""
    url, schema = pg_schema  # the store fixture has migrated it
    conn = await asyncpg.connect(url, server_settings={"search_path": f'"{schema}",public'})
    try:
        await init_connection(conn)
        findings = await live_tier_parity_findings(
            conn, [ConversationRequestsCollection, RequestAnswersCollection, RequestDeliveriesCollection]
        )
    finally:
        await conn.close()
    assert not findings, "\n".join(findings)
