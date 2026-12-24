"""integration: the request broker joined to a caller's transaction, and one pending request per dedupe key.

pins what only a database can: a request recorded or answered ``within`` a caller's ``CallerTransaction``
commits and rolls back with it, its audit and listener events are heard only once it has committed, and the
caches hold what L3 ended with; a refused second answer or a duplicate pending key, met in a race on two
connections, rolls back its own savepoint and leaves the caller's transaction usable; v004's partial unique index
keeps one pending request per key in a tenant, freed when the request stops pending and refusing a reopen that would
take it back from a newer one (v005: a closed request holds no key); a request lands whole, its delivery rows with it;
and a request found overdue inside a caller's transaction expires on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid7

import asyncpg
import pytest
import sqlalchemy as sa

from threetears.agent.audit import AuditEvent
from threetears.conversations.requests import (
    Address,
    Answer,
    Answerer,
    CollectionRequestStore,
    ConversationRequest,
    ConversationRequestsCollection,
    DuplicatePendingError,
    MemoryRequestStore,
    NewRequest,
    RequestAnswersCollection,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestEvent,
    RequestKind,
    RequestRefused,
    RequestStatus,
    SessionVerifier,
    register_requests,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections import CallerTransaction, init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.captured import CapturedL3
from threetears.core.testing.plans import explain_statement, plan_uses_index

from .conftest import AsyncpgStore
from .static_resolver import StaticAddressResolver

pytestmark = pytest.mark.integration

_CUSTOMER = uuid7()
_AGENT = Address.agent(uuid7())
_PEER = Address.agent(uuid7())
_ALICE = Address.user(uuid7())
_BOB = Address.user(uuid7())


class _Heard:
    """an audit sink and a listener at once: keeps every event, in order."""

    def __init__(self) -> None:
        self.audit: list[str] = []
        self.events: list[str] = []

    async def emit(self, event: AuditEvent) -> None:
        self.audit.append(event.event_type)

    async def on_event(self, event: RequestEvent) -> None:
        self.events.append(event.kind)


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


@dataclass
class _Tiers:
    """the store, the collections under it, and the pool the caller's transactions are opened on."""

    store: CollectionRequestStore
    requests: ConversationRequestsCollection
    pool: asyncpg.Pool


@pytest.fixture
async def tiers(pg_schema: tuple[str, str]) -> AsyncIterator[_Tiers]:
    """migrate a fresh schema (twice: the second applies nothing) and build the store with an L1 over it.

    :param pg_schema: (url, schema) tuple
    :ptype pg_schema: tuple[str, str]
    :return: the tiers
    :rtype: _Tiers
    """
    url, schema = pg_schema
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        runner = MigrationRunner()
        register_requests(runner)
        await runner.apply_for_agent_schema(AsyncpgStore(conn))
        assert await runner.apply_for_agent_schema(AsyncpgStore(conn)) == 0
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(
        url, min_size=2, max_size=6, server_settings={"search_path": f'"{schema}",public'}, init=init_connection
    )
    assert pool is not None
    l1 = SQLiteBackend(db_name=f"requests_within_l1_{uuid7().hex}")
    metadata = sa.MetaData()
    for collection in (ConversationRequestsCollection, RequestAnswersCollection, RequestDeliveriesCollection):
        collection.schema.to_sqlalchemy_table(metadata)
    l1.initialize(metadata)
    registry = CollectionRegistry()
    registry.configure(l1_backend=l1, l3_pool=SqlL3Backend(pool))
    config = DefaultCoreConfig(collection_flush="ALWAYS")
    requests = ConversationRequestsCollection(registry, config, pool)
    store = CollectionRequestStore(
        requests=requests,
        answers=RequestAnswersCollection(registry, config, pool),
        deliveries=RequestDeliveriesCollection(registry, config, pool),
    )
    try:
        yield _Tiers(store=store, requests=requests, pool=pool)
    finally:
        await pool.close()
        l1.reset()


def _broker(tiers: _Tiers, heard: _Heard | None = None, **kwargs: Any) -> RequestBroker:
    return RequestBroker(
        store=tiers.store,
        resolver=StaticAddressResolver(),
        verifier=SessionVerifier(),
        audit=heard,
        listeners=(heard,) if heard is not None else (),
        **kwargs,
    )


def _knock(**overrides: Any) -> NewRequest:
    fields: dict[str, Any] = {
        "customer_id": _CUSTOMER,
        "kind": RequestKind.QUESTION,
        "asker": _AGENT,
        "to": [_PEER],
        "text": "talk?",
    }
    fields.update(overrides)
    return NewRequest(**fields)


def _peer() -> Answerer:
    return Answerer(address=_PEER, proved_by="session")


class _Abort(Exception):
    """raised in a caller's transaction to roll it back."""


async def _rows(pool: asyncpg.Pool, table: str, request_id: Any) -> int:
    count = await pool.fetchval(f"SELECT count(*) FROM {table} WHERE request_id = $1", request_id)
    return int(count)


# ---------------------------------------------------------------------------------------------- record within


async def test_record_within_commits_with_the_caller_and_is_heard_after(tiers: _Tiers) -> None:
    """the request and its delivery rows land when the caller commits; nobody hears of it before."""
    heard = _Heard()
    broker = _broker(tiers, heard)
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            request = await broker.record(_knock(), within=within)
            # the caller's transaction sees its own request; no other connection does, and nothing was announced
            assert await tiers.store.get(_CUSTOMER, request.request_id, conn=conn) is not None
            assert await _rows(tiers.pool, "conversation_requests", request.request_id) == 0
            assert heard.audit == [] and heard.events == []
    assert heard.audit == ["security.request.created"] and heard.events == ["recorded"]
    stored = await tiers.store.get(_CUSTOMER, request.request_id)
    assert stored is not None and stored.status is RequestStatus.PENDING
    assert await _rows(tiers.pool, "conversation_request_deliveries", request.request_id) == 1


async def test_record_within_rolls_back_with_the_caller_and_is_never_heard(tiers: _Tiers) -> None:
    """a caller that rolls back leaves no request, no delivery row, and no event."""
    heard = _Heard()
    broker = _broker(tiers, heard)
    async with tiers.pool.acquire() as conn:
        with pytest.raises(_Abort):
            async with CallerTransaction(conn) as within:
                request = await broker.record(_knock(), within=within)
                raise _Abort
    assert await tiers.store.get(_CUSTOMER, request.request_id) is None
    assert await _rows(tiers.pool, "conversation_requests", request.request_id) == 0
    assert await _rows(tiers.pool, "conversation_request_deliveries", request.request_id) == 0
    assert heard.audit == [] and heard.events == []


# ---------------------------------------------------------------------------------------------- answer within


async def test_answer_within_settles_with_the_caller_and_the_cache_holds_the_settle(tiers: _Tiers) -> None:
    """an accept answered in the caller's transaction settles there; once it commits every read sees it settled."""
    heard = _Heard()
    broker = _broker(tiers, heard)
    request = await broker.record(_knock())
    # a read by key puts the pending row in L1: the commit must not leave it there
    cached = await tiers.requests.get((_CUSTOMER, request.request_id))
    assert cached is not None and cached.to_dict()["status"] == RequestStatus.PENDING.value
    heard.audit.clear()
    heard.events.clear()
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            result = await broker.answer(_CUSTOMER, request.request_id, _peer(), text="yes", within=within)
            assert result.settled and result.request.status is RequestStatus.ANSWERED
            outside = await tiers.store.get(_CUSTOMER, request.request_id)
            assert outside is not None and outside.status is RequestStatus.PENDING
            assert heard.audit == [] and heard.events == []
    assert heard.events == ["answered", "settled"]
    assert heard.audit == ["security.request.answered", "security.request.approved"]
    entity = await tiers.requests.get((_CUSTOMER, request.request_id))
    assert entity is not None and entity.to_dict()["status"] == RequestStatus.ANSWERED.value
    settled = await tiers.store.get(_CUSTOMER, request.request_id)
    assert settled is not None and settled.status is RequestStatus.ANSWERED
    assert len(await tiers.store.answers(_CUSTOMER, request.request_id)) == 1


async def test_answer_within_rolls_back_with_the_caller_and_can_be_answered_again(tiers: _Tiers) -> None:
    """a rolled-back answer leaves the request pending with no answer and no event; answering again works."""
    heard = _Heard()
    broker = _broker(tiers, heard)
    request = await broker.record(_knock())
    heard.audit.clear()
    heard.events.clear()
    async with tiers.pool.acquire() as conn:
        with pytest.raises(_Abort):
            async with CallerTransaction(conn) as within:
                await broker.answer(_CUSTOMER, request.request_id, _peer(), text="yes", within=within)
                raise _Abort
    assert heard.audit == [] and heard.events == []
    entity = await tiers.requests.get((_CUSTOMER, request.request_id))
    assert entity is not None and entity.to_dict()["status"] == RequestStatus.PENDING.value
    assert await tiers.store.answers(_CUSTOMER, request.request_id) == []
    again = await broker.answer(_CUSTOMER, request.request_id, _peer(), text="yes")
    assert again.settled and again.request.status is RequestStatus.ANSWERED


async def test_record_and_answer_in_one_transaction(tiers: _Tiers) -> None:
    """a request recorded and answered in the same caller's transaction is found, settled, and heard once."""
    heard = _Heard()
    broker = _broker(tiers, heard)
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            request = await broker.record(_knock(), within=within)
            result = await broker.answer(_CUSTOMER, request.request_id, _peer(), text="yes", within=within)
            assert result.settled
    assert heard.events == ["recorded", "answered", "settled"]
    stored = await tiers.store.get(_CUSTOMER, request.request_id)
    assert stored is not None and stored.status is RequestStatus.ANSWERED


async def test_a_held_call_is_not_answered_within(tiers: _Tiers) -> None:
    """a held call runs once and cannot roll back with the caller, so answering it within one is refused."""
    runner = _Runner()
    broker = _broker(tiers, held_runner=runner)
    request = await broker.record(
        _knock(
            kind=RequestKind.APPROVAL,
            to=[_ALICE],
            payload={"action_requests": [{"name": "send_mail", "args": {}}]},
            held=True,
        )
    )
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            with pytest.raises(RequestRefused) as refused:
                await broker.answer(
                    _CUSTOMER,
                    request.request_id,
                    Answerer(address=_ALICE, proved_by="session"),
                    text="yes",
                    within=within,
                )
    assert refused.value.code == "held_in_transaction"
    assert runner.runs == 0
    assert await tiers.store.answers(_CUSTOMER, request.request_id) == []


# ---------------------------------------------------------------------------------------------- savepoints, races


def _answer_of(request: ConversationRequest, answerer: Address) -> Answer:
    return Answer(
        customer_id=_CUSTOMER,
        request_id=request.request_id,
        answer_id=uuid7(),
        answerer=answerer,
        fills=answerer,
        proved_by="session",
        decisions=None,
        value="yes",
        text=None,
        date_created=datetime.now(UTC),
    )


async def _hold_open(tiers: _Tiers, write: Any, written: asyncio.Event, release: asyncio.Event) -> Any:
    """write in a caller's transaction on its own connection, and hold it open, uncommitted, until released.

    :param tiers: the tiers
    :ptype tiers: _Tiers
    :param write: called with the transaction, its result returned once committed
    :ptype write: Any
    :param written: set once the write is made
    :ptype written: asyncio.Event
    :param release: commit once set
    :ptype release: asyncio.Event
    :return: what ``write`` returned
    :rtype: Any
    """
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            result = await write(within)
            written.set()
            await release.wait()
    return result


@contextlib.asynccontextmanager
async def _released(release: asyncio.Event, *tasks: asyncio.Task[Any]) -> AsyncIterator[None]:
    """on the way out, however the body ended: let every held transaction go and wait for each task, cancelling one
    still stuck after ten seconds, so a failing test leaves no connection checked out for the pool's close to wait on.

    :param release: what the held transactions wait for
    :ptype release: asyncio.Event
    :param tasks: the tasks to see finished
    :ptype tasks: asyncio.Task[Any]
    :return: nothing
    :rtype: AsyncIterator[None]
    """
    try:
        yield
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(task), 10)
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_a_second_answer_met_in_a_race_leaves_the_callers_transaction_usable(tiers: _Tiers) -> None:
    """the same answerer's answer, held uncommitted on one connection, refuses the other's insert once it commits:
    the refusal rolls back the loser's savepoint only, and the loser's transaction goes on and commits."""
    request = await _broker(tiers).record(_knock(to=[_ALICE, _BOB], policy="all"))
    written, release = asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(
        _hold_open(
            tiers,
            lambda within: tiers.store.add_answer(_answer_of(request, _ALICE), conn=within.conn),
            written,
            release,
        )
    )
    async with _released(release, first):
        await asyncio.wait_for(written.wait(), 10)
        async with tiers.pool.acquire() as conn, CallerTransaction(conn):
            racing = asyncio.create_task(tiers.store.add_answer(_answer_of(request, _ALICE), conn=conn))
            async with _released(release, racing):
                await asyncio.sleep(0.3)
                assert not racing.done()  # waiting on the first's uncommitted row
                release.set()
                assert await first is True
                assert await racing is False
            # the transaction is still usable: it takes another answer, and commits
            assert await tiers.store.add_answer(_answer_of(request, _BOB), conn=conn) is True
    answerers = sorted(str(answer.answerer) for answer in await tiers.store.answers(_CUSTOMER, request.request_id))
    assert answerers == sorted([str(_ALICE), str(_BOB)])


async def test_a_duplicate_pending_key_met_in_a_race_is_refused_naming_the_winner(tiers: _Tiers) -> None:
    """two knocks with one key on two connections: the second waits on the first's uncommitted row, is refused
    ``duplicate_pending`` naming the first once it commits, and its caller's transaction goes on and commits."""
    broker = _broker(tiers)
    written, release = asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(
        _hold_open(tiers, lambda within: broker.record(_knock(dedupe_key="pair"), within=within), written, release)
    )
    async with _released(release, first):
        await asyncio.wait_for(written.wait(), 10)
        async with tiers.pool.acquire() as conn, CallerTransaction(conn) as within:
            racing = asyncio.create_task(
                broker.record(_knock(asker=_PEER, to=[_AGENT], dedupe_key="pair"), within=within)
            )
            async with _released(release, racing):
                await asyncio.sleep(0.3)
                assert not racing.done()
                release.set()
                winner = await first
                with pytest.raises(RequestRefused) as refused:
                    await racing
            assert refused.value.code == "duplicate_pending"
            assert refused.value.existing_request_id == winner.request_id
            other = await broker.record(_knock(dedupe_key="another pair"), within=within)
    pending = await tiers.store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING])
    assert sorted(str(request.request_id) for request in pending) == sorted(
        [str(winner.request_id), str(other.request_id)]
    )


async def test_the_loser_of_a_rolled_back_winner_is_recorded(tiers: _Tiers) -> None:
    """a pending key held by a transaction that rolls back holds nothing: the waiting record goes through."""
    broker = _broker(tiers)
    written, release = asyncio.Event(), asyncio.Event()

    async def roll_back() -> None:
        async with tiers.pool.acquire() as conn:
            with pytest.raises(_Abort):
                async with CallerTransaction(conn) as within:
                    await broker.record(_knock(dedupe_key="pair"), within=within)
                    written.set()
                    await release.wait()
                    raise _Abort

    first = asyncio.create_task(roll_back())
    async with _released(release, first):
        await asyncio.wait_for(written.wait(), 10)
        racing = asyncio.create_task(broker.record(_knock(asker=_PEER, to=[_AGENT], dedupe_key="pair")))
        async with _released(release, racing):
            await asyncio.sleep(0.3)
            assert not racing.done()
            release.set()
            await first
            recorded = await racing
    assert recorded.status is RequestStatus.PENDING and recorded.dedupe_key == "pair"


# ---------------------------------------------------------------------------------------------- dedupe, no within


async def test_one_pending_request_per_key_without_within(tiers: _Tiers) -> None:
    """without a caller's transaction the index still refuses the second, naming the first; no row is left."""
    broker = _broker(tiers)
    first = await broker.record(_knock(dedupe_key="pair"))
    with pytest.raises(RequestRefused) as refused:
        await broker.record(_knock(asker=_PEER, to=[_AGENT], dedupe_key="pair"))
    assert refused.value.code == "duplicate_pending" and refused.value.existing_request_id == first.request_id
    pending = await tiers.store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING])
    assert [request.request_id for request in pending] == [first.request_id]
    assert int(await tiers.pool.fetchval("SELECT count(*) FROM conversation_request_deliveries")) == 1


async def test_concurrent_records_with_one_key_leave_one(tiers: _Tiers) -> None:
    """however close, of six records with one key one is pending and five are refused naming it."""
    broker = _broker(tiers)
    results = await asyncio.gather(
        *(broker.record(_knock(dedupe_key="pair")) for _ in range(6)), return_exceptions=True
    )
    recorded = [result for result in results if isinstance(result, ConversationRequest)]
    refused = [result for result in results if isinstance(result, RequestRefused)]
    assert len(recorded) == 1 and len(refused) == 5
    assert {item.existing_request_id for item in refused} == {recorded[0].request_id}


async def test_the_key_is_freed_when_the_request_settles(tiers: _Tiers) -> None:
    """a settled request leaves the index: the next knock with its key is recorded."""
    broker = _broker(tiers)
    first = await broker.record(_knock(dedupe_key="pair"))
    await broker.answer(_CUSTOMER, first.request_id, _peer(), text="no")
    second = await broker.record(_knock(dedupe_key="pair"))
    assert second.status is RequestStatus.PENDING and second.request_id != first.request_id


async def test_requests_without_a_key_are_never_deduped(tiers: _Tiers) -> None:
    """NULL keys are outside the index: any number may be pending."""
    broker = _broker(tiers)
    for _ in range(3):
        await broker.record(_knock())
    assert len(await tiers.store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING])) == 3


async def test_the_key_reads_back(tiers: _Tiers) -> None:
    """``dedupe_key`` round-trips through the row, by key and by listing."""
    broker = _broker(tiers)
    first = await broker.record(_knock(dedupe_key="pair"))
    stored = await tiers.store.get(_CUSTOMER, first.request_id)
    assert stored is not None and stored.dedupe_key == "pair"
    listed = await tiers.store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING])
    assert [request.dedupe_key for request in listed] == ["pair"]


# ---------------------------------------------------------------------------------------------- dedupe, on reopen


async def _settled_then_retaken(broker: RequestBroker) -> tuple[ConversationRequest, ConversationRequest]:
    """a keyed question answered, then a newer one recorded with its key: the first settled, the second pending."""
    first = await broker.record(_knock(dedupe_key="pair"))
    await broker.answer(_CUSTOMER, first.request_id, _peer(), text="no")
    second = await broker.record(_knock(dedupe_key="pair"))
    return first, second


async def test_reopen_of_a_key_a_newer_request_holds_is_refused_naming_it(tiers: _Tiers) -> None:
    """the index refuses the reopen's write; the broker says ``duplicate_pending`` naming the holder, and every tier
    still holds the first request settled."""
    broker = _broker(tiers)
    first, second = await _settled_then_retaken(broker)
    with pytest.raises(RequestRefused) as reopened:
        await broker.reopen(_CUSTOMER, first.request_id, _peer())
    with pytest.raises(RequestRefused) as revised:
        await broker.revise(_CUSTOMER, first.request_id, _peer(), text="yes after all")
    for refused in (reopened, revised):
        assert refused.value.code == "duplicate_pending"
        assert refused.value.existing_request_id == second.request_id
    stored = await tiers.store.get(_CUSTOMER, first.request_id)
    assert stored is not None and stored.status is RequestStatus.ANSWERED
    entity = await tiers.requests.get((_CUSTOMER, first.request_id))
    assert entity is not None and entity.to_dict()["status"] == RequestStatus.ANSWERED.value
    pending = await tiers.store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING])
    assert [request.request_id for request in pending] == [second.request_id]
    assert len(await tiers.store.answers(_CUSTOMER, first.request_id)) == 1


async def test_a_refused_replace_on_a_callers_transaction_leaves_it_usable(tiers: _Tiers) -> None:
    """``replace`` on ``conn`` writes a keyed pending row in a savepoint: the refusal names the holder, and the
    caller's transaction reads on and commits."""
    broker = _broker(tiers)
    first, second = await _settled_then_retaken(broker)
    settled = await tiers.store.get(_CUSTOMER, first.request_id)
    assert settled is not None
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            with pytest.raises(DuplicatePendingError) as raised:
                await tiers.store.replace(
                    replace(settled, status=RequestStatus.PENDING, version=datetime.now(UTC)),
                    expected=settled.version,
                    conn=conn,
                )
            assert raised.value.existing_request_id == second.request_id
            read = await tiers.store.get(_CUSTOMER, first.request_id, conn=conn)
            assert read is not None and read.status is RequestStatus.ANSWERED
            other = await broker.record(_knock(dedupe_key="another pair"), within=within)
    assert await tiers.store.get(_CUSTOMER, other.request_id) is not None


async def test_reopen_takes_the_key_back_when_nobody_holds_it(tiers: _Tiers) -> None:
    """with the key free the reopen goes through, and the reopened request holds the key again."""
    broker = _broker(tiers)
    first = await broker.record(_knock(dedupe_key="pair"))
    await broker.answer(_CUSTOMER, first.request_id, _peer(), text="no")
    reopened = await broker.reopen(_CUSTOMER, first.request_id, _peer())
    assert reopened.request.status is RequestStatus.PENDING
    with pytest.raises(RequestRefused) as refused:
        await broker.record(_knock(asker=_PEER, to=[_AGENT], dedupe_key="pair"))
    assert refused.value.existing_request_id == first.request_id


# ---------------------------------------------------------------------------------------------- dedupe, on close


def _asker() -> Answerer:
    return Answerer(address=_AGENT, proved_by="session")


async def test_closing_a_keyed_request_frees_its_key(tiers: _Tiers) -> None:
    """a closed request stays pending, but the index no longer holds its key: a new knock with it is recorded."""
    broker = _broker(tiers)
    first = await broker.record(_knock(dedupe_key="pair"))
    closed = await broker.close(_CUSTOMER, first.request_id, _asker(), note="talked elsewhere")
    assert closed.status is RequestStatus.PENDING and closed.is_closed
    second = await broker.record(_knock(dedupe_key="pair"))
    assert second.status is RequestStatus.PENDING
    assert await tiers.store.pending_with_key(_CUSTOMER, "pair") == second.request_id


async def test_reopening_a_closed_request_whose_key_a_newer_one_holds_is_refused(tiers: _Tiers) -> None:
    """the reopen would take the key back from the newer request: the index refuses it, named, and it stays closed."""
    broker = _broker(tiers)
    first = await broker.record(_knock(dedupe_key="pair"))
    await broker.close(_CUSTOMER, first.request_id, _asker(), note="talked elsewhere")
    second = await broker.record(_knock(dedupe_key="pair"))
    with pytest.raises(RequestRefused) as refused:
        await broker.reopen(_CUSTOMER, first.request_id, _peer())
    assert refused.value.code == "duplicate_pending"
    assert refused.value.existing_request_id == second.request_id
    stored = await tiers.store.get(_CUSTOMER, first.request_id)
    assert stored is not None and stored.is_closed


async def test_v005_leaves_only_the_unclosed_key_index_and_reruns_as_a_no_op(
    tiers: _Tiers, pg_schema: tuple[str, str]
) -> None:
    """v004's index is gone and v005's stands; running v005 again changes neither."""
    url, schema = pg_schema
    v005 = register_requests(MigrationRunner()).versions[5]
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        for _ in range(2):
            await v005(AsyncpgStore(conn))  # type: ignore[arg-type]
            names = await conn.fetch(
                "SELECT indexname FROM pg_indexes WHERE schemaname = $1 AND tablename = 'conversation_requests'"
                " AND indexname LIKE 'uq_conv_requests_%'",
                schema,
            )
            assert [row["indexname"] for row in names] == ["uq_conv_requests_unclosed_dedupe"]
    finally:
        await conn.close()


# ---------------------------------------------------------------------------------------------- a request lands whole


async def test_a_refused_delivery_row_leaves_no_row_of_the_request(tiers: _Tiers) -> None:
    """without ``conn`` the request and its delivery rows are one transaction: a delivery row the database refuses
    (here a NUL character, which no text column takes) leaves no request row behind, so the same request can be
    recorded again."""
    memory = MemoryRequestStore()
    request = await RequestBroker(store=memory, resolver=StaticAddressResolver(), verifier=SessionVerifier()).record(
        _knock(to=[_PEER, _ALICE])
    )
    good, other = await memory.deliveries(_CUSTOMER, request.request_id)
    with pytest.raises(asyncpg.PostgresError):
        await tiers.store.insert(request, [good, replace(other, failure="refused\x00")])
    assert await _rows(tiers.pool, "conversation_requests", request.request_id) == 0
    assert await _rows(tiers.pool, "conversation_request_deliveries", request.request_id) == 0
    assert await tiers.store.get(_CUSTOMER, request.request_id) is None
    await tiers.store.insert(request, [good, other])
    assert await _rows(tiers.pool, "conversation_request_deliveries", request.request_id) == 2


# ---------------------------------------------------------------------------------------------- overdue, within


class _Clock:
    """a clock the test moves."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


async def test_an_overdue_request_recorded_within_expires_within(tiers: _Tiers) -> None:
    """recorded and answered past its time in one caller's transaction: the expiry is made on that transaction (the
    store's pool cannot see the uncommitted row), refused ``not_pending``, and heard once the caller commits."""
    heard = _Heard()
    clock = _Clock()
    broker = _broker(tiers, heard, clock=clock)
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            request = await broker.record(_knock(expires_at=clock.now + timedelta(minutes=5)), within=within)
            clock.now += timedelta(minutes=10)
            with pytest.raises(RequestRefused) as refused:
                await asyncio.wait_for(
                    broker.answer(_CUSTOMER, request.request_id, _peer(), text="yes", within=within), 10
                )
            assert refused.value.code == "not_pending"
            assert heard.events == []
    assert heard.events == ["recorded", "expired"]
    stored = await tiers.store.get(_CUSTOMER, request.request_id)
    assert stored is not None and stored.status is RequestStatus.EXPIRED


async def test_an_overdue_request_the_caller_holds_locked_expires_without_waiting(tiers: _Tiers) -> None:
    """a committed request whose row the caller's transaction already wrote: the expiry takes no second connection,
    so it never waits on the caller's own row lock."""
    clock = _Clock()
    broker = _broker(tiers, clock=clock)
    request = await broker.record(_knock(expires_at=clock.now + timedelta(minutes=5)))
    clock.now += timedelta(minutes=10)
    async with tiers.pool.acquire() as conn:
        async with CallerTransaction(conn) as within:
            await conn.execute(
                "UPDATE conversation_requests SET details = details WHERE customer_id = $1 AND request_id = $2",
                _CUSTOMER,
                request.request_id,
            )
            with pytest.raises(RequestRefused) as refused:
                await asyncio.wait_for(
                    broker.answer(_CUSTOMER, request.request_id, _peer(), text="yes", within=within), 10
                )
            assert refused.value.code == "not_pending"
    stored = await tiers.store.get(_CUSTOMER, request.request_id)
    assert stored is not None and stored.status is RequestStatus.EXPIRED


# ---------------------------------------------------------------------------------------------- the index's plan

#: requests seeded: past the size where the planner would rather scan than use an index
_SEEDED = 6000


async def test_uq_conv_requests_unclosed_dedupe(tiers: _Tiers) -> None:
    """Flips if ``CollectionRequestStore.pending_with_key`` stops reading uq_conv_requests_unclosed_dedupe (it would
    read every request of the tenant), or the index stops refusing a second pending, unclosed request with one key,
    or starts refusing a closed one beside it."""
    keyed_customer = uuid7()
    async with tiers.pool.acquire() as conn:
        # three tenants; each pending row with a key of its own, every fifth row settled under the next row's key
        await conn.execute(
            "INSERT INTO conversation_requests (customer_id, request_id, kind, status, asker, to_addresses,"
            " recipients, policy, policy_args, allow_agent_approvers, never_skippable, answer_shape, payload,"
            " held, auto_approved, on_timeout, date_created, date_updated, dedupe_key)"
            " SELECT ($1::uuid[])[1 + g % 3], gen_random_uuid(), 'question',"
            " CASE WHEN g % 5 = 0 THEN 'answered' ELSE 'pending' END, 'agent:a', '[]', '[]', 'any', '{}',"
            " false, false, '{\"type\": \"text\"}', '{}', false, false, 'expire', now(), now(),"
            " 'key-' || CASE WHEN g % 5 = 0 THEN g + 1 ELSE g END"
            f" FROM generate_series(1, {_SEEDED}) g",
            [keyed_customer, uuid7(), uuid7()],
        )
        await conn.execute("ANALYZE conversation_requests")
        wanted = await conn.fetchrow(
            "SELECT request_id, dedupe_key FROM conversation_requests"
            " WHERE customer_id = $1 AND status = 'pending' LIMIT 1",
            keyed_customer,
        )
        assert wanted is not None
        captured = CapturedL3(real=conn)
        found = await tiers.store.pending_with_key(keyed_customer, wanted["dedupe_key"], conn=captured)
        assert found == wanted["request_id"]
        (sql, args), *rest = captured.asked
        assert not rest, captured.asked
        plan = await explain_statement(conn, sql, *args)
        assert plan_uses_index(plan, "uq_conv_requests_unclosed_dedupe"), json.dumps(plan.plan)
        # a closed pending request with the key is outside the index, and the read still names the unclosed one
        await conn.execute(
            "INSERT INTO conversation_requests (customer_id, request_id, kind, status, asker, to_addresses,"
            " recipients, policy, policy_args, allow_agent_approvers, never_skippable, answer_shape, payload,"
            " held, auto_approved, on_timeout, date_created, date_updated, dedupe_key, closed_by, date_closed)"
            " VALUES ($1, gen_random_uuid(), 'question', 'pending', 'agent:a', '[]', '[]', 'any', '{}', false,"
            " false, '{\"type\": \"text\"}', '{}', false, false, 'expire', now(), now(), $2, 'agent:a', now())",
            keyed_customer,
            wanted["dedupe_key"],
        )
        assert (
            await tiers.store.pending_with_key(keyed_customer, wanted["dedupe_key"], conn=conn)
            == (wanted["request_id"])
        )
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_conv_requests_unclosed_dedupe"):
            await conn.execute(
                "INSERT INTO conversation_requests (customer_id, request_id, kind, status, asker, to_addresses,"
                " recipients, policy, policy_args, allow_agent_approvers, never_skippable, answer_shape, payload,"
                " held, auto_approved, on_timeout, date_created, date_updated, dedupe_key)"
                " VALUES ($1, gen_random_uuid(), 'question', 'pending', 'agent:a', '[]', '[]', 'any', '{}', false,"
                " false, '{\"type\": \"text\"}', '{}', false, false, 'expire', now(), now(), $2)",
                keyed_customer,
                wanted["dedupe_key"],
            )
