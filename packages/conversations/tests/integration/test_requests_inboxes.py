"""
integration: an inbox several agents work, the same on both stores.

each case runs on the in-memory store and on the collection store over a real database: each message is taken by one
agent; a conversation stays with the agent that took it while that one works the inbox; what an agent that left, or is
gone, had not read goes back, and what a slow one has does not; a read and an answer name the hand-over they are for.
what becomes of a question
short of its answer is told to whoever asked, which wakes them or not. two pods share one inbox over one database. v007 is run over rows written before it, and each of its indexes is the
one its read uses.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid7

import asyncpg
import pytest

from threetears.conversations.requests import (
    Address,
    Answerer,
    CollectionRequestStore,
    ConversationRequestsCollection,
    Delivery,
    DeliverySender,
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
    StreamChannel,
    TakenBack,
    delivery_body,
    register_requests,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections import CallerTransaction, init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.captured import CapturedL3
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.testing.plans import explain_statement, plan_uses_index
from threetears.nats import set_default_namespace

from .conftest import AsyncpgStore
from .inbox_rules import StaticInboxes, inbox
from .static_resolver import StaticAddressResolver

pytestmark = pytest.mark.integration

_CUSTOMER = uuid7()
_ASKER, _ANN, _BOB = (Address.agent(uuid7()) for _ in range(3))
_REVIEWS, _BUILDS = inbox("reviews"), inbox("builds")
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
        url, min_size=1, max_size=8, server_settings={"search_path": f'"{schema}",public'}, init=init_connection
    )
    assert made is not None
    try:
        yield made
    finally:
        await made.close()


def _collection_store(
    pool: Any, registry: CollectionRegistry | None = None, nats: Any = None
) -> CollectionRequestStore:
    if registry is None:
        registry = CollectionRegistry()
        registry.configure(l3_pool=SqlL3Backend(pool))
    config = DefaultCoreConfig()
    return CollectionRequestStore(
        requests=ConversationRequestsCollection(registry, config, pool, nats_client=nats),
        answers=RequestAnswersCollection(registry, config, pool, nats_client=nats),
        deliveries=RequestDeliveriesCollection(registry, config, pool, nats_client=nats),
    )


@pytest.fixture(params=["memory", "collection"])
def store(request: pytest.FixtureRequest, pool: Any) -> RequestStore:
    """each tier in turn."""
    return MemoryRequestStore() if request.param == "memory" else _collection_store(pool)


class _Workers(StaticAddressResolver):
    """expands an inbox's news address to an agent for each of its workers, as an app sending to all of them does."""

    async def expand(self, customer_id: UUID, address: Address) -> tuple[Address, ...]:
        return (_ANN, _BOB) if address == _REVIEWS else await super().expand(customer_id, address)


class _Abort(Exception):
    """raised in a caller's transaction to roll it back."""


class _World:
    """a broker on one store whose app has inboxes, and the short ways a test speaks to it."""

    def __init__(self, store: RequestStore, *, to_all: bool = False, **kwargs: Any) -> None:
        self.store = store
        self.clock = _Clock()
        self.rules = StaticInboxes({_REVIEWS: [_ANN, _BOB], _BUILDS: [_ANN]})
        self.broker = RequestBroker(
            store=store,
            resolver=_Workers() if to_all else StaticAddressResolver(),
            verifier=SessionVerifier(),
            clock=self.clock,
            inboxes=self.rules,
            **kwargs,
        )

    async def say(
        self,
        conversation: UUID | None = None,
        *,
        to: Sequence[Address] = (_REVIEWS,),
        asker: Address = _ASKER,
        kind: RequestKind = RequestKind.MESSAGE,
        asker_inbox: Address | None = None,
        needs: int = 1,
        to_each: bool = False,
        wakes: bool | None = None,
    ) -> UUID:
        request = await self.broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=kind,
                asker=asker,
                to=to,
                text="hello",
                conversation_id=conversation,
                asker_inbox=asker_inbox,
                to_each=to_each,
                wakes=wakes,
                policy="any" if needs == 1 else "n_of",
                policy_args={} if needs == 1 else {"n": needs},
            )
        )
        return request.request_id

    async def waiting(self, agent: Address, of: Address = _REVIEWS) -> list[UUID]:
        return [row.request_id async for _, row in self.broker.ready_from(_CUSTOMER, of, agent)]

    async def take(self, request_id: UUID, agent: Address | None, of: Address = _REVIEWS) -> Delivery | None:
        return await self.broker.claim_delivery(
            _CUSTOMER, request_id, of, worker="pod-a", confirm_within=_WITHIN, taken_by=agent
        )

    async def confirm(self, request_id: UUID, agent: Address, handover: int) -> Delivery | None:
        return await self.broker.confirm_delivery(
            _CUSTOMER, request_id, _REVIEWS, handover=handover, channel="stream", by=agent
        )

    async def read(self, request_id: UUID, agent: Address, handover: int | None) -> Delivery | None:
        return await self.broker.mark_read(_CUSTOMER, request_id, _REVIEWS, by=agent, handover=handover)

    async def have(self, request_id: UUID, agent: Address) -> Delivery:
        """take a message and say it arrived."""
        claimed = await self.take(request_id, agent)
        assert claimed is not None
        sent = await self.confirm(request_id, agent, claimed.handover)
        assert sent is not None and sent.status is DeliveryStatus.SENT
        return sent

    async def answer(
        self, request_id: UUID, agent: Address, handover: int | None, *, within: CallerTransaction | None = None
    ) -> Any:
        who = Answerer(address=agent, proved_by="session")
        return await self.broker.answer(_CUSTOMER, request_id, who, text="done", handover=handover, within=within)

    async def row(self, request_id: UUID) -> Delivery:
        (row,) = await self.store.deliveries(_CUSTOMER, request_id)
        return row


async def test_one_agent_takes_it_and_says_so_by_name(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7())
    assert await world.waiting(_ANN) == await world.waiting(_BOB) == [request_id]
    assert await world.take(request_id, None) is None  # an inbox's message is for an agent, never for nobody
    assert await world.take(request_id, _ASKER) is None  # nor for one that does not work it
    both = await asyncio.gather(world.take(request_id, _ANN), world.take(request_id, _BOB))
    (taken,) = [row for row in both if row is not None]
    winner = taken.taken_by
    assert winner in (_ANN, _BOB) and taken.recipient == _REVIEWS and taken.read_in == _CUSTOMER
    loser = _BOB if winner == _ANN else _ANN
    assert await world.waiting(loser) == []
    assert await world.confirm(request_id, loser, taken.handover) is None
    assert await world.broker.confirm_delivery(_CUSTOMER, request_id, _REVIEWS, handover=1, channel="stream") is None
    assert await world.confirm(request_id, winner, taken.handover) is not None
    assert await world.row(request_id) == await world.confirm(request_id, winner, taken.handover)


async def test_a_conversation_stays_with_the_agent_that_took_it(store: RequestStore) -> None:
    world = _World(store)
    talk = uuid7()
    first = await world.say(talk)
    sent = await world.have(first, _ANN)
    await world.read(first, _ANN, sent.handover)
    second, other = await world.say(talk), await world.say(uuid7())
    assert await world.waiting(_BOB) == [other]
    assert await world.waiting(_ANN) == [second, other]
    world.rules.gone = frozenset({_ANN})
    assert await world.waiting(_BOB) == [second, other] and await world.waiting(_ANN) == []
    world.rules.gone = frozenset()
    world.rules.workers[_REVIEWS] = frozenset({_BOB})
    assert await world.waiting(_BOB) == [second, other]
    await world.have(second, _BOB)
    world.rules.workers[_REVIEWS] = frozenset({_ANN, _BOB})
    third = await world.say(talk)
    assert third not in await world.waiting(_ANN)  # it is with the agent that has it now
    assert third in await world.waiting(_BOB)


async def test_what_others_keep_does_not_hide_what_is_free(store: RequestStore) -> None:
    """more conversations kept by another agent than are read at first, then one that is free."""
    world = _World(store)
    talks = [uuid7() for _ in range(25)]
    for talk in talks:
        request_id = await world.say(talk)
        await world.read(request_id, _ANN, (await world.have(request_id, _ANN)).handover)
    for talk in talks:
        await world.say(talk)
    free = await world.say(uuid7())
    assert await world.waiting(_BOB) == [free]


async def test_a_slow_agent_keeps_what_it_has(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7())
    await world.have(request_id, _ANN)
    world.clock.now += timedelta(days=3)
    assert [row.request_id for row in await world.broker.give_back(_CUSTOMER, _REVIEWS)] == [request_id]
    assert (await world.row(request_id)).status is DeliveryStatus.SENT and await world.waiting(_BOB) == []


@pytest.mark.parametrize("how", ["left", "gone", "its owner left"])
async def test_what_an_agent_had_not_read_goes_back_in_order(store: RequestStore, how: str) -> None:
    world = _World(store)
    talk = uuid7()
    read = await world.say(talk)
    await world.read(read, _ANN, (await world.have(read, _ANN)).handover)
    first = await world.say(talk)
    had = await world.have(first, _ANN)
    second = await world.say(talk)
    unconfirmed = await world.take(second, _ANN)
    assert unconfirmed is not None
    if how == "left":
        world.rules.workers[_REVIEWS] = frozenset({_BOB})
    elif how == "gone":
        world.rules.gone = frozenset({_ANN})
    else:
        world.rules.owner_refused = frozenset({_ANN})
    # before anyone gave it back, the agent already cannot finish it
    assert await world.read(first, _ANN, had.handover) is None
    assert await world.broker.give_back(_CUSTOMER, _REVIEWS) == []
    assert (await world.row(read)).status is DeliveryStatus.READ  # what it had read is done
    assert await world.waiting(_BOB) == [first]
    again = await world.have(first, _BOB)
    assert again.handover == had.handover + 1 and again.taken_by == _BOB
    assert await world.waiting(_BOB) == [second]
    world.rules.workers[_REVIEWS] = frozenset({_ANN, _BOB})
    world.rules.gone = world.rules.owner_refused = frozenset()
    for number in (had.handover, again.handover):
        assert await world.read(first, _ANN, number) is None
        assert await world.confirm(first, _ANN, number) is None
    assert await world.read(first, _BOB, None) is None  # read by its number, or not at all
    assert await world.read(first, _BOB, had.handover) is None
    assert (await world.read(first, _BOB, again.handover)) is not None


async def test_a_claim_nobody_confirmed_may_go_to_another(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7())
    lost = await world.take(request_id, _ANN)
    assert lost is not None
    assert await world.waiting(_BOB) == []
    world.clock.now += _WITHIN + timedelta(seconds=1)
    assert await world.broker.give_back(_CUSTOMER, _REVIEWS) == []  # not counted as something she has
    assert await world.waiting(_BOB) == [request_id]
    again = await world.take(request_id, _BOB)
    assert again is not None and (again.taken_by, again.handover) == (_BOB, lost.handover + 1)


async def test_one_handed_to_its_agent_again_keeps_its_number(store: RequestStore) -> None:
    """its confirmation was lost: the agent has the message, drops the repeat, and can still read it."""
    world = _World(store)
    request_id = await world.say(uuid7())
    had = await world.take(request_id, _ANN)
    world.clock.now += _WITHIN + timedelta(seconds=1)
    again = await world.take(request_id, _ANN)
    assert had is not None and again is not None and again.handover == had.handover
    assert await world.confirm(request_id, _ANN, had.handover) is not None
    assert await world.read(request_id, _ANN, had.handover) is not None


async def test_grants_that_cannot_be_read_take_nothing_away(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7())
    sent = await world.have(request_id, _ANN)
    world.rules.broken = True
    with pytest.raises(ConnectionError):
        await world.broker.give_back(_CUSTOMER, _REVIEWS)
    assert await world.row(request_id) == sent


async def test_an_answer_names_its_hand_over_and_ends_the_reading(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)

    async def refused(agent: Address, handover: int | None) -> str:
        with pytest.raises(RequestRefused) as caught:
            await world.answer(request_id, agent, handover)
        return caught.value.code

    assert await refused(_ANN, None) == "not_an_addressee"  # working the inbox is not having the question
    sent = await world.have(request_id, _ANN)
    assert await refused(_ANN, None) == "handover_needed"
    assert await refused(_ANN, sent.handover + 1) == "old_handover"
    assert await refused(_BOB, None) == "not_an_addressee"
    assert await refused(_BOB, sent.handover) == "old_handover"
    world.rules.owner_refused = frozenset({_ANN})
    assert await refused(_ANN, sent.handover) == "not_an_addressee"
    world.rules.owner_refused = frozenset()
    assert await world.store.answers(_CUSTOMER, request_id) == []
    done = await world.answer(request_id, _ANN, sent.handover)
    assert done.settled and done.answer.fills == _REVIEWS and done.answer.answerer == _ANN
    assert (await world.row(request_id)).status is DeliveryStatus.READ
    changed = await world.broker.revise(
        _CUSTOMER,
        request_id,
        Answerer(address=_ANN, proved_by="session"),
        text="no, this",
        handover=sent.handover,
    )
    assert changed.settled and changed.answer is not None and changed.answer.text == "no, this"


@pytest.mark.parametrize("call", ["reopen", "revise"])
async def test_only_the_agent_that_has_it_clears_an_answer(store: RequestStore, call: str) -> None:
    """refused, whoever asks and whatever it names: the question stays settled, with its outcome and revision."""
    world = _World(store)
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    old = await world.have(request_id, _BOB)
    world.rules.gone = frozenset({_BOB})
    assert await world.broker.give_back(_CUSTOMER, _REVIEWS) == []
    sent = await world.have(request_id, _ANN)
    world.rules.gone = frozenset()
    assert (await world.answer(request_id, _ANN, sent.handover)).settled
    settled = await store.get(_CUSTOMER, request_id)
    assert settled is not None and settled.status is RequestStatus.ANSWERED and settled.revision == 0

    async def clear(agent: Address, handover: int | None) -> Any:
        named = {} if handover is None else {"handover": handover}
        words = {"text": "no, this"} if call == "revise" else {}
        who = Answerer(address=agent, proved_by="session")
        return await getattr(world.broker, call)(_CUSTOMER, request_id, who, **words, **named)

    for agent, handover, code in (
        (_BOB, None, "not_an_addressee"),  # works the inbox, and has not the question
        (_ANN, None, "handover_needed"),
        (_ANN, old.handover, "old_handover"),
        (_BOB, old.handover, "old_handover"),
        (_BOB, sent.handover, "old_handover"),
    ):
        with pytest.raises(RequestRefused) as caught:
            await clear(agent, handover)
        assert caught.value.code == code
        assert await store.get(_CUSTOMER, request_id) == settled
    done = await clear(_ANN, sent.handover)
    assert done.request.revision == 1 and done.settled is (call == "revise")


async def test_only_the_agent_that_has_it_closes_it(store: RequestStore) -> None:
    """working the inbox is not enough to end another agent's question; its asker still may, and a person working it."""
    world = _World(store)
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)

    async def close(who: Address, handover: int | None = None) -> Any:
        proof = Answerer(address=who, proved_by="session")
        return await world.broker.close(_CUSTOMER, request_id, proof, note="done", handover=handover)

    async def refused(who: Address, handover: int | None = None) -> str:
        with pytest.raises(RequestRefused) as caught:
            await close(who, handover)
        return caught.value.code

    assert await refused(_ANN) == "not_a_party"
    sent = await world.have(request_id, _ANN)
    assert await refused(_BOB) == "not_a_party"
    assert await refused(_BOB, sent.handover) == "old_handover"
    assert await refused(_ANN) == "handover_needed"
    world.rules.owner_refused = frozenset({_ANN})
    assert await refused(_ANN, sent.handover) == "not_a_party"
    world.rules.owner_refused = frozenset()
    assert (await close(_ANN, sent.handover)).closed_by == _ANN
    assert (await close(_ASKER)).closed_by == _ASKER
    person = Address.user(uuid7())
    assert await refused(person) == "not_a_party"
    people = StaticAddressResolver(rights={_REVIEWS.value: [person]})
    world.broker = RequestBroker(
        store=store, resolver=people, verifier=SessionVerifier(), clock=world.clock, inboxes=world.rules
    )
    assert (await close(person)).closed_by == person


class _Heard:
    """keeps what the broker audits and announces."""

    def __init__(self) -> None:
        self.events: list[Any] = []
        self.announced: list[Any] = []

    async def emit(self, event: Any) -> None:
        self.events.append(event)

    async def on_event(self, event: Any) -> None:
        self.announced.append(event)


async def test_a_message_whose_sender_may_send_no_more_fails_and_they_are_told(store: RequestStore) -> None:
    """asked as it is handed over; the answer to what the sender was asked itself is delivered all the same."""
    heard = _Heard()
    world = _World(store, stores_notices_for=lambda asker: asker.is_agent, audit=heard, listeners=[heard])
    stream = StreamChannel()
    sender = DeliverySender(broker=world.broker, store=store, routes={"agent": stream}, worker="pod-a")
    talk = uuid7()
    lost = await world.say(talk, kind=RequestKind.QUESTION)
    behind = await world.say(talk, asker=Address.agent(uuid7()))
    world.rules.shut_out = frozenset({_ASKER})
    reading = stream.follow(_ANN, look=partial(sender.sweep, recipient=_ANN), confirms=True, customer_id=_CUSTOMER)
    async with asyncio.timeout(5):
        got = await anext(reading)
    assert got is not None and got["request_id"] == str(behind)  # what waited behind it moves on
    row = await world.row(lost)
    assert row.status is DeliveryStatus.FAILED and "no longer send" in (row.failure or "")
    ((notice, told),) = await world.broker.ready(_ASKER)
    body = delivery_body(notice, told)
    assert (body["type"], body["event"], body["request_id"]) == ("notice", "failed", str(lost))
    assert body["failure"] == row.failure
    question = await store.get(_CUSTOMER, lost)
    assert question is not None and question.status is RequestStatus.PENDING
    assert [event.kind for event in heard.announced if event.request.request_id == lost] == ["recorded", "failed"]
    of_it = [event for event in heard.events if event.correlation_id == lost]
    assert [event.event_type.rpartition(".")[2] for event in of_it] == ["created", "taken", "failed"]
    assert of_it[1].details["decided_by"] == str(_ANN) and of_it[1].details["sent_to"] == [str(_REVIEWS)]
    assert "hello" not in json.dumps([event.details for event in heard.events])


async def test_what_an_inbox_is_told_of_its_question_is_never_asked_about(store: RequestStore) -> None:
    """an answer needs no right to send back: one that goes to the inbox asked from is handed over."""
    world = _World(store, stores_notices_for=lambda asker: asker.is_agent)
    asked = await world.say(uuid7(), asker=_ANN, asker_inbox=_REVIEWS, to=[_ASKER], kind=RequestKind.QUESTION)
    world.rules.workers[_REVIEWS] = frozenset({_BOB})
    world.rules.shut_out = frozenset({_ANN, _ASKER})
    await world.broker.answer(_CUSTOMER, asked, Answerer(address=_ASKER, proved_by="session"), text="yes")
    notice, row = [pair async for pair in world.broker.ready_from(_CUSTOMER, _REVIEWS, _BOB)][0]
    assert await world.broker.may_still_send(notice, row.recipient)


async def test_an_answer_settles_when_the_app_cannot_say_who_works_what(store: RequestStore) -> None:
    """its asker is told: not knowing whether it still works the inbox it asked from is not a no."""
    world = _World(store, stores_notices_for=lambda asker: asker.is_agent)
    asked = await world.say(uuid7(), asker=_ANN, asker_inbox=_REVIEWS, to=[_ASKER], kind=RequestKind.QUESTION)
    world.rules.broken = True
    done = await world.broker.answer(_CUSTOMER, asked, Answerer(address=_ASKER, proved_by="session"), text="yes")
    assert done.settled
    assert [row.recipient for _, row in await world.broker.ready(_ANN)] == [_ANN]


async def test_a_message_sent_to_each_goes_to_every_agent_but_its_sender(store: RequestStore) -> None:
    """one copy each, by the inbox's own rule: one agent's copy holds up no other's."""
    world = _World(store)
    request_id = await world.say(uuid7(), to_each=True, asker=_ANN, asker_inbox=_REVIEWS)
    assert [row.recipient for row in await store.deliveries(_CUSTOMER, request_id)] == [_BOB]
    ((request, row),) = await world.broker.ready(_BOB)
    assert delivery_body(request, row)["inbox"] == str(_REVIEWS)
    world.rules.workers[_REVIEWS] = frozenset({_ANN})
    with pytest.raises(RequestRefused) as caught:
        await world.say(uuid7(), to_each=True, asker=_ANN)
    assert caught.value.code == "no_recipients"


class _Chat:
    """a channel of the app's own."""

    name = "chat"

    async def send(self, request: Any, delivery: Delivery) -> bool:
        return True

    async def notify(self, notice: Any) -> bool:
        return True


async def test_what_waits_in_inboxes_never_starves_the_sweep(store: RequestStore) -> None:
    """more inbox messages wait than a sweep reads: what the app's own channel sends still goes."""
    world = _World(store)
    sender = DeliverySender(broker=world.broker, store=store, routes={"right": _Chat()}, worker="pod-a")
    waiting = [await world.say(uuid7(), to=[of]) for of in (_REVIEWS, _REVIEWS, _BUILDS, _BUILDS)]
    asked = await world.say(uuid7(), to=[Address.right("message.approve", "messages.reviews")])
    assert [row.request_id for row in await sender.sweep(limit=2)] == [asked]
    assert [(await world.row(each)).status for each in waiting] == [DeliveryStatus.PENDING] * 4


async def test_an_answer_may_come_before_the_confirmation(store: RequestStore) -> None:
    world = _World(store)
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    claimed = await world.take(request_id, _ANN)
    assert claimed is not None
    assert (await world.answer(request_id, _ANN, claimed.handover)).settled
    late = await world.confirm(request_id, _ANN, claimed.handover)
    assert late is not None and late.status is DeliveryStatus.READ


async def test_an_answer_given_as_its_message_goes_back_is_refused_whole(store: RequestStore) -> None:
    """the message is given to another between the check and the write: nothing of the old answer is kept."""
    world = _World(store)
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    sent = await world.have(request_id, _ANN)

    async def lose_it() -> None:
        world.rules.gone = frozenset({_ANN})
        await world.broker.give_back(_CUSTOMER, _REVIEWS)
        await world.have(request_id, _BOB)

    world.rules.meanwhile = lose_it
    with pytest.raises(RequestRefused) as caught:
        await world.answer(request_id, _ANN, sent.handover)
    assert caught.value.code == "old_handover"
    assert await world.store.answers(_CUSTOMER, request_id) == []
    request = await world.store.get(_CUSTOMER, request_id)
    assert request is not None and request.status is RequestStatus.PENDING
    assert (await world.row(request_id)).taken_by == _BOB


def _as_it_is_stored(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch, step: Callable[[], Awaitable[object]]
) -> None:
    """run ``step`` once, after the broker has judged an answer and before the store writes it."""
    add_answer, steps = store.add_answer, [step]

    async def late(*args: Any, **kwargs: Any) -> bool:
        if steps:
            await steps.pop()()
        return await add_answer(*args, **kwargs)

    monkeypatch.setattr(store, "add_answer", late)


async def _refused_as_it_goes_back(world: _World, monkeypatch: pytest.MonkeyPatch, pool: Any | None) -> None:
    """a question is given to another agent in the middle of the write: answer, notice and read are refused together.

    the answer joins a caller's transaction on ``pool``, or none when there is no pool.
    """
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    sent = await world.have(request_id, _ANN)

    async def lose_it() -> None:
        world.rules.gone = frozenset({_ANN})
        await world.broker.give_back(_CUSTOMER, _REVIEWS)
        await world.have(request_id, _BOB)

    _as_it_is_stored(world.store, monkeypatch, lose_it)
    with pytest.raises(RequestRefused) as caught:
        if pool is None:
            await world.answer(request_id, _ANN, sent.handover)
        else:
            async with pool.acquire() as conn, CallerTransaction(conn) as within:
                await world.answer(request_id, _ANN, sent.handover, within=within)
    assert caught.value.code == "old_handover"
    assert await world.store.answers(_CUSTOMER, request_id) == []
    told = await world.store.addressed_to(_CUSTOMER, _ASKER, list(RequestStatus))
    assert told == []  # and its asker is told nothing
    row = await world.row(request_id)
    assert (row.status, row.taken_by, row.handover) == (DeliveryStatus.SENT, _BOB, sent.handover + 1)


async def test_a_message_given_back_as_its_answer_is_stored_takes_no_answer(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _refused_as_it_goes_back(
        _World(store, stores_notices_for=lambda asker: asker.is_agent), monkeypatch, pool=None
    )


async def test_nor_as_it_is_stored_in_a_callers_transaction(pool: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(_collection_store(pool), stores_notices_for=lambda asker: asker.is_agent)
    await _refused_as_it_goes_back(world, monkeypatch, pool)


async def test_a_message_confirmed_as_its_answer_is_stored_is_answered(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the row changed, and the message is still the agent's: the answer is stored, and the message read."""
    world = _World(store)
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    taken = await world.take(request_id, _ANN)
    assert taken is not None

    async def confirm() -> None:
        assert await world.confirm(request_id, _ANN, taken.handover) is not None

    _as_it_is_stored(store, monkeypatch, confirm)
    assert (await world.answer(request_id, _ANN, taken.handover)).settled
    row = await world.row(request_id)
    assert (row.status, row.taken_by, row.handover) == (DeliveryStatus.READ, _ANN, taken.handover)


async def test_an_answer_its_caller_rolls_back_leaves_the_message_unread(pool: Any) -> None:
    """the agent still has the question, and it goes back to the inbox when the agent goes."""
    world = _World(_collection_store(pool))
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    sent = await world.have(request_id, _ANN)
    with pytest.raises(_Abort):
        async with pool.acquire() as conn, CallerTransaction(conn) as within:
            assert (await world.answer(request_id, _ANN, sent.handover, within=within)).settled
            raise _Abort
    assert await world.row(request_id) == sent
    assert await world.store.answers(_CUSTOMER, request_id) == []
    world.rules.gone = frozenset({_ANN})
    assert await world.broker.give_back(_CUSTOMER, _REVIEWS) == []
    assert await world.waiting(_BOB) == [request_id]
    again = await world.have(request_id, _BOB)
    async with pool.acquire() as conn, CallerTransaction(conn) as within:
        await world.answer(request_id, _BOB, again.handover, within=within)
    assert (await world.row(request_id)).status is DeliveryStatus.READ


async def test_a_second_answer_leaves_the_message_as_it_was(store: RequestStore) -> None:
    """asked by name and through the inbox: having answered by name, its answer to the inbox's copy is refused whole."""
    world = _World(store)
    request_id = await world.say(uuid7(), to=(_ANN, _REVIEWS), kind=RequestKind.QUESTION, needs=2)
    assert not (await world.answer(request_id, _ANN, None)).settled
    sent = await world.have(request_id, _ANN)
    with pytest.raises(RequestRefused) as caught:
        await world.answer(request_id, _ANN, sent.handover)
    assert caught.value.code == "already_answered"
    assert sent in await store.deliveries(_CUSTOMER, request_id)
    world.rules.gone = frozenset({_ANN})
    assert await world.broker.give_back(_CUSTOMER, _REVIEWS) == []
    assert await world.waiting(_BOB) == [request_id]


async def test_an_agent_is_never_given_what_it_sent(store: RequestStore) -> None:
    world = _World(store)
    talk = uuid7()
    first = await world.say(talk)
    await world.read(first, _ANN, (await world.have(first, _ANN)).handover)
    mine = await world.say(talk, asker=_ANN)
    assert await world.waiting(_ANN) == []
    assert await world.waiting(_BOB) == [mine]  # and the conversation she had does not keep it from him


async def test_a_copy_for_each_worker_goes_only_while_it_works_the_inbox(store: RequestStore) -> None:
    """news for all of them: each has a copy of its own, and is asked about as it is handed over and answered."""
    world = _World(store, to_all=True)
    stream = StreamChannel()
    sender = DeliverySender(broker=world.broker, store=store, routes={"agent": stream}, worker="pod-a")
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    world.rules.workers[_REVIEWS] = frozenset({_BOB})
    got: dict[Address, dict[str, Any] | None] = {}
    for agent in (_ANN, _BOB):
        look = partial(sender.sweep, recipient=agent)
        reading = stream.follow(agent, look=look, confirms=True, customer_id=_CUSTOMER)
        try:
            async with asyncio.timeout(1):
                got[agent] = await anext(reading)
        except TimeoutError:
            got[agent] = None
    told = got[_BOB]
    assert got[_ANN] is None and told is not None
    assert (told["to"], told["inbox"]) == (str(_BOB), str(_REVIEWS))
    rows = {row.recipient: row for row in await store.deliveries(_CUSTOMER, request_id)}
    assert rows[_ANN].status is DeliveryStatus.FAILED and "no longer works" in (rows[_ANN].failure or "")
    with pytest.raises(RequestRefused) as caught:
        await world.answer(request_id, _ANN, None)
    assert caught.value.code == "not_an_addressee"
    assert (await world.answer(request_id, _BOB, None)).settled


async def test_a_row_is_read_in_its_recipients_tenant(store: RequestStore) -> None:
    """the two are one tenant today; a row that says otherwise is the recipient's to read, not the request's."""
    world = _World(store)
    theirs = uuid7()
    request = await world.broker.get(_CUSTOMER, await world.say(uuid7()))
    assert request is not None
    other = replace(request, request_id=uuid7())
    row = replace(await world.row(request.request_id), request_id=other.request_id, recipient_customer_id=theirs)
    await store.insert(other, [row])
    now = world.clock()
    for customer_id, expected in ((_CUSTOMER, request.request_id), (theirs, other.request_id)):
        ready = await store.ready_deliveries(_REVIEWS, now=now, limit=10, customer_id=customer_id)
        assert [found.request_id for found in ready] == [expected]
    (row,) = await store.deliveries(_CUSTOMER, other.request_id)
    await store.replace_delivery(
        replace(row, status=DeliveryStatus.SENT, taken_by=_ANN, date_sent=now), expected=row.version
    )
    assert row.conversation_id is not None
    talks = {row.conversation_id}
    assert await store.takers(theirs, _REVIEWS, talks) == {row.conversation_id: _ANN}
    assert await store.takers(_CUSTOMER, _REVIEWS, talks) == {}
    assert [found.request_id for found in await store.taken_deliveries(theirs, _REVIEWS)] == [other.request_id]
    assert await store.taken_deliveries(_CUSTOMER, _REVIEWS) == []


async def test_the_inbox_it_was_asked_from_is_kept_and_told(store: RequestStore) -> None:
    world = _World(store, stores_notices_for=lambda asker: asker.is_agent)
    for wrong in (_BUILDS, Address.agent(uuid7())):
        with pytest.raises(RequestRefused) as caught:
            await world.say(uuid7(), asker=_BOB, asker_inbox=wrong, to=[_ASKER])
        assert caught.value.code == "not_your_inbox"
    answerer = Answerer(address=_ASKER, proved_by="session")
    told: list[Address] = []
    for still in (True, False):
        asked = await world.say(uuid7(), asker=_ANN, asker_inbox=_BUILDS, to=[_ASKER], kind=RequestKind.QUESTION)
        request = await store.get(_CUSTOMER, asked)
        assert request is not None and (request.asker, request.asker_inbox) == (_ANN, _BUILDS)
        (row,) = await store.deliveries(_CUSTOMER, asked)
        assert delivery_body(request, row)["from_inbox"] == str(_BUILDS)
        if not still:
            world.rules.workers[_BUILDS] = frozenset({_BOB})
        await world.broker.answer(_CUSTOMER, asked, answerer, text="yes")
        for recipient in (_ANN, _BUILDS):
            # one of a conversation at a time: each is done with before the next is asked for
            while ready := await store.ready_deliveries(recipient, now=world.clock(), limit=10):
                told.append(ready[0].recipient)
                done = replace(ready[0], status=DeliveryStatus.FAILED)
                await store.replace_delivery(done, expected=ready[0].version)
    # answered and settled, each time: the agent that asked, then the inbox once it works it no more
    assert Counter(told) == {_ANN: 2, _BUILDS: 2}


async def test_unread_is_its_own_and_what_it_took(store: RequestStore) -> None:
    world = _World(store)
    taken, others = await world.say(uuid7()), await world.say(uuid7())
    await world.have(taken, _ANN)
    await world.have(others, _BOB)
    assert [row.request_id for _, row in await world.broker.unread(_CUSTOMER, _ANN)] == [taken]


class _Reader:
    """an agent's confirming stream on one pod: it takes, confirms and reads, or only takes."""

    def __init__(self, pod: _Pod, agent: Address, *, reads: bool = True) -> None:
        self.got: list[dict[str, Any]] = []
        self._pod, self._agent, self._reads = pod, agent, reads
        self._task = asyncio.create_task(self._follow())

    async def _follow(self) -> None:
        pod, agent = self._pod, self._agent
        look = lambda: pod.sender.sweep(recipient=agent)  # noqa: E731
        async for body in pod.stream.follow(agent, look=look, confirms=True, customer_id=_CUSTOMER):
            if body is None:
                continue
            self.got.append(body)
            request_id, to, number = UUID(body["delivery_id"]), Address.parse(body["to"]), body["handover"]
            by = None if to == agent else agent
            assert await pod.broker.confirm_delivery(
                _CUSTOMER, request_id, to, handover=number, channel="stream", by=by
            )
            if self._reads:
                assert await pod.broker.mark_read(_CUSTOMER, request_id, to, by=by, handover=number)
            pod.stream.wake(agent)

    def still_following(self) -> None:
        """fail with what ended the stream, if anything did."""
        if self._task.done():
            self._task.result()
            raise AssertionError("the stream ended")

    async def until(self, count: int, *, within: float = 10) -> list[str]:
        async with asyncio.timeout(within):
            while len(self.got) < count:
                self.still_following()
                await asyncio.sleep(0.01)
        return [body["request_id"] for body in self.got]

    async def leave(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


class _Pod:
    """a pod: a broker, a sender and a stream on one store."""

    def __init__(
        self,
        store: RequestStore,
        rules: StaticInboxes,
        name: str = "pod-a",
        *,
        broker: RequestBroker | None = None,
        **sending: Any,
    ) -> None:
        self.store = store
        self.broker = broker or RequestBroker(
            store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier(), inboxes=rules
        )
        self.stream = StreamChannel(heartbeat=600, look_every=0.2)
        self.sender = DeliverySender(
            broker=self.broker, store=store, routes={"agent": self.stream}, worker=name, **sending
        )
        self.broker.add_listener(self.sender)

    async def say(
        self, to: Address, conversation: UUID | None = None, *, kind: RequestKind = RequestKind.MESSAGE
    ) -> str:
        new = NewRequest(
            customer_id=_CUSTOMER,
            kind=kind,
            asker=_ASKER,
            to=[to],
            text="hello",
            conversation_id=conversation,
        )
        return str((await self.broker.record(new)).request_id)


async def test_a_stream_follows_the_inboxes_its_agent_works_as_they_change(store: RequestStore) -> None:
    rules = StaticInboxes({_REVIEWS: [], _BUILDS: [_ANN]})
    pod = _Pod(store, rules)
    ann = _Reader(pod, _ANN)
    early = await pod.say(_REVIEWS)
    build, own = await pod.say(_BUILDS), await pod.say(_ANN)
    assert set(await ann.until(2)) == {build, own}
    rules.workers[_REVIEWS] = frozenset({_ANN})
    assert (await ann.until(3))[-1] == early  # no reconnecting
    rules.workers[_BUILDS] = frozenset()
    late = await pod.say(_BUILDS)
    await asyncio.sleep(0.6)
    assert late not in await ann.until(3)
    await ann.leave()


async def test_an_agent_with_one_unread_is_given_no_more_and_the_free_one_is(store: RequestStore) -> None:
    rules = StaticInboxes({_REVIEWS: [_ANN, _BOB]})
    pod = _Pod(store, rules)
    busy = _Reader(pod, _ANN, reads=False)
    first = await pod.say(_REVIEWS, uuid7(), kind=RequestKind.QUESTION)
    assert await busy.until(1) == [first]
    rest = [await pod.say(_REVIEWS, uuid7(), kind=RequestKind.QUESTION) for _ in range(3)]
    await asyncio.sleep(0.6)
    assert await busy.until(1) == [first]
    free = _Reader(pod, _BOB)
    assert await free.until(3) == rest
    rules.gone = frozenset({_ANN})
    assert (await free.until(4))[-1] == first
    await busy.leave()
    await free.leave()


async def test_an_unread_message_never_holds_back_a_question(store: RequestStore) -> None:
    """questions and plain messages are counted apart; a question's own conversation still goes in order."""
    pod = _Pod(store, StaticInboxes({_REVIEWS: [_ANN]}), inbox_unread_messages=2)
    told = [await pod.say(_REVIEWS, uuid7()) for _ in range(3)]
    ann = _Reader(pod, _ANN, reads=False)
    assert await ann.until(2) == told[:2]  # never read, as an idle agent is not woken by them
    asked = await pod.say(_REVIEWS, uuid7(), kind=RequestKind.QUESTION)
    assert await ann.until(3) == [*told[:2], asked]
    talk = uuid7()
    before = await pod.say(_REVIEWS, talk)
    after = await pod.say(_REVIEWS, talk, kind=RequestKind.QUESTION)
    await asyncio.sleep(0.6)
    assert len(ann.got) == 3  # one question unread, and two messages
    read = ann.got[2]
    assert await pod.broker.mark_read(_CUSTOMER, UUID(asked), _REVIEWS, by=_ANN, handover=read["handover"])
    assert await ann.until(5) == [*told[:2], asked, before, after]  # the third message waits still
    await ann.leave()


async def test_a_row_that_does_not_say_is_taken_to_need_an_answer(store: RequestStore) -> None:
    """a row written before ``needs_answer`` was: it is found with the questions, and so is what follows it."""
    world = _World(store)
    talk = uuid7()
    request = await world.broker.get(_CUSTOMER, await world.say(talk))
    assert request is not None
    old = replace(request, request_id=uuid7(), conversation_id=uuid7())
    row = replace(
        await world.row(request.request_id),
        request_id=old.request_id,
        conversation_id=old.conversation_id,
        needs_answer=None,
    )
    await store.insert(old, [row])
    alone = await world.say()
    for asking, expected in ((True, [old.request_id]), (False, [request.request_id, alone]), (None, None)):
        found = await store.ready_deliveries(
            _REVIEWS, now=world.clock(), limit=10, customer_id=_CUSTOMER, asking=asking
        )
        assert {one.request_id for one in found} == set(expected or [old.request_id, request.request_id, alone])
    asked = await world.say(talk, kind=RequestKind.QUESTION)
    now = world.clock()
    lane = await store.ready_deliveries(_REVIEWS, now=now, limit=10, customer_id=_CUSTOMER, asking=True)
    assert {one.request_id for one in lane} == {request.request_id, old.request_id} and asked not in lane
    lane = await store.ready_deliveries(_REVIEWS, now=now, limit=10, customer_id=_CUSTOMER, asking=False)
    assert [one.request_id for one in lane] == [alone]


async def test_an_inboxs_message_goes_to_one_of_an_agents_streams(store: RequestStore) -> None:
    pod = _Pod(store, StaticInboxes({_REVIEWS: [_ANN]}))
    here, there = (pod.stream.follow(_ANN, confirms=True, customer_id=_CUSTOMER) for _ in range(2))
    waiting = [asyncio.ensure_future(anext(each)) for each in (here, there)]
    await asyncio.sleep(0.05)
    await pod.say(_REVIEWS)
    assert len(await pod.sender.sweep(recipient=_ANN)) == 1
    done, left = await asyncio.wait(waiting, timeout=0.3)
    assert len(done) == 1 and len(left) == 1
    for each in left:
        each.cancel()


async def test_two_pods_give_each_message_to_one_agent_once(pool: Any) -> None:
    """a thousand messages in fifty conversations, and two agents on two pods taking them as fast as they can."""
    set_default_namespace("reqinboxes")
    bus = FakeNatsClient()
    rules = StaticInboxes({_REVIEWS: [_ANN, _BOB]})
    pods: list[_Pod] = []
    for name in ("pod-a", "pod-b"):
        registry = CollectionRegistry()
        registry.configure(l3_pool=SqlL3Backend(pool), l2_client=bus, kv_key_scope=name)
        pod = _Pod(_collection_store(pool, registry, bus), rules, name, inbox_unread=10, inbox_unread_messages=10)
        await registry.start_invalidation_listener(bus)
        pod.sender.follow_rows(registry)
        pods.append(pod)
    talks = [uuid7() for _ in range(50)]
    sent: dict[str, UUID] = {}
    order: list[str] = []

    async def record(talk: UUID) -> None:
        for _ in range(20):
            request_id = await pods[len(order) % 2].say(_REVIEWS, talk)
            sent[request_id] = talk
            order.append(request_id)

    readers = [_Reader(pods[0], _ANN), _Reader(pods[1], _BOB)]
    for at in range(0, len(talks), 5):
        await asyncio.gather(*(record(talk) for talk in talks[at : at + 5]))
    async with asyncio.timeout(240):
        while sum(len(reader.got) for reader in readers) < 1000:
            for reader in readers:
                reader.still_following()
            await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)
    got = [[body["request_id"] for body in reader.got] for reader in readers]
    assert Counter(got[0] + got[1]) == Counter(order) and len(order) == 1000
    assert all(got), [len(each) for each in got]
    ann, bob = ({sent[request_id] for request_id in each} for each in got)
    assert not ann & bob  # a conversation stayed with the agent that took it
    for each in got:
        for talk in talks:
            mine = [request_id for request_id in each if sent[request_id] == talk]
            assert mine == [request_id for request_id in order if sent[request_id] == talk][: len(mine)]
    rows = await pool.fetch("SELECT status, handover, count(*) AS n FROM conversation_request_deliveries GROUP BY 1, 2")
    assert [(row["status"], row["handover"], row["n"]) for row in rows] == [("read", 1, 1000)]
    for reader in readers:
        await reader.leave()


async def test_v007_leaves_every_row_as_it_was_and_reruns_as_a_no_op(pg_schema: tuple[str, str]) -> None:
    """a row written before v007, or by a pod still running the code before it, was taken by nobody and is its
    request's tenant's to read."""
    url, schema = pg_schema
    conn = await asyncpg.connect(url)
    now, request_id = datetime.now(UTC), uuid7()
    try:
        await conn.execute(f'SET search_path TO "{schema}", public')
        versions = register_requests(MigrationRunner()).versions
        data = AsyncpgStore(conn)
        for version in range(1, 7):
            await versions[version](data)  # type: ignore[arg-type]
        await conn.execute(
            "INSERT INTO conversation_request_deliveries (customer_id, request_id, recipient, status,"
            " date_created, date_updated) VALUES ($1, $2, $3, 'pending', $4, $4)",
            _CUSTOMER,
            request_id,
            str(_ANN),
            now,
        )
        for _ in range(2):
            await versions[7](data)  # type: ignore[arg-type]
            (row,) = await conn.fetch("SELECT * FROM conversation_request_deliveries")
            assert (row["taken_by"], row["recipient_customer_id"], row["date_updated"]) == (None, None, now)
            assert row["needs_answer"] is None
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(
        url, min_size=1, max_size=2, server_settings={"search_path": f'"{schema}",public'}, init=init_connection
    )
    assert pool is not None
    try:
        store = _collection_store(pool)
        for customer_id, expected in ((_CUSTOMER, [request_id]), (uuid7(), [])):
            rows = await store.ready_deliveries(_ANN, now=now, limit=10, customer_id=customer_id)
            assert [row.request_id for row in rows] == expected
    finally:
        await pool.close()


async def _seed(pool: Any) -> list[UUID]:
    """an inbox's history: thousands read, a few not, in many conversations. answers the conversations."""
    now = datetime.now(UTC)
    talks = [uuid7() for _ in range(300)]
    await pool.executemany(
        "INSERT INTO conversation_request_deliveries (customer_id, request_id, recipient, status, taken_by,"
        " conversation_id, date_sent, date_created, date_updated) VALUES ($1, $2, $3, $4, $5, $6, $7, $7, $7)",
        [
            (
                _CUSTOMER,
                uuid7(),
                str(_REVIEWS),
                "sent" if n % 1000 == 0 else "read",
                str(_ANN if n < 5700 else _BOB),
                talks[n % 300],
                now + timedelta(seconds=n),
            )
            for n in range(6000)
        ],
    )
    await pool.execute("ANALYZE conversation_request_deliveries")
    return talks


async def _plan_of_the_one_read(pool: Any, captured: CapturedL3) -> Any:
    ((query, args),) = captured.asked
    async with pool.acquire() as conn:
        return await explain_statement(conn, query, *args)


async def test_idx_conv_request_deliveries_taken(pool: Any) -> None:
    """Flips if ``CollectionRequestStore.taken_deliveries`` stops reading idx_conv_request_deliveries_taken: of an
    inbox's thousands, what its agents have not read is a few index entries."""
    await _seed(pool)
    captured = CapturedL3(real=pool)
    assert len(await _collection_store(captured).taken_deliveries(_CUSTOMER, _REVIEWS)) == 6
    plan = await _plan_of_the_one_read(pool, captured)
    assert plan_uses_index(plan, "idx_conv_request_deliveries_taken"), json.dumps(plan.plan)


async def test_idx_conv_request_deliveries_takers(pool: Any) -> None:
    """Flips if ``CollectionRequestStore.takers`` stops reading idx_conv_request_deliveries_takers: only the
    conversations asked about are read."""
    talks = await _seed(pool)
    captured = CapturedL3(real=pool)
    # the last three hundred rows, one of each conversation, are his
    assert await _collection_store(captured).takers(_CUSTOMER, _REVIEWS, talks[:3]) == dict.fromkeys(talks[:3], _BOB)
    plan = await _plan_of_the_one_read(pool, captured)
    assert plan_uses_index(plan, "idx_conv_request_deliveries_takers"), json.dumps(plan.plan)


async def test_idx_conv_request_deliveries_silent(pool: Any) -> None:
    """Flips if ``CollectionRequestStore.silent_deliveries`` stops reading idx_conv_request_deliveries_silent: of all
    that was ever delivered, the few rows to look at now."""
    await _seed(pool)
    now = datetime.now(UTC)
    await pool.execute(
        "UPDATE conversation_request_deliveries SET look_at = $1 WHERE request_id IN"
        " (SELECT request_id FROM conversation_request_deliveries LIMIT 5)",
        now,
    )
    await pool.execute("ANALYZE conversation_request_deliveries")
    captured = CapturedL3(real=pool)
    assert len(await _collection_store(captured).silent_deliveries(now, 100)) == 5
    plan = await _plan_of_the_one_read(pool, captured)
    assert plan_uses_index(plan, "idx_conv_request_deliveries_silent"), json.dumps(plan.plan)


async def test_idx_conv_requests_asked(pool: Any) -> None:
    """Flips if ``CollectionRequestStore.asked_by`` stops reading idx_conv_requests_asked: what one of a tenant's many
    askers still waits for, and nobody else's."""
    world = _World(_collection_store(pool))
    mine = await world.say(kind=RequestKind.QUESTION)
    columns = [
        row["column_name"]
        for row in await pool.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'conversation_requests'"
            " AND table_schema = current_schema()"
        )
    ]
    others = ", ".join(
        {"request_id": "gen_random_uuid()", "asker": "'agent:' || gen_random_uuid()"}.get(name, name)
        for name in columns
    )
    await pool.execute(
        f"INSERT INTO conversation_requests ({', '.join(columns)})"
        f" SELECT {others} FROM conversation_requests, generate_series(1, 5000)"
    )
    await pool.execute("ANALYZE conversation_requests")
    captured = CapturedL3(real=pool)
    assert [item.request_id for item in await _collection_store(captured).asked_by(_CUSTOMER, _ASKER)] == [mine]
    plan = await _plan_of_the_one_read(pool, captured)
    assert plan_uses_index(plan, "idx_conv_requests_asked"), json.dumps(plan.plan)


# ------------------------------------------------------------------ what becomes of a question


_LATE = timedelta(minutes=10)


def _told(store: RequestStore, **kwargs: Any) -> _World:
    """a world whose agents are told of what they asked by stored messages, and where silence is looked at."""
    return _World(
        store,
        stores_notices_for=lambda address: address.is_agent or address in (_REVIEWS, _BUILDS),
        waiting_after=_LATE,
        stuck_after=_LATE,
        **kwargs,
    )


async def _notices(world: _World, to: Address = _ASKER) -> list[tuple[str, bool]]:
    """the notices that wait for somebody, in order, and whether each wakes them. they are read by it."""
    found = []
    for request, row in await world.broker.ready(to):
        while row is not None:
            assert request.notice is not None and delivery_body(request, row)["wakes"] is request.notice["wakes"]
            found.append((str(request.notice["event"]), request.wakes))
            claimed = await world.broker.claim_delivery(_CUSTOMER, request.request_id, to, worker="pod-a")
            assert claimed is not None
            await world.broker.mark_sent(claimed)
            # the next of its conversation is ready now
            more = [pair for pair in await world.broker.ready(to) if pair[0].conversation_id == request.conversation_id]
            if not more:
                break
            request, row = more[0]
    return found


async def _why(request: Any, row: Delivery) -> str:
    return "nobody is connected"


async def _asked(world: _World, **kwargs: Any) -> tuple[UUID, Delivery]:
    """a question an agent has and read."""
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION, **kwargs)
    had = await world.have(request_id, _ANN)
    read = await world.read(request_id, _ANN, had.handover)
    assert read is not None
    return request_id, read


async def test_what_is_sent_says_whether_it_wakes_and_when_it_was_sent(store: RequestStore) -> None:
    world = _World(store)
    for kind, asked, wakes in (
        (RequestKind.QUESTION, None, True),
        (RequestKind.MESSAGE, None, False),
        (RequestKind.MESSAGE, True, True),
    ):
        request_id = await world.say(uuid7(), kind=kind, wakes=asked)
        request = await world.broker.get(_CUSTOMER, request_id)
        assert request is not None
        row = await world.take(request_id, _ANN)
        assert row is not None
        body = delivery_body(request, row)
        assert (body["wakes"], body["sent_at"]) == (wakes, request.date_created.isoformat())
        assert body["may_have_started"] is False
    world.clock.now += _WITHIN + timedelta(seconds=1)
    row = await world.take(request_id, _ANN)
    assert row is not None and request is not None and delivery_body(request, row)["may_have_started"] is True


@pytest.mark.parametrize(
    ("event", "about"),
    [
        ("turn_stopped", {}),
        ("turn_failed", {"how": "usage_limit", "until": "2027-01-02T12:00:00Z"}),
        ("turn_ended", {}),
    ],
)
async def test_a_turn_that_ends_without_an_answer_is_told_once_and_leaves_it_open(
    store: RequestStore, event: Any, about: dict[str, str]
) -> None:
    world = _told(store)
    request_id, had = await _asked(world)
    for first in (True, False):
        told = await world.broker.report(_CUSTOMER, request_id, _ANN, event, handover=had.handover, about=about)
        assert told is first
    assert await _notices(world) == [(event, True)]
    assert (await world.answer(request_id, _ANN, had.handover)).settled
    assert not await world.broker.report(_CUSTOMER, request_id, _ANN, event, handover=had.handover, about={"n": 1})


async def test_only_the_agent_that_has_it_reports_on_it(store: RequestStore) -> None:
    world = _told(store)
    request_id, had = await _asked(world)
    for agent, handover, code in (
        (_BOB, had.handover, "old_handover"),
        (_ANN, had.handover + 1, "old_handover"),
        (_ANN, None, "handover_needed"),
    ):
        with pytest.raises(RequestRefused) as refused:
            await world.broker.report(_CUSTOMER, request_id, agent, "turn_ended", handover=handover)
        assert refused.value.code == code
    assert await _notices(world) == []


async def test_progress_wakes_nobody_and_starts_the_clock_of_silence_anew(store: RequestStore) -> None:
    world = _told(store)
    request_id, had = await _asked(world)
    for _ in range(3):  # far longer than the limit in all, never silent for as long
        world.clock.now += _LATE - timedelta(minutes=1)
        assert await world.broker.report(
            _CUSTOMER, request_id, _ANN, "progress", handover=had.handover, text="half way"
        )
        assert await world.broker.look_at_silent(_why) == []
    assert await _notices(world) == [("progress", False)] * 3
    world.clock.now += _LATE + timedelta(minutes=1)
    (stuck,) = await world.broker.look_at_silent(_why)
    assert stuck[0].request_id == request_id and stuck[1].reader == _ANN
    world.clock.now += _LATE * 10
    assert await world.broker.look_at_silent(_why) == []  # said once
    assert await _notices(world) == [("stuck", False)]
    # silence is not an end: it is still hers, and when she is heard of again whoever asked is told that too
    assert await world.read(request_id, _ANN, had.handover) is not None
    assert await _notices(world) == [("landed", False)]
    assert (await world.answer(request_id, _ANN, had.handover)).settled


async def test_what_waits_is_told_with_its_reason_once_and_then_that_it_landed(store: RequestStore) -> None:
    world = _told(store)
    request_id = await world.say(uuid7(), kind=RequestKind.QUESTION)
    await world.say(uuid7())  # a plain message may wait
    reasons = iter(["nobody is connected", "nobody is connected", "paused"])

    async def why(request: Any, row: Delivery) -> str:
        return next(reasons)

    assert await world.broker.look_at_silent(why) == [] == await _notices(world)
    for days, expected in ((1, [("waiting", False)]), (3, []), (9, [("waiting", False)])):
        world.clock.now += timedelta(days=days)
        assert await world.broker.look_at_silent(why) == []
        assert await _notices(world) == expected
    had = await world.have(request_id, _ANN)
    assert await _notices(world) == []  # it has reached her stream, she has not read it
    await world.read(request_id, _ANN, had.handover)
    assert await _notices(world) == [("landed", False)]
    await world.read(request_id, _ANN, had.handover)
    assert await _notices(world) == []


async def test_five_hand_overs_without_being_read_are_a_failure_and_the_next_goes_on(store: RequestStore) -> None:
    world = _told(store, max_handovers=5)
    pod = _Pod(store, world.rules, broker=world.broker)
    talk = uuid7()
    first = await world.say(talk, kind=RequestKind.QUESTION)
    second = await world.say(talk, kind=RequestKind.QUESTION)
    for _ in range(5):
        assert await world.take(first, _ANN) is not None
        world.clock.now += _WITHIN + timedelta(seconds=1)
        assert second not in await world.waiting(_ANN)
    ann = _Reader(pod, _ANN)
    assert await ann.until(1) == [str(second)]
    await ann.leave()
    assert (await world.row(first)).status is DeliveryStatus.FAILED
    assert await _notices(world) == [("failed", True)]


async def test_one_given_back_by_its_sender_does_not_count_as_a_hand_over(store: RequestStore) -> None:
    world = _told(store, max_handovers=1)
    request_id = await world.say(uuid7())
    for _ in range(3):
        claimed = await world.take(request_id, _ANN)
        assert claimed is not None and not world.broker.handed_over_too_often(claimed)
        await world.broker.release_delivery(claimed)


async def test_a_failure_is_told_when_no_copy_is_left_and_never_of_a_notice(store: RequestStore) -> None:
    world = _told(store)
    request_id = await world.say(to=(_ANN, _BOB), kind=RequestKind.QUESTION)
    request = await world.broker.get(_CUSTOMER, request_id)
    assert request is not None
    for agent, told in ((_ANN, []), (_BOB, [("failed", True)])):
        claimed = await world.broker.claim_delivery(_CUSTOMER, request_id, agent, worker="pod-a")
        assert claimed is not None
        await world.broker.mark_failed(claimed, failure="refused", tell=request)
        assert await _notices(world) == told
    asked, had = await _asked(world)
    await world.broker.report(_CUSTOMER, asked, _ANN, "turn_ended", handover=had.handover)
    ((notice, row),) = await world.broker.ready(_ASKER)
    claimed = await world.broker.claim_delivery(_CUSTOMER, row.request_id, _ASKER, worker="pod-a")
    assert claimed is not None
    await world.broker.mark_failed(claimed, failure="refused", tell=notice)
    assert await _notices(world, _ANN) == []


@pytest.mark.parametrize("kind", [RequestKind.QUESTION, RequestKind.MESSAGE])
async def test_taking_back_says_what_can_be_known(store: RequestStore, kind: RequestKind) -> None:
    world = _told(store)
    waits, taken, arrived, read = [await world.say(uuid7(), kind=kind) for _ in range(4)]
    await world.take(taken, _ANN)
    await world.have(arrived, _ANN)
    had = await world.have(read, _ANN)
    await world.read(read, _ANN, had.handover)
    with pytest.raises(RequestRefused, match="not_the_asker"):
        await world.broker.take_back(_CUSTOMER, waits, by=_ANN)
    for _ in range(2):  # its first reply may have been lost
        for request_id, expected in (
            (waits, TakenBack.TAKEN_BACK),
            (taken, TakenBack.UNKNOWN),
            (arrived, TakenBack.UNKNOWN),
            (read, TakenBack.LANDED),
        ):
            assert await world.broker.take_back(_CUSTOMER, request_id, by=_ASKER) is expected
    assert await world.waiting(_BOB) == []
    asks = kind is RequestKind.QUESTION
    assert await _notices(world, _ANN) == ([("withdrawn", False)] * 2 if asks else [])  # those she was given
    if asks:
        with pytest.raises(RequestRefused, match="not_pending"):
            await world.answer(read, _ANN, had.handover)


async def test_what_is_stopped_is_told_to_both_and_never_runs_again(store: RequestStore) -> None:
    world = _told(store)
    boss = Address.user(uuid7())
    request_id, had = await _asked(world)
    message = await world.say(uuid7())
    for each in (request_id, message, request_id, message):
        await world.broker.stop(_CUSTOMER, each, by=boss, why="enough")
    stopped = await world.broker.get(_CUSTOMER, request_id)
    assert stopped is not None and (stopped.status, stopped.settled_by) == (RequestStatus.STOPPED, str(boss))
    assert await _notices(world) == [("stopped", True)] * 2
    assert await _notices(world, _ANN) == [("stopped", True)]
    assert await world.waiting(_BOB) == []
    who = Answerer(address=_ANN, proved_by="session")
    with pytest.raises(RequestRefused, match="stopped"):
        await world.broker.reopen(_CUSTOMER, request_id, who, handover=had.handover)
    quiet = await world.say(uuid7(), kind=RequestKind.QUESTION)
    await world.broker.stop(_CUSTOMER, quiet, by=boss, why="enough", tell=False)
    assert await _notices(world) == []


async def test_closing_a_question_tells_the_other_side(store: RequestStore) -> None:
    world = _told(store)
    hers, had = await _asked(world)
    mine, _ = await _asked(world)
    await world.broker.close(
        _CUSTOMER, hers, Answerer(address=_ANN, proved_by="session"), note="no need", handover=had.handover
    )
    await world.broker.close(_CUSTOMER, mine, Answerer(address=_ASKER, proved_by="session"), note="found it")
    await world.broker.close(_CUSTOMER, mine, Answerer(address=_ASKER, proved_by="session"), note="found it myself")
    assert await _notices(world) == [("closed", True)]
    assert await _notices(world, _ANN) == [("closed", True)]
    unseen = await world.say(uuid7(), kind=RequestKind.QUESTION)
    await world.broker.close(_CUSTOMER, unseen, Answerer(address=_ASKER, proved_by="session"), note="found it")
    assert await world.broker.asked_by(_CUSTOMER, _ASKER) == []
    pod = _Pod(store, world.rules, broker=world.broker)
    ann = _Reader(pod, _ANN)
    other = await pod.say(_REVIEWS)
    assert await ann.until(1) == [other]  # a closed question is given to nobody
    await ann.leave()
    assert (await world.row(unseen)).failure == "the request was closed first"


async def test_what_is_held_back_waits_in_order_and_hides_nothing(store: RequestStore) -> None:
    world = _told(store)
    talks = [uuid7() for _ in range(25)]
    for talk in talks:
        await world.say(talk)
        await world.say(talk, to=(_ANN,))
    world.rules.held = dict.fromkeys(talks, "paused")
    free, own = await world.say(uuid7()), await world.say(uuid7(), to=(_ANN,))
    assert await world.waiting(_ANN) == [free]
    assert [row.request_id for _, row in await world.broker.ready(_ANN, limit=5)] == [own]
    world.rules.held = {}
    before = {row.request_id: row.version for row in await store.pending_deliveries(limit=100, recipient=_REVIEWS)}
    await world.broker.nudge(_CUSTOMER, _REVIEWS)
    after = {row.request_id: row.version for row in await store.pending_deliveries(limit=100, recipient=_REVIEWS)}
    assert sum(before[key] != after[key] for key in before) == 1  # one row's change has every stream look
    assert len(await world.waiting(_ANN)) == 26


async def test_an_answer_goes_to_another_agent_of_the_inbox_once_its_asker_has_left(store: RequestStore) -> None:
    world = _told(store)
    request_id = await world.say(uuid7(), to=(_BOB,), asker=_ANN, kind=RequestKind.QUESTION, asker_inbox=_BUILDS)
    await world.answer(request_id, _BOB, None)
    world.clock.now += _LATE * 2
    await world.broker.look_at_silent(_why)
    assert await world.waiting(_ASKER, of=_BUILDS) == []  # she is only away: it stays hers
    assert len(await world.broker.ready(_ANN)) == 1
    world.rules.workers[_BUILDS] = frozenset({_ASKER})
    world.clock.now += timedelta(hours=2)
    await world.broker.look_at_silent(_why)
    assert await world.broker.ready(_ANN) == []
    ((notice, row),) = [pair async for pair in world.broker.ready_from(_CUSTOMER, _BUILDS, _ASKER)]
    assert notice.notice is not None and notice.notice["event"] == "answered" and notice.wakes
    assert delivery_body(notice, row)["answer"] == "done"


async def test_a_question_handed_on_is_the_other_agents(store: RequestStore) -> None:
    world = _told(store)
    boss = Address.user(uuid7())
    request_id, had = await _asked(world)
    request = await world.broker.get(_CUSTOMER, request_id)
    assert request is not None
    behind = await world.say(request.conversation_id)
    with pytest.raises(RequestRefused, match="not_an_addressee"):
        await world.broker.hand_on(_CUSTOMER, request_id, inbox=_REVIEWS, to=Address.agent(uuid7()), by=boss)
    await world.broker.hand_on(_CUSTOMER, request_id, inbox=_REVIEWS, to=_BOB, by=boss)
    with pytest.raises(RequestRefused, match="old_handover"):
        await world.answer(request_id, _ANN, had.handover)
    assert await world.waiting(_ANN) == [] and await world.waiting(_BOB) == [request_id]
    again = await world.have(request_id, _BOB)
    assert delivery_body(request, again)["may_have_started"]  # she may have begun it
    assert await world.waiting(_BOB) == [behind] and await world.waiting(_ANN) == []
    assert await _notices(world, _ANN) == [("handed_on", False)]
    assert (await world.answer(request_id, _BOB, again.handover)).settled


async def test_a_question_handed_on_and_back_has_a_new_number(store: RequestStore) -> None:
    """what its first agent still says of the copy it lost is refused, though it has the question again."""
    world = _told(store)
    boss = Address.user(uuid7())
    request_id, had = await _asked(world)
    for to in (_BOB, _ANN):
        await world.broker.hand_on(_CUSTOMER, request_id, inbox=_REVIEWS, to=to, by=boss)
    with pytest.raises(RequestRefused, match="old_handover"):
        await world.answer(request_id, _ANN, had.handover)
    again = await world.have(request_id, _ANN)
    assert (await world.answer(request_id, _ANN, again.handover)).settled


async def test_one_that_cannot_expire_keeps_no_other_from_it(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _told(store)
    due = []
    for minutes in (1, 2):
        new = NewRequest(
            customer_id=_CUSTOMER,
            kind=RequestKind.QUESTION,
            asker=_ASKER,
            to=[_ANN],
            text="hello",
            expires_at=world.clock.now + timedelta(minutes=minutes),
        )
        due.append((await world.broker.record(new)).request_id)
    expire = world.broker.expire

    async def expires(customer_id: UUID, request_id: UUID) -> Any:
        if request_id == due[0]:
            raise RequestRefused("not_pending", "answered as it ran out")
        return await expire(customer_id, request_id)

    monkeypatch.setattr(world.broker, "expire", expires)
    world.clock.now += timedelta(minutes=5)
    assert [item.request.request_id for item in await world.broker.expire_due()] == [due[1]]
    assert await _notices(world) == [("expired", True)]
