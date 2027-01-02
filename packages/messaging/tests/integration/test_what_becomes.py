"""what becomes of a message: what is counted, held, paused, stopped, taken back and told, each rule of
``docs/agent-messaging-design.md``'s section 9.1 by itself.

Two agents, Ann's and Bob's, may message each other. A clock that only the test moves is behind everything.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest

from threetears.conversations.requests import (
    Address,
    ConversationRequest,
    Delivery,
    DeliverySender,
    DeliveryStatus,
    RequestKind,
    RequestRefused,
    RequestStatus,
    StreamChannel,
    TakenBack,
)
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.messaging import (
    Agent,
    DirectoryRefused,
    DirectoryTables,
    Inbox,
    Limits,
    Message,
    MessageControl,
    MessageRights,
    MessageRole,
    Messenger,
    Person,
    Refusal,
    Speaker,
    HowFar,
    Turn,
    TurnEnd,
    TurnOpener,
    inbox_address,
    looking_after,
    upkeep_dispatch,
)
from threetears.scheduled_jobs import JobFireCollection, JobTrigger, ScheduledJobCollection

from .office import APPROVAL, Office, refused, speaker_of
from .world import World, directory_on

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

MESSAGE, QUESTION, APPROVAL_KIND = RequestKind.MESSAGE, RequestKind.QUESTION, RequestKind.APPROVAL
_MINUTE = timedelta(minutes=1)


class Talk(Office):
    """Ann's agent and Bob's, each let in to the other's inbox, and a clock."""

    now: datetime
    theirs: Inbox
    hers: Inbox
    control: MessageControl

    @classmethod
    async def start(cls, world: World, **limits: Any) -> Talk:
        talk = await cls.open(world)
        d = world.directory
        talk.hers, talk.theirs = await world.inbox("ann/mine"), await world.inbox("bob/taker")
        await d.let_in(world.bob, who=world.ann_space.space_id, on=talk.theirs.inbox_id, role=MessageRole.SENDER)
        await d.let_in(world.ann, who=world.bob_space.space_id, on=talk.hers.inbox_id, role=MessageRole.SENDER)
        talk.now = datetime.now(UTC)
        for agent in (talk.mine, talk.taker, talk.deploy):
            await talk.claim(agent, timedelta(days=365))
        talk.serve(Limits(**limits))
        return talk

    def serve(self, limits: Limits, tables: DirectoryTables | None = None) -> None:
        """a service over what is stored."""
        tables = tables or self.world.tables
        self.rights = MessageRights(tables, self.world.cache, limits=limits, clock=lambda: self.now)
        self.messenger = Messenger.over(self.store, self.rights, audit=self.heard)
        self.control = MessageControl(self.messenger, self.world.directory, audit=self.heard)

    def home(self, agent: Agent) -> Inbox:
        """an agent's own inbox."""
        return self.hers if agent == self.mine else self.theirs

    async def say(
        self, agent: Agent, text: str, kind: RequestKind = MESSAGE, *, turn: Turn = Turn(), **more: Any
    ) -> ConversationRequest:
        """one of the two agents sends the other something."""
        other = self.theirs if agent == self.mine else self.hers
        message = Message(kind, text, **more)
        return await self.messenger.send(
            speaker_of(agent), message, from_inbox=self.home(agent).inbox_id, to_inbox=other.inbox_id, turn=turn
        )

    async def given(self, agent: Agent) -> list[tuple[ConversationRequest, Delivery]]:
        """everything an agent's stream would give it now, in order."""
        broker, who = self.messenger.broker, Address.agent(agent.agent_id)
        given: list[tuple[ConversationRequest, Delivery]] = []
        while True:
            found = await broker.ready(who, customer_id=self.customer)
            for inbox in await broker.inboxes_of(self.customer, who):
                found += [pair async for pair in broker.ready_from(self.customer, inbox, who)]
            if not found:
                return given
            request, row = found[0]
            to = {"taken_by": who} if row.recipient != who else {}
            claimed = await broker.claim_delivery(
                self.customer, request.request_id, row.recipient, worker="pod", confirm_within=_MINUTE, **to
            )
            assert claimed is not None
            given.append((request, await broker.mark_sent(claimed)))

    async def read(self, agent: Agent, *, woke: bool = False) -> list[tuple[ConversationRequest, Delivery]]:
        """everything an agent is given now, and it lands."""
        given = await self.given(agent)
        for request, row in given:
            await self.messenger.landed(speaker_of(agent), request.request_id, handover=row.handover, woke=woke)
        return given

    async def words(self, agent: Agent) -> list[str]:
        """the words of the messages an agent is given now; notices aside."""
        return [request.payload["request"]["text"] for request, _ in await self.read(agent) if request.notice is None]

    async def told(self, who: Agent | Person, *events: str) -> list[dict[str, Any]]:
        """what somebody was told that they were not told before; of some kinds only."""
        address = Address.agent(who.agent_id) if isinstance(who, Agent) else Address.user(who.user_id)
        found = []
        for request in await self.messenger.broker.addressed_to(self.customer, address, tuple(RequestStatus)):
            if request.notice is not None and (not events or request.notice["event"] in events):
                found.append(dict(request.notice))
        return found

    async def status(self, request_id: uuid.UUID) -> RequestStatus:
        request = await self.store.get(self.customer, request_id)
        assert request is not None
        return request.status


def _because_of(request: ConversationRequest) -> Turn:
    """the turn a message opened."""
    return Turn(TurnOpener.MESSAGE, request.request_id)


def _stranger(world: World) -> Person:
    """somebody of the same customer who works none of its inboxes."""
    return Person(world.admin.customer_id, uuid.uuid4())


async def _why(talk: Talk, agent: Agent, request: ConversationRequest) -> str | None:
    """why something one agent sent waits."""
    return (await talk.messenger.how_far(speaker_of(agent), request.request_id)).why


async def _looked_for(talk: Talk, request: ConversationRequest, act: Awaitable[Any]) -> bool:
    """whether an act has every process look for a waiting message again, which hears of it as its row changes."""
    talk.now += timedelta(seconds=1)
    [before] = await talk.store.deliveries(talk.customer, request.request_id)
    await act
    [after] = await talk.store.deliveries(talk.customer, request.request_id)
    return after.version > before.version


async def _exchange(talk: Talk, messages: int, pace: timedelta = timedelta(), *, apart: bool = False) -> list[str]:
    """the two answer each other, each in the turn the last one opened, and what each was given."""
    said = await talk.say(talk.mine, "0")
    first, given = said.conversation_id, []
    for number in range(1, messages + 1):
        reader, last = (talk.taker, said) if number % 2 else (talk.mine, said)
        words = await talk.words(reader)
        if not words:
            break
        given += words
        talk.now += pace
        said = await talk.say(reader, f"{number}", turn=_because_of(last), conversation_id=None if apart else first)
    return given


# ---- the run


async def test_a_fast_exchange_of_fifty_messages_is_not_held(world: World) -> None:
    talk = await Talk.start(world)
    assert await _exchange(talk, 50, timedelta(seconds=1)) == [f"{number}" for number in range(50)]
    assert await talk.told(world.ann) == [] and await talk.told(talk.mine, "held") == []


@pytest.mark.parametrize("pace", [timedelta(seconds=1), timedelta(minutes=40)], ids=["fast", "slow"])
async def test_two_agents_told_to_answer_each_other_for_ever_are_held(world: World, pace: timedelta) -> None:
    """at the limit, however slow they are: the time an agent works on a message is no pause. People are told once."""
    talk = await Talk.start(world)
    assert await _exchange(talk, 110, pace) == [f"{number}" for number in range(100)]
    for person in (world.ann, world.bob):
        [told] = await talk.told(person, "held")
        assert (told["why"], told["wakes"]) == ("run_limit", False)
    assert len(await talk.told(talk.mine, "held")) + len(await talk.told(talk.taker, "held")) == 1


async def test_a_loop_through_new_conversations_is_the_same_run(world: World) -> None:
    talk = await Talk.start(world, run=6)
    assert await _exchange(talk, 10, apart=True) == [f"{number}" for number in range(6)]


async def test_what_is_held_goes_on_in_order_when_a_person_says_so(world: World) -> None:
    """nothing was dropped or refused; the sender sees why it waits; and as many again may follow."""
    talk = await Talk.start(world, run=3)
    sent = [await talk.say(talk.mine, "0")]
    sent += [await talk.say(talk.mine, f"{n}", conversation_id=sent[0].conversation_id) for n in range(1, 5)]
    conversation = sent[0].request_id
    assert await talk.words(talk.taker) == ["0", "1", "2"]
    assert await _why(talk, talk.mine, sent[3]) == "held"
    assert await refused(talk.control.let_go_on(_stranger(world), conversation)) == "no_such_conversation"
    assert len(await talk.told(world.bob, "held")) == 1
    assert await _looked_for(talk, sent[3], talk.control.let_go_on(world.bob, conversation))
    assert await talk.words(talk.taker) == ["3", "4"]
    for n in range(5, 9):
        await talk.say(talk.mine, f"{n}", conversation_id=conversation)
    assert await talk.words(talk.taker) == ["5", "6", "7"]


async def _a_person_writes(talk: Talk, conversation: uuid.UUID) -> None:
    message = Message(MESSAGE, "go on", conversation_id=conversation)
    ann = Speaker(talk.customer, talk.world.ann.user_id)
    await talk.messenger.send(ann, message, from_inbox=talk.hers.inbox_id, to_inbox=talk.theirs.inbox_id)


async def _a_person_opens_the_turn(talk: Talk, conversation: uuid.UUID) -> None:
    await talk.say(talk.mine, "go on", turn=Turn(TurnOpener.PERSON), conversation_id=conversation)


async def _a_person_answers(talk: Talk, conversation: uuid.UUID) -> None:
    asked = await talk.say(talk.taker, "may I?", QUESTION, conversation_id=conversation)
    ann = Speaker(talk.customer, talk.world.ann.user_id)
    await talk.messenger.answer(ann, asked.request_id, text="go on")


@pytest.mark.parametrize("how", [_a_person_writes, _a_person_opens_the_turn, _a_person_answers])
async def test_a_person_ends_the_run_and_what_it_held_goes(world: World, how: Callable[[Talk, uuid.UUID], Any]) -> None:
    talk = await Talk.start(world, run=3)
    first = await talk.say(talk.mine, "0")
    for n in range(1, 4):
        last = await talk.say(talk.mine, f"{n}", conversation_id=first.request_id)
    assert await talk.words(talk.taker) == ["0", "1", "2"]
    assert await _looked_for(talk, last, how(talk, first.request_id))
    assert (await talk.words(talk.taker))[0] == "3"


async def test_a_pause_ends_the_run_unless_something_is_held(world: World) -> None:
    """what is held stays held: a loop must not free itself by waiting."""
    talk = await Talk.start(world, run=3)
    first = await talk.say(talk.mine, "0")
    for n in range(1, 3):
        await talk.say(talk.mine, f"{n}", conversation_id=first.request_id)
    talk.now += 16 * _MINUTE
    for n in range(3, 7):
        await talk.say(talk.mine, f"{n}", conversation_id=first.request_id)
    assert await talk.words(talk.taker) == ["0", "1", "2", "3", "4", "5"]
    talk.now += 16 * _MINUTE
    await talk.say(talk.mine, "7", conversation_id=first.request_id)
    assert await talk.words(talk.taker) == []


async def test_a_message_that_lay_unread_starts_a_new_run(world: World) -> None:
    """the time nobody was at it is a pause; the time an agent works on it is not."""
    talk = await Talk.start(world, run=2)
    first = await talk.say(talk.mine, "0")
    await talk.say(talk.mine, "1", conversation_id=first.request_id)
    talk.now += 16 * _MINUTE
    await talk.read(talk.taker)
    await talk.say(talk.taker, "late", turn=_because_of(first), conversation_id=first.request_id)
    assert await talk.words(talk.mine) == ["late"]


async def test_a_turn_opened_by_somebody_else_s_message_is_not_believed(world: World) -> None:
    """an agent that names a message it was never given is counted in the conversation it writes in."""
    talk = await Talk.start(world, run=1)
    never_given = await talk.say(talk.mine, "0")
    other = await talk.say(talk.taker, "1", turn=_because_of(never_given))
    assert other.payload["messaging"]["run"] == str(other.request_id)


async def test_the_same_words_three_times_are_held(world: World) -> None:
    """whichever of the two says them, and however they are spaced. Others go on, and so do a person's."""
    talk = await Talk.start(world)
    first = await talk.say(talk.mine, "thanks!")
    await talk.say(talk.taker, "thanks!", conversation_id=first.request_id)
    assert await talk.words(talk.mine) == ["thanks!"] and await talk.words(talk.taker) == ["thanks!"]
    third = await talk.say(talk.mine, " thanks! ", conversation_id=first.request_id)
    assert await talk.words(talk.taker) == [] and await _why(talk, talk.mine, third) == "held"
    [told] = await talk.told(world.bob, "held")
    assert told["why"] == "same_words"
    await talk.control.let_go_on(world.ann, first.request_id)
    assert await talk.words(talk.taker) == [" thanks! "]
    for _ in range(4):
        await _a_person_writes(talk, first.request_id)
    assert await talk.words(talk.taker) == ["go on"] * 4


async def test_answers_are_counted_and_never_held(world: World) -> None:
    talk = await Talk.start(world, run=2)
    first = await talk.say(talk.mine, "0", QUESTION)
    [(_, row)] = await talk.read(talk.taker)
    await talk.messenger.answer(speaker_of(talk.taker), first.request_id, text="a", handover=row.handover)
    assert [request.notice["event"] for request, _ in await talk.read(talk.mine) if request.notice] == [
        "answered",
        "settled",
    ]
    await talk.say(talk.mine, "1", conversation_id=first.request_id)
    assert await talk.words(talk.taker) == []


async def test_who_may_write_in_a_conversation(world: World) -> None:
    """only from an inbox that is in it: its id is no way in to another's."""
    talk = await Talk.start(world)
    first = await talk.say(talk.mine, "0")
    other = await world.directory.make_inbox(world.ann, world.ann_space.space_id, "other")
    await world.directory.add_worker(world.ann, other.inbox_id, agent_id=talk.mine.agent_id)
    message = Message(MESSAGE, "me too", conversation_id=first.request_id)
    sent = talk.messenger.send(speaker_of(talk.mine), message, from_inbox=other.inbox_id, to_inbox=talk.theirs.inbox_id)
    assert await refused(sent) == "no_such_conversation"


# ---- pausing


@pytest.mark.parametrize(
    ("what", "why"),
    [
        ("conversation", "conversation_paused"),
        ("inbox", "inbox_paused"),
        ("reader", "agent_paused"),
        ("sender", "sender_paused"),
    ],
)
async def test_what_is_paused_waits_over_a_restart_and_goes_on_in_order(world: World, what: str, why: str) -> None:
    talk = await Talk.start(world)
    sent = await talk.say(talk.mine, "0", QUESTION)
    conversation = sent.request_id
    who = {"reader": (world.bob, talk.taker), "sender": (world.ann, talk.mine)}

    async def paused(to: bool) -> None:
        if what == "conversation":
            await talk.control.set_conversation_paused(world.ann, conversation, to)
        elif what == "inbox":
            await talk.control.set_inbox_paused(world.bob, talk.theirs.inbox_id, to)
        else:
            person, agent = who[what]
            await talk.control.set_agent_paused(person, agent.agent_id, to)

    await paused(True)
    await talk.say(talk.mine, "1", conversation_id=conversation)
    talk.serve(Limits(), (await directory_on(world.pool))[0])
    assert await talk.words(talk.taker) == [] and await _why(talk, talk.mine, sent) == why
    assert await _looked_for(talk, sent, paused(False))
    assert await talk.words(talk.taker) == ["0", "1"]


async def test_who_may_pause_and_stop_a_conversation(world: World) -> None:
    """whoever works one of its inboxes, and the customer's administrators. To anybody else it is not there."""
    talk = await Talk.start(world)
    conversation = (await talk.say(talk.mine, "0")).request_id
    for act in (
        talk.control.set_conversation_paused(_stranger(world), conversation, True),
        talk.control.let_go_on(_stranger(world), conversation),
        talk.control.stop_conversation(_stranger(world), conversation, why="x"),
        talk.control.stop_conversation(world.ann, uuid.uuid4(), why="x"),
        talk.control.stop_conversation(world.admin, uuid.uuid4(), why="x"),
    ):
        assert await refused(act) == "no_such_conversation"
    await talk.control.set_conversation_paused(world.admin, conversation, True)
    assert await talk.words(talk.taker) == []
    await talk.control.set_conversation_paused(world.admin, conversation, False)
    await talk.control.let_go_on(world.admin, conversation)
    assert await talk.words(talk.taker) == ["0"]
    await talk.control.stop_conversation(world.admin, conversation, why="x")
    late = talk.say(talk.mine, "1", conversation_id=conversation)
    assert await refused(late) == "conversation_closed"


# ---- waking


async def test_what_wakes_an_idle_agent(world: World) -> None:
    """each row of the table in section 9 of the design."""
    talk = await Talk.start(world)
    out_of_the_blue = await talk.say(talk.mine, "0")
    assert not out_of_the_blue.wakes and (await talk.say(talk.mine, "1", QUESTION)).wakes
    same: dict[str, Any] = {"conversation_id": out_of_the_blue.request_id}
    assert not (await talk.say(talk.mine, "2", **same)).wakes  # only one side wrote
    talk.now += _MINUTE
    assert (await talk.say(talk.taker, "3", **same)).wakes and (await talk.say(talk.mine, "4", **same)).wakes
    for asks in (False, True):
        news = Message(MESSAGE, "news", wake=asks, **same)
        ends: dict[str, Any] = {"from_inbox": talk.hers.inbox_id, "to_inbox": talk.theirs.inbox_id}
        assert (await talk.messenger.send(speaker_of(talk.mine), news, **ends, topic=True)).wakes is asks
    talk.now += 16 * _MINUTE
    assert not (await talk.say(talk.mine, "5", **same)).wakes
    assert (await talk.say(talk.mine, "6", wake=True)).wakes
    await world.directory.set_wake_on_request(world.bob, talk.theirs.inbox_id, False)
    assert not (await talk.say(talk.mine, "7", wake=True)).wakes and (await talk.say(talk.mine, "8", QUESTION)).wakes


async def test_an_agent_is_woken_so_often_a_day_and_its_owner_is_told(world: World) -> None:
    """what would wake it waits; what would not still goes; more is one action away; and a day later it goes by itself."""
    talk = await Talk.start(world, wakes=2)
    for n in range(2):
        await talk.say(talk.mine, f"{n}", QUESTION)
        assert len(await talk.read(talk.taker, woke=True)) == 1
    [told] = await talk.told(world.bob, "held")
    assert (told["why"], told["agent_id"]) == ("wake_limit", str(talk.taker.agent_id))
    third = await talk.say(talk.mine, "2", QUESTION)
    await talk.say(talk.mine, "quiet")
    assert await talk.words(talk.taker) == ["quiet"] and await _why(talk, talk.mine, third) == "wake_limit"
    await talk.control.allow_more_wakes(world.bob, talk.taker.agent_id)
    assert await talk.words(talk.taker) == ["2"]
    await talk.control.allow_more_wakes(world.bob, talk.taker.agent_id)
    for n in range(3, 5):
        await talk.say(talk.mine, f"{n}", QUESTION)
        assert len(await talk.read(talk.taker, woke=True)) == 1
    await talk.say(talk.mine, "5", QUESTION)
    assert await talk.words(talk.taker) == []
    await talk.claim(talk.taker, timedelta(days=3))
    talk.now += timedelta(days=1)
    assert await talk.words(talk.taker) == ["5"]


# ---- how a turn ended


@pytest.mark.parametrize("end", list(TurnEnd))
async def test_whoever_asked_hears_how_the_turn_ended_and_the_question_stays_open(world: World, end: TurnEnd) -> None:
    """told once, with what it was, and until when. What the agent had written is marked incomplete and answers nothing."""
    talk = await Talk.start(world)
    asked = await talk.say(talk.mine, "0", QUESTION)
    [(_, row)] = await talk.read(talk.taker)
    until = talk.now + timedelta(hours=2)
    say = partial(
        talk.messenger.turn_ended,
        speaker_of(talk.taker),
        asked.request_id,
        end,
        handover=row.handover,
        failure="usage_limit",
        until=until,
        text="half a",
    )
    assert await say() and not await say()
    [told] = await talk.told(talk.mine)
    said = (told["event"], told["turn_failure"], told["until"], told["said"], told["incomplete"])
    assert said == (str(end), "usage_limit", until.isoformat(), "half a", True)
    assert await talk.status(asked.request_id) is RequestStatus.PENDING
    with pytest.raises(RequestRefused, match="hand"):
        await talk.messenger.turn_ended(speaker_of(talk.taker), asked.request_id, end, handover=row.handover + 1)
    await talk.messenger.answer(speaker_of(talk.taker), asked.request_id, text="whole", handover=row.handover)
    assert await talk.status(asked.request_id) is RequestStatus.ANSWERED


async def test_progress_is_told_and_wakes_nobody(world: World) -> None:
    talk = await Talk.start(world)
    asked = await talk.say(talk.mine, "0", QUESTION)
    [(_, row)] = await talk.read(talk.taker)
    assert await talk.messenger.progress(speaker_of(talk.taker), asked.request_id, "half", handover=row.handover)
    [told] = await talk.told(talk.mine)
    assert (told["event"], told["said"], told["wakes"]) == ("progress", "half", False)
    assert await talk.status(asked.request_id) is RequestStatus.PENDING


async def test_a_message_that_went_to_another_has_not_landed(world: World) -> None:
    """the connector is told so, and shows its agent nothing."""
    talk = await Talk.start(world)
    asked = await talk.say(talk.mine, "0", QUESTION)
    [(_, row)] = await talk.given(talk.taker)
    for who, handover in ((talk.taker, row.handover + 1), (talk.deploy, row.handover)):
        landed = talk.messenger.landed(speaker_of(who), asked.request_id, handover=handover)
        assert await refused(landed) == "old_handover"
    assert (await talk.messenger.how_far(speaker_of(talk.mine), asked.request_id)).how_far is HowFar.HANDED_OVER


async def test_a_message_handed_over_too_often_has_failed_and_its_sender_is_told(world: World) -> None:
    """and what waited behind it moves on. The number is the service's."""
    talk = await Talk.start(world, hand_overs=2)
    asked = await talk.say(talk.mine, "0", QUESTION)
    await talk.say(talk.mine, "1", conversation_id=asked.request_id)
    broker, who = talk.messenger.broker, Address.agent(talk.taker.agent_id)
    inbox = inbox_address(talk.theirs)
    for _ in range(2):
        assert await broker.claim_delivery(
            talk.customer, asked.request_id, inbox, worker="pod", confirm_within=_MINUTE, taken_by=who
        )
        talk.now += 10 * _MINUTE
    stream = StreamChannel(heartbeat=0.05)
    sender = DeliverySender(broker=broker, store=talk.store, routes={"agent": stream}, worker="pod")
    reading = stream.follow(who, look=partial(sender.sweep, recipient=who), confirms=True, customer_id=talk.customer)
    body = None
    while body is None:
        body = await anext(reading)
    await reading.aclose()
    assert body["text"] == "1"
    [told] = await talk.told(talk.mine, "failed")
    assert told["request_id"] == str(asked.request_id)


# ---- what one asked


async def test_an_agent_is_reminded_of_what_it_waits_for(world: World) -> None:
    """whom it asked and how far each got; to one inbox when it is about to ask there again."""
    talk = await Talk.start(world)
    first = await talk.say(talk.mine, "0", QUESTION)
    await talk.read(talk.taker)
    second = await talk.say(talk.mine, "1", QUESTION)
    await talk.say(talk.mine, "no question")
    me = speaker_of(talk.mine)
    waiting = await talk.messenger.waiting_for(me)
    assert [(one.request.request_id, one.how_far, one.why) for one in waiting] == [
        (first.request_id, HowFar.LANDED, None),
        (second.request_id, HowFar.WAITING, "busy"),
    ]
    assert await talk.messenger.waiting_for(me, to_inbox=talk.queue.inbox_id) == []
    assert len(await talk.messenger.waiting_for(me, to_inbox=talk.theirs.inbox_id)) == 2
    assert await talk.messenger.waiting_for(speaker_of(talk.taker)) == []


async def test_an_agent_is_given_back_the_questions_it_holds(world: World) -> None:
    """after its memory was cut: those it has and has not answered, with the number each answer names."""
    talk = await Talk.start(world)
    first, second = [await talk.say(talk.mine, f"{n}", QUESTION) for n in range(2)]
    given = {request.request_id: row for request, row in await talk.read(talk.taker)}
    await talk.say(talk.mine, "not given yet", QUESTION)
    me = speaker_of(talk.taker)
    await talk.messenger.answer(me, first.request_id, text="a", handover=given[first.request_id].handover)
    [(request, row)] = await talk.messenger.holding(me)
    assert request.request_id == second.request_id
    await talk.messenger.answer(me, second.request_id, text="b", handover=row.handover)
    assert await talk.messenger.holding(me) == []


async def test_a_message_is_taken_back_as_far_as_it_can_be(world: World) -> None:
    """never said to be taken back when it may have been read."""
    talk = await Talk.start(world)
    me = speaker_of(talk.mine)
    unsent, on_its_way, landed = [await talk.say(talk.mine, f"{n}") for n in range(3)]
    await talk.control.set_conversation_paused(world.ann, unsent.request_id, True)
    given = {request.request_id: row.handover for request, row in await talk.given(talk.taker)}
    handover = given[landed.request_id]
    await talk.messenger.landed(speaker_of(talk.taker), landed.request_id, handover=handover)
    results = [await talk.messenger.take_back(me, one.request_id) for one in (unsent, on_its_way, landed)]
    assert results == [TakenBack.TAKEN_BACK, TakenBack.UNKNOWN, TakenBack.LANDED]
    assert await refused(talk.messenger.take_back(speaker_of(talk.taker), unsent.request_id)) == "not_found"
    await talk.control.set_conversation_paused(world.ann, unsent.request_id, False)
    assert await talk.words(talk.taker) == []


async def test_a_send_tried_again_is_one_send(world: World) -> None:
    """the same id with the same words is the first one; with others, or from another, it is refused."""
    talk = await Talk.start(world)
    chosen = uuid.uuid4()
    first = await talk.say(talk.mine, "0", QUESTION, request_id=chosen)
    assert await talk.say(talk.mine, "0", QUESTION, request_id=chosen) == first
    assert await refused(talk.say(talk.mine, "1", QUESTION, request_id=chosen)) == "request_exists"
    assert await refused(talk.say(talk.taker, "0", QUESTION, request_id=chosen)) == "request_exists"
    assert await talk.words(talk.taker) == ["0"]
    row = await talk.messenger.conversations.row(talk.customer, chosen)
    assert row is not None and row["messages"] == 1


# ---- ending a conversation


async def test_an_agent_ends_a_conversation_and_the_other_side_is_told_once(world: World) -> None:
    """woken only for a question this leaves open. Nothing more is sent in it."""
    talk = await Talk.start(world)
    first = await talk.say(talk.mine, "0")
    await talk.read(talk.taker)
    close = talk.messenger.close_conversation
    assert await refused(close(speaker_of(talk.deploy), first.request_id, note="x")) == "no_such_conversation"
    await close(speaker_of(talk.taker), first.request_id, note="done here")
    await close(speaker_of(talk.taker), first.request_id, note="done here")
    [told] = await talk.told(talk.mine)
    assert (told["event"], told["note"], told["wakes"]) == ("conversation_closed", "done here", False)
    for agent in (talk.mine, talk.taker):
        assert await refused(talk.say(agent, "more", conversation_id=first.request_id)) == "conversation_closed"
    asked = await talk.say(talk.mine, "1", QUESTION)
    await talk.read(talk.taker)
    await close(speaker_of(talk.taker), asked.request_id, note="no")
    assert await talk.status(asked.request_id) is RequestStatus.STOPPED
    assert [one["wakes"] for one in await talk.told(talk.mine)] == [False, True]


async def test_a_person_stops_a_conversation_and_nothing_in_it_runs_again(world: World) -> None:
    """what nobody had read is never given out, after a resume or a restart either, and each agent hears it once."""
    talk = await Talk.start(world)
    asked = await talk.say(talk.mine, "0", QUESTION)
    await talk.read(talk.taker)
    waiting = [await talk.say(talk.mine, f"{n}", conversation_id=asked.request_id) for n in range(1, 3)]
    await talk.control.stop_conversation(world.bob, asked.request_id, why="enough")
    assert await talk.status(asked.request_id) is RequestStatus.STOPPED
    for agent in (talk.mine, talk.taker):
        [told] = await talk.told(agent)
        assert (told["event"], told["note"], told["stopped"]) == ("conversation_closed", "enough", True)
    await talk.control.let_go_on(world.bob, asked.request_id)
    talk.serve(Limits())
    talk.now += timedelta(hours=1)
    assert await talk.words(talk.taker) == []
    for one in waiting:
        [row] = await talk.store.deliveries(talk.customer, one.request_id)
        assert (row.status, row.failure) == (DeliveryStatus.FAILED, "stopped")
    assert await refused(talk.messenger.answer(speaker_of(talk.taker), asked.request_id, text="a", handover=1))


# ---- inboxes


async def test_an_inbox_for_one_agent_is_worked_by_one_until_its_session_ends(world: World) -> None:
    """the other takes over then. What the first had read it may still answer, as giving it away could do the work twice."""
    talk = await Talk.start(world)
    d, queue = world.directory, talk.queue
    second = await d.add_agent(world.bob, "second")
    await d.add_worker(world.bob, queue.inbox_id, agent_id=second.agent_id)
    await d.let_in(world.bob, who=world.ann_space.space_id, on=queue.inbox_id, role=MessageRole.SENDER)
    await d.set_one_agent(world.bob, queue.inbox_id, True)
    await talk.claim(second, timedelta(days=1))
    await talk.claim(talk.taker)
    sent = []
    for _ in range(2):
        sent.append(await talk.send(speaker_of(talk.mine), talk.hers, queue))
    [first, _] = await talk.read(talk.taker)
    sent.append(await talk.send(speaker_of(talk.mine), talk.hers, queue))
    assert await talk.read(second) == []
    talk.now += timedelta(hours=2)
    assert [request.request_id for request, _ in await talk.read(second)] == sent[2:]
    await talk.claim(talk.taker, timedelta(days=1))
    assert await talk.read(talk.taker) == []
    answer = talk.messenger.answer(speaker_of(talk.taker), sent[0], text="a", handover=first[1].handover)
    assert (await answer).request.status is RequestStatus.ANSWERED


async def test_a_retired_inbox_is_over_and_whoever_waited_is_told(world: World) -> None:
    """questions to it and from it end, what nobody took is never given out, and nothing new is sent either way."""
    talk = await Talk.start(world)
    asked = await talk.say(talk.mine, "0", QUESTION)
    await talk.read(talk.taker)
    plain = await talk.say(talk.mine, "1")
    from_it = await talk.say(talk.taker, "2", QUESTION)
    with pytest.raises(DirectoryRefused):
        await talk.control.retire_inbox(world.ann, talk.theirs.inbox_id)
    for _ in range(2):  # stopped half way, it is asked for again
        assert (await talk.control.retire_inbox(world.bob, talk.theirs.inbox_id)).retired
    for one in (asked, from_it):
        assert await talk.status(one.request_id) is RequestStatus.STOPPED
    told = await talk.told(talk.mine, "stopped")
    assert {one["request_id"] for one in told} >= {str(asked.request_id), str(plain.request_id)}
    assert all(one["why"] == "bob/taker was retired" for one in told)
    assert await talk.words(talk.taker) == []
    for agent in (talk.mine, talk.taker):
        assert await refused(talk.say(agent, "3")) == "inbox_retired"


async def test_a_manager_hands_a_question_on(world: World) -> None:
    """with the rest of its conversation. Whoever had it may not answer any more."""
    talk = await Talk.start(world)
    d = world.directory
    second = await d.add_agent(world.bob, "second")
    await d.add_worker(world.bob, talk.theirs.inbox_id, agent_id=second.agent_id)
    await talk.claim(second)
    asked = await talk.say(talk.mine, "0", QUESTION)
    [(_, row)] = await talk.read(talk.taker)
    hand_on = partial(talk.control.hand_on, request_id=asked.request_id, to_agent=second.agent_id)
    assert await refused(hand_on(world.ann)) == "not_found"
    await hand_on(world.bob)
    await talk.say(talk.mine, "1", conversation_id=asked.request_id)
    assert await talk.words(talk.taker) == []
    late = talk.messenger.answer(speaker_of(talk.taker), asked.request_id, text="a", handover=row.handover)
    assert await refused(late) == "old_handover"
    assert await talk.words(second) == ["0", "1"]
    await d.set_one_agent(world.bob, talk.theirs.inbox_id, True)
    assert await refused(hand_on(world.bob)) == "one_agent_inbox"


async def test_a_removed_person_s_space_is_taken_over_and_cleaned_up(world: World) -> None:
    """what waits there can be ended by whoever took it over, with no need of its words."""
    talk = await Talk.start(world)
    asked = await talk.say(talk.mine, "0", QUESTION)
    made = [grant.grant_id for grant in await world.directory.grants_made_by(world.admin, world.bob.user_id)]
    await world.directory.remove_person(world.admin, world.bob.user_id, take_back=made)
    with pytest.raises(DirectoryRefused) as caught:
        await talk.control.retire_inbox(world.admin, talk.theirs.inbox_id)
    assert caught.value.refusal is Refusal.NOT_YOURS
    await world.directory.take_over_space(world.admin, world.bob_space.space_id)
    assert await talk.rights.in_charge_of(talk.theirs) == [Address.user(world.admin.user_id)]
    await talk.control.retire_inbox(world.admin, talk.theirs.inbox_id)
    assert await talk.status(asked.request_id) is RequestStatus.STOPPED


# ---- approvals


async def test_an_approval_is_checked_for_its_sender_as_it_is_given(world: World) -> None:
    """a yes to somebody shut out since is none: it ends instead."""
    talk = await Talk.start(world)
    bob = Speaker(talk.customer, world.bob.user_id)
    kept, lost = [await talk.say(talk.mine, "may I?", APPROVAL_KIND, payload=APPROVAL) for _ in range(2)]
    yes: dict[str, Any] = {"decisions": [{"type": "approve"}]}
    assert (await talk.messenger.answer(bob, kept.request_id, **yes)).request.status is RequestStatus.APPROVED
    await world.directory.take_out(world.bob, who=world.ann_space.space_id, on=talk.theirs.inbox_id)
    assert await refused(talk.messenger.answer(bob, lost.request_id, **yes)) == "asker_shut_out"
    assert await talk.status(lost.request_id) is RequestStatus.STOPPED


# ---- what the service does by itself


async def test_the_upkeep_runs_as_a_job_and_tells_who_waits_why(world: World) -> None:
    """what ran out ends; whoever asked hears that it waits and why, once; a silent reader's people hear that it is stuck."""
    talk = await Talk.start(world)
    registry = CollectionRegistry()
    registry.configure(l3_pool=world.pool)
    config = DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
    jobs = ScheduledJobCollection(registry=registry, config=config, nats_client=None)
    fires = JobFireCollection(registry=registry, config=config, nats_client=None)
    await talk.claim(talk.taker)
    had = await talk.say(talk.mine, "0", QUESTION)
    await talk.read(talk.taker)
    waits = await talk.say(talk.mine, "1", QUESTION)
    runs_out = await talk.say(talk.mine, "2", QUESTION, expires_at=talk.now + _MINUTE)
    talk.now += 12 * _MINUTE
    # two pods that start make one job of it, and the run that is due is one run
    for _ in range(2):
        async with looking_after(jobs, fires, upkeep_dispatch(talk.messenger), None, every=timedelta(minutes=5)):
            async with asyncio.timeout(30):
                while not await world.pool.fetchval("SELECT count(*) FROM job_fires WHERE status <> 'dispatching'"):
                    await asyncio.sleep(0.02)
    assert len((await jobs.list_jobs(limit=10)).jobs) == 1
    assert [dict(row) for row in await world.pool.fetch("SELECT status, error FROM job_fires")] == [
        {"status": "succeeded", "error": None}
    ]
    assert await talk.status(runs_out.request_id) is RequestStatus.EXPIRED
    [waiting] = await talk.told(talk.mine, "waiting")
    assert (waiting["request_id"], waiting["why"], waiting["wakes"]) == (str(waits.request_id), "busy", False)

    talk.now += timedelta(hours=1)  # by now the session is gone as well
    again = JobTrigger(
        job_id=uuid.uuid4(),
        partition_key=uuid.uuid4(),
        kind="messaging.look_after",
        payload={},
        schedule_type="interval",
        fired_at=talk.now,
        scheduled_fire_at=talk.now,
    )
    for _ in range(2):
        await upkeep_dispatch(talk.messenger)(again, uuid.uuid4())
    assert [one["why"] for one in await talk.told(talk.mine, "waiting")] == ["busy", "nobody_connected"]
    [stuck] = await talk.told(talk.mine, "stuck")
    assert stuck["request_id"] == str(had.request_id) and not stuck["wakes"]
    [for_bob] = await talk.told(world.bob, "stuck")
    assert for_bob["with"] == str(Address.agent(talk.taker.agent_id))
    assert await talk.status(had.request_id) is RequestStatus.PENDING


# ---- the audit trail


async def test_what_people_do_is_recorded_with_ids_only(world: World) -> None:
    talk = await Talk.start(world)
    first = await talk.say(talk.mine, "the secret words")
    await talk.read(talk.taker)
    talk.heard.events.clear()
    await talk.control.set_conversation_paused(world.ann, first.request_id, True)
    await talk.control.let_go_on(world.ann, first.request_id)
    await refused(talk.control.stop_conversation(_stranger(world), first.request_id, why="the secret reason"))
    await talk.messenger.close_conversation(speaker_of(talk.taker), first.request_id, note="the secret reason")
    ours = [event for event in talk.heard.events if event.event_type.startswith("messaging.")]
    assert [(event.action, event.details["refusal"], event.details["to"]) for event in ours] == [
        ("set_conversation_paused", None, True),
        ("let_go_on", None, None),
        ("stop_conversation", "no_such_conversation", None),
        ("close_conversation", None, None),
    ]
    assert {event.details["conversation_id"] for event in ours} == {str(first.request_id)}
    assert "secret" not in "".join(event.model_dump_json() for event in talk.heard.events)
