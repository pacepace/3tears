"""
integration: a request recorded in one pod reaches a receiver connected to another.

two pods share one Postgres and one bus, each with its own registry, collections, broker, sender and stream. what
is pinned: the other pod hands a request over because the collection told it the row changed, with nothing else
published; a receiver's confirmation may come to either pod, and the next in the conversation follows; a pod that
heard nothing finds the row at its next look; a claim whose pod died is handed over by another.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

import asyncpg
import pytest
from pydantic import BaseModel

from threetears.conversations.requests import (
    Address,
    Answerer,
    CollectionRequestStore,
    ConversationRequestsCollection,
    DeliverySender,
    DeliveryStatus,
    NewRequest,
    RequestAnswersCollection,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestKind,
    RequestRefused,
    SessionVerifier,
    StaleRequestError,
    StoredNotice,
    StreamChannel,
    register_requests,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections import init_connection
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.kv import FakeNatsClient
from threetears.nats import set_default_namespace

from .conftest import AsyncpgStore
from .static_resolver import StaticAddressResolver

pytestmark = pytest.mark.integration

_CUSTOMER = uuid7()
_ASKER = Address.agent(uuid7())
_HELPER = Address.agent(uuid7())
_ALICE = Address.user(uuid7())

#: longer than any test takes: a pod whose looks are this far apart delivers only what it is told of
_NEVER = 600.0


class _Bus(FakeNatsClient):
    """a bus that loses every message published while it is deaf, and counts the subjects it carried."""

    def __init__(self) -> None:
        super().__init__()
        self.deaf = False
        self.subjects: set[str] = set()

    async def publish(
        self, *args: Any, subject: Any = None, message: BaseModel | None = None, reply_to: Any = None
    ) -> None:
        self.subjects.add(subject.path)
        if not self.deaf:
            await super().publish(*args, subject=subject, message=message, reply_to=reply_to)


class _Pod:
    """one process's half of everything."""

    def __init__(self, pool: Any, bus: _Bus, name: str, *, look_every: float, clock: Callable[[], datetime]) -> None:
        self.registry = CollectionRegistry()
        self.registry.configure(l3_pool=SqlL3Backend(pool), l2_client=bus, kv_key_scope=name)
        config = DefaultCoreConfig()
        self.store = CollectionRequestStore(
            requests=ConversationRequestsCollection(self.registry, config, pool, nats_client=bus),
            answers=RequestAnswersCollection(self.registry, config, pool, nats_client=bus),
            deliveries=RequestDeliveriesCollection(self.registry, config, pool, nats_client=bus),
        )
        self.broker = RequestBroker(
            store=self.store,
            resolver=StaticAddressResolver(),
            verifier=SessionVerifier(),
            clock=clock,
            stores_notices_for=lambda asker: asker.is_agent,
        )
        self.stream = StreamChannel(heartbeat=_NEVER, look_every=look_every)
        self.sender = DeliverySender(broker=self.broker, store=self.store, routes={"agent": self.stream}, worker=name)
        self.broker.add_listener(self.sender)
        self.stop_hearing = self.sender.follow_rows(self.registry)

    async def say(self, text: str, conversation: UUID) -> UUID:
        asked = await self.broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=RequestKind.MESSAGE,
                asker=_ASKER,
                to=[_HELPER],
                text=text,
                conversation_id=conversation,
            )
        )
        return asked.request_id

    async def confirm(self, body: dict[str, Any]) -> Any:
        return await self.broker.confirm_delivery(
            _CUSTOMER, UUID(body["delivery_id"]), _HELPER, handover=body["handover"], channel="stream"
        )


class _Receiver:
    """a confirming receiver connected to one pod, its events as they come."""

    def __init__(self, pod: _Pod, address: Address = _HELPER) -> None:
        self._address = address
        self._events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._task = asyncio.create_task(self._read(pod))

    async def _read(self, pod: _Pod) -> None:
        me = self._address
        async for body in pod.stream.follow(me, look=lambda: pod.sender.sweep(recipient=me), confirms=True):
            self._events.put_nowait(body)

    async def next(self, timeout: float = 5) -> dict[str, Any]:
        body = await asyncio.wait_for(self._events.get(), timeout)
        assert body is not None
        return body

    async def nothing(self) -> None:
        await asyncio.sleep(0.3)
        assert self._events.empty()

    async def leave(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


class _World:
    """two pods, one database, one bus, one clock."""

    def __init__(self, pool: Any) -> None:
        self.pool = pool
        self.bus = _Bus()
        self.ahead = timedelta()
        self.pods: list[_Pod] = []

    async def pod(self, *, look_every: float = _NEVER) -> _Pod:
        made = _Pod(
            self.pool,
            self.bus,
            f"pod-{len(self.pods)}",
            look_every=look_every,
            clock=lambda: datetime.now(UTC) + self.ahead,
        )
        await made.registry.start_invalidation_listener(self.bus)
        self.pods.append(made)
        return made


@pytest.fixture
async def world(pg_schema: tuple[str, str]) -> AsyncIterator[_World]:
    set_default_namespace("reqpods")
    url, schema = pg_schema
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        runner = MigrationRunner()
        register_requests(runner)
        await runner.apply_for_agent_schema(AsyncpgStore(conn))
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(
        url, min_size=1, max_size=6, server_settings={"search_path": f'"{schema}",public'}, init=init_connection
    )
    assert pool is not None
    made = _World(pool)
    try:
        yield made
    finally:
        for pod in made.pods:
            await pod.registry.stop_invalidation_listener()
        await pool.close()


async def test_a_request_reaches_the_pod_its_receiver_is_on_and_the_next_follows(world: _World) -> None:
    here, there = await world.pod(), await world.pod()
    receiver = _Receiver(there)
    await receiver.nothing()
    talk = uuid7()
    first, second = await here.say("one", talk), await here.say("two", talk)
    got = await receiver.next()
    assert got["request_id"] == str(first) and got["text"] == "one"
    await receiver.nothing()  # the second waits for the first
    sent = await here.confirm(got)  # the confirmation comes to the other pod
    assert sent.status is DeliveryStatus.SENT and sent.claimed_by == "pod-1"
    assert (await receiver.next())["request_id"] == str(second)
    assert {path.rsplit(".", 1)[-1] for path in world.bus.subjects} == {"invalidate"}
    await receiver.leave()


async def test_a_pod_that_heard_nothing_finds_it_at_its_next_look(world: _World) -> None:
    here, there = await world.pod(), await world.pod(look_every=0.5)
    receiver = _Receiver(there)
    await receiver.nothing()
    world.bus.deaf = True
    request_id = await here.say("lost on the way", uuid7())
    assert (await receiver.next())["request_id"] == str(request_id)
    await receiver.leave()


async def test_what_a_dead_pod_was_handing_over_goes_from_another(world: _World) -> None:
    here, there = await world.pod(), await world.pod()
    receiver = _Receiver(there)
    await receiver.nothing()
    request_id = await here.say("half way", uuid7())
    lost = await receiver.next()
    await receiver.leave()  # the pod and its stream are gone before the receiver confirmed
    again = _Receiver(here)
    await again.nothing()  # still in its time
    world.ahead = timedelta(seconds=31)
    here.stream.wake(_HELPER)
    body = await again.next()
    assert body["request_id"] == str(request_id) and body["handover"] == lost["handover"] + 1
    assert await here.confirm(lost) is None
    assert (await here.confirm(body)).status is DeliveryStatus.SENT
    await again.leave()


async def test_a_pod_that_stopped_hearing_rows_is_not_told(world: _World) -> None:
    here, there = await world.pod(), await world.pod()
    receiver = _Receiver(there)
    await receiver.nothing()
    there.stop_hearing()
    await here.say("unheard", uuid7())
    await receiver.nothing()
    await receiver.leave()


def _question() -> NewRequest:
    return NewRequest(
        customer_id=_CUSTOMER,
        kind=RequestKind.QUESTION,
        asker=_ASKER,
        to=[_ALICE, Address.user(uuid7())],
        text="Which?",
        policy="n_of",
        policy_args={"n": 2},
    )


async def _rows(pool: Any) -> int:
    count: int = await pool.fetchval("SELECT count(*) FROM conversation_requests")
    deliveries: int = await pool.fetchval("SELECT count(*) FROM conversation_request_deliveries")
    assert deliveries == count + 1  # the question went to two; every notice goes to one
    return count


async def test_an_answer_taken_in_one_pod_reaches_the_asker_on_another(world: _World) -> None:
    here, there = await world.pod(), await world.pod()
    asked = await here.broker.record(_question())
    asker = _Receiver(there, _ASKER)
    await asker.nothing()
    await here.broker.answer(_CUSTOMER, asked.request_id, Answerer(address=_ALICE, proved_by="session"), text="three")
    body = await asker.next()
    assert (body["type"], body["event"], body["answer"]) == ("notice", "answered", "three")
    await asker.leave()


async def test_a_notice_is_stored_with_its_answer_or_not_at_all(world: _World) -> None:
    """with the caller's transaction, and with a write the table refuses."""
    pod = await world.pod()
    asked = await pod.broker.record(_question())
    alice = Answerer(address=_ALICE, proved_by="session")
    async with world.pool.acquire() as conn:
        with pytest.raises(RuntimeError):
            async with CallerTransaction(conn) as within:
                await pod.broker.answer(_CUSTOMER, asked.request_id, alice, text="three", within=within)
                raise RuntimeError("the caller changed its mind")
    assert await _rows(world.pool) == 1 and await pod.store.answers(_CUSTOMER, asked.request_id) == []
    results = await asyncio.gather(
        *(pod.broker.answer(_CUSTOMER, asked.request_id, alice, text="three") for _ in range(4)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, RequestRefused) for result in results) == 3
    assert await _rows(world.pool) == 2  # one answer stored, one notice
    stale = await pod.store.get(_CUSTOMER, asked.request_id)
    other = await pod.store.get(_CUSTOMER, asked.request_id)
    assert stale is not None and other is not None
    fresh = await pod.broker.update_details(_CUSTOMER, asked.request_id, {"seen": True}, by=_ALICE)
    notice = StoredNotice(request=replace(other, request_id=uuid7()), deliveries=())
    with pytest.raises(StaleRequestError):
        await pod.store.replace(stale, expected=stale.version, notice=notice)
    assert await _rows(world.pool) == 2 and fresh.version > stale.version
