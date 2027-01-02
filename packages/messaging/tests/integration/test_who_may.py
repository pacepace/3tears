"""who may send, take, answer and approve: each row of ``docs/agent-messaging-design.md``'s section 6.2 table, both ways.

Rights are given one action at a time to one side at a time, so a test fails when a check asks for another action or leaves
a side out.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest

from threetears.agent.acl import AclCache, GroupMembership, MemberType, ensure_platform_role
from threetears.agent.acl.loaders import CollectionGrantLoader, CollectionMembershipLoader
from threetears.agent.audit import AuditEvent
from threetears.conversations.requests import (
    Address,
    Delivery,
    DeliverySender,
    DeliveryStatus,
    MemoryRequestStore,
    RequestKind,
    RequestRefused,
    RequestStatus,
    StreamChannel,
)
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.messaging import (
    Agent,
    Inbox,
    Message,
    MessageAction,
    MessageRights,
    MessageRole,
    Messenger,
    RightsUnknown,
    Speaker,
    inbox_address,
)

from .world import World, open_world

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

WORK, SEND, ASK, APPROVE = (
    MessageAction.WORK,
    MessageAction.SEND,
    MessageAction.ASK_APPROVAL,
    MessageAction.APPROVE,
)
_APPROVAL = {
    "action_requests": [{"name": "deploy", "args": {}}],
    "review_configs": [{"action_name": "deploy", "allowed_decisions": ["approve", "reject"]}],
}


class _Heard:
    """keeps what is recorded."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


class _Office:
    """a customer whose agents message each other. Ann's agent is an outsider to Bob's two inboxes, ``desk`` and ``queue``;
    Bob's own agent works ``queue``."""

    world: World
    mine: Agent
    taker: Agent
    deploy: Agent
    desk: Inbox
    queue: Inbox
    heard: _Heard
    store: MemoryRequestStore
    rights: MessageRights
    messenger: Messenger

    @classmethod
    async def open(cls, world: World) -> _Office:
        office = cls()
        office.world = world
        d = world.directory
        office.mine = await d.add_agent(world.ann, "mine")
        office.taker = await d.add_agent(world.bob, "taker")
        office.deploy = await d.add_agent(world.admin, "deploy", system=True)
        office.desk = await d.make_inbox(world.bob, world.bob_space.space_id, "desk")
        queue = await d.make_inbox(world.bob, world.bob_space.space_id, "queue")
        await d.add_worker(world.bob, queue.inbox_id, agent_id=office.taker.agent_id)
        office.queue = await world.inbox("bob/queue")
        for agent in (office.mine, office.taker, office.deploy):
            await office.claim(agent)
        office.heard = _Heard()
        office.store = MemoryRequestStore()
        office.rights = MessageRights(world.tables, world.cache)
        office.messenger = Messenger.over(office.store, office.rights, audit=office.heard)
        return office

    @property
    def customer(self) -> uuid.UUID:
        return self.world.ann.customer_id

    async def claim(self, agent: Agent, lasts: timedelta = timedelta(hours=1)) -> None:
        """a session is the agent, for a while."""
        now = datetime.now(UTC)
        claims = self.world.tables.claims
        row = {"customer_id": agent.customer_id, "agent_id": agent.agent_id, "generation": 1, "session": {}}
        dates = {"expires_at": now + lasts, "date_created": now, "date_updated": now}
        await claims.save_entity(claims.create({**row, **dates}))

    async def give(self, kind: MemberType, member: uuid.UUID, action: MessageAction, on: Inbox) -> None:
        """one right, and no other, to one person or agent by itself."""
        world, now = self.world, datetime.now(UTC)
        role = await ensure_platform_role(
            world.tables.roles, name=f"Only.{action}", description="", permissions={"message": [str(action)]}
        )
        group = uuid.uuid4()
        dates = {"date_created": now, "date_updated": now}
        groups, members = world.tables.groups, world.tables.members
        await groups.save_entity(
            groups.create(
                {"group_id": group, "name": f"{group}", "description": "", "customer_id": self.customer, **dates}
            )
        )
        who = {"id": uuid.uuid4(), "group_id": group, "member_type": kind.value, "member_id": member}
        await members.save_entity(members.create({**who, "customer_id": self.customer, "date_added": now}))
        async with world.pool.acquire() as conn, CallerTransaction(conn):
            await world.tables.assignments.grant_within(
                conn, group_id=group, role_id=role, namespace=on.namespace, beneath=False
            )
        world.cache.invalidate_all()

    async def send(
        self,
        speaker: Speaker,
        from_inbox: Inbox | uuid.UUID,
        to_inbox: Inbox | uuid.UUID,
        kind: RequestKind = RequestKind.QUESTION,
        **more: Any,
    ) -> uuid.UUID:
        """send something, and give its id."""
        of = [one.inbox_id if isinstance(one, Inbox) else one for one in (from_inbox, to_inbox)]
        payload = _APPROVAL if kind is RequestKind.APPROVAL else more.pop("payload", {})
        message = Message(kind, "the secret words", payload=payload, conversation_id=more.pop("conversation_id", None))
        sent = await self.messenger.send(speaker, message, from_inbox=of[0], to_inbox=of[1], **more)
        return sent.request_id

    async def sent_by(self, agent: Agent, name: str, kind: RequestKind = RequestKind.QUESTION) -> uuid.UUID:
        """something Ann's agent sent to an inbox it was let in to."""
        inbox = await self.world.inbox(name)
        await self.world.directory.let_in(
            self.world.bob, who=self.world.ann_space.space_id, on=inbox.inbox_id, role=MessageRole.SENDER
        )
        return await self.send(_agent(agent), agent.inbox_id, inbox, kind)

    async def take(self, agent: Agent, inbox: Inbox) -> Delivery:
        """hand an agent the next message of an inbox, as its stream does."""
        broker, address, who = self.messenger.broker, inbox_address(inbox), Address.agent(agent.agent_id)
        async for request, _ in broker.ready_from(self.customer, address, who):
            claimed = await broker.claim_delivery(
                self.customer, request.request_id, address, worker="pod", taken_by=who
            )
            assert claimed is not None
            return await broker.mark_sent(claimed)
        raise AssertionError("nothing to take")


def _agent(agent: Agent, acts_for: uuid.UUID | None = None) -> Speaker:
    return Speaker(agent.customer_id, user_id=acts_for, agent_id=agent.agent_id)


async def _refused(act: Any) -> str:
    """the code an act is refused with."""
    with pytest.raises(RequestRefused) as caught:
        await act
    return caught.value.code


# ---- sending, and asking for an approval

_KINDS = [(RequestKind.QUESTION, SEND), (RequestKind.MESSAGE, SEND), (RequestKind.APPROVAL, ASK)]


@pytest.mark.parametrize(("kind", "action"), _KINDS)
async def test_a_personal_agent_sends_when_it_and_its_owner_both_may(
    world: World, kind: RequestKind, action: MessageAction
) -> None:
    """``message.work`` on the one inbox and the right action on the other; each of the four is missed when it is not there."""
    office = await _Office.open(world)
    mine, desk, queue = office.mine, office.desk, office.queue
    steps = [
        (MemberType.AGENT, mine.agent_id, WORK, desk, "not_your_inbox"),
        (MemberType.USER, world.ann.user_id, WORK, desk, "not_your_inbox"),
        (MemberType.AGENT, mine.agent_id, action, queue, "may_not_send"),
        (MemberType.USER, world.ann.user_id, action, queue, "may_not_send"),
    ]
    for member, who, right, inbox, without in steps:
        # naming its owner, or somebody who may, changes nothing: the directory says whose it is
        for acts_for in (None, world.ann.user_id, world.bob.user_id):
            assert await _refused(office.send(_agent(mine, acts_for), desk, queue, kind)) == without
        await office.give(member, who, right, inbox)
    request = await office.store.get(office.customer, await office.send(_agent(mine), desk, queue, kind))
    assert request is not None
    assert (request.asker, request.asker_inbox) == (Address.agent(mine.agent_id), inbox_address(desk))
    other = RequestKind.QUESTION if kind is RequestKind.APPROVAL else RequestKind.APPROVAL
    assert await _refused(office.send(_agent(mine), desk, queue, other)) == "may_not_send"


@pytest.mark.parametrize(("kind", "action"), _KINDS)
@pytest.mark.parametrize("for_ann", [False, True])
async def test_a_system_agent_sends_alone_or_with_who_it_acts_for(
    world: World, kind: RequestKind, action: MessageAction, for_ann: bool
) -> None:
    """acting for Ann, what Ann may not do it may not either."""
    office = await _Office.open(world)
    deploy, desk, queue = office.deploy, office.desk, office.queue
    speaker = _agent(deploy, world.ann.user_id if for_ann else None)
    for right, inbox, without in ((WORK, desk, "not_your_inbox"), (action, queue, "may_not_send")):
        assert await _refused(office.send(speaker, desk, queue, kind)) == without
        await office.give(MemberType.AGENT, deploy.agent_id, right, inbox)
        if for_ann:
            assert await _refused(office.send(speaker, desk, queue, kind)) == without
            await office.give(MemberType.USER, world.ann.user_id, right, inbox)
    await office.send(speaker, desk, queue, kind)


@pytest.mark.parametrize(("kind", "action"), _KINDS)
async def test_a_person_sends_as_themselves(world: World, kind: RequestKind, action: MessageAction) -> None:
    """from an inbox they work, to one they may send to."""
    office = await _Office.open(world)
    ann, desk, queue = Speaker(office.customer, world.ann.user_id), office.desk, office.queue
    assert await _refused(office.send(ann, desk, queue, kind)) == "not_your_inbox"
    await office.give(MemberType.USER, world.ann.user_id, WORK, desk)
    assert await _refused(office.send(ann, desk, queue, kind)) == "may_not_send"
    await office.give(MemberType.USER, world.ann.user_id, action, queue)
    await office.send(ann, desk, queue, kind)


async def test_what_is_not_there_and_what_one_may_not_reach_are_refused_alike(world: World, pool: Any) -> None:
    """an id of nobody's, one of another customer's and one that is closed: the same words, so none of them is given away."""
    office, other = await _Office.open(world), await _Office.open(await open_world(pool))
    told = set()
    for nowhere in (uuid.uuid4(), other.queue.inbox_id, office.queue.inbox_id):
        with pytest.raises(RequestRefused) as caught:
            await office.send(_agent(office.mine), office.mine.inbox_id, nowhere)
        told.add((caught.value.code, str(caught.value)))
    assert len(told) == 1 and "message.send" in next(iter(told))[1]


async def test_nobody_reaches_another_customer(world: World) -> None:
    """whatever the grants say: the one place that compares the two."""
    office = await _Office.open(world)
    bob = Speaker(office.customer, world.bob.user_id)
    assert await office.rights.may_reach(bob, office.queue, SEND)
    assert not await office.rights.may_reach(replace(bob, customer_id=uuid.uuid4()), office.queue, SEND)


# ---- taking and answering


async def test_taking_and_answering_need_the_agent_and_its_owner(world: World) -> None:
    """``message.work`` for both, asked again for the answer: an agent that took a message and lost the right cannot answer."""
    office = await _Office.open(world)
    d, queue, mine = world.directory, office.queue, office.mine
    asked = await office.sent_by(mine, "bob/queue")
    works = partial(office.rights.may_work, office.customer, inbox_address(queue))
    helper = await d.add_agent(world.ann, "helper")
    await office.claim(helper)
    who = Address.agent(helper.agent_id)
    assert not await works(who) and await office.rights.worked_by(office.customer, who) == [
        inbox_address(await world.inbox("ann/helper"))
    ]
    await office.give(MemberType.AGENT, helper.agent_id, WORK, queue)
    assert not await works(who)
    await office.give(MemberType.USER, world.ann.user_id, WORK, queue)
    assert await works(who)

    taken = await office.take(office.taker, queue)
    answer = partial(office.messenger.answer, _agent(office.taker), asked, text="yes", handover=taken.handover)
    assert await _refused(office.messenger.answer(_agent(helper), asked, text="yes", handover=1)) == "old_handover"
    await d.remove_worker(world.bob, queue.inbox_id, agent_id=office.taker.agent_id)
    assert await _refused(answer()) == "not_found"
    await d.add_worker(world.bob, queue.inbox_id, agent_id=office.taker.agent_id)
    assert (await answer()).settled


async def test_a_system_agent_takes_alone_and_answers_with_who_it_acts_for(world: World) -> None:
    """nobody is behind it as it takes; acting for a person, both must hold the right to answer."""
    office = await _Office.open(world)
    inbox = await world.inbox("system/deploy")
    await world.directory.let_in(world.admin, who=world.ann_space.space_id, on=inbox.inbox_id, role=MessageRole.SENDER)
    asked = await office.send(_agent(office.mine), office.mine.inbox_id, inbox)
    taken = await office.take(office.deploy, inbox)
    for_bob = _agent(office.deploy, world.bob.user_id)
    answer = partial(office.messenger.answer, request_id=asked, text="yes", handover=taken.handover)
    assert await _refused(answer(for_bob)) == "not_found"
    await office.give(MemberType.USER, world.bob.user_id, WORK, inbox)
    assert (await answer(for_bob)).settled


async def test_a_person_who_works_an_inbox_answers_from_it(world: World) -> None:
    """and one who does not gets the answer for a message that is not there."""
    office = await _Office.open(world)
    asked = await office.sent_by(office.mine, "bob/queue")
    root = Speaker(office.customer, world.admin.user_id)
    with pytest.raises(RequestRefused) as caught:
        await office.messenger.answer(root, asked, text="yes")
    with pytest.raises(RequestRefused) as unknown:
        await office.messenger.answer(root, uuid.uuid4(), text="yes")
    assert str(caught.value) == str(unknown.value) and caught.value.code == "not_found"
    await office.give(MemberType.USER, world.admin.user_id, WORK, office.queue)
    assert (await office.messenger.answer(root, asked, text="yes")).settled


async def test_which_inboxes_an_agent_works_and_who_works_one(world: World) -> None:
    """both ends of the same question, and a worker whose owner left is on neither."""
    office = await _Office.open(world)
    taker, queue, own = Address.agent(office.taker.agent_id), inbox_address(office.queue), "bob/taker"
    assert set(await office.rights.worked_by(office.customer, taker)) == {queue, inbox_address(await world.inbox(own))}
    assert await office.rights.agents_of(office.customer, queue) == [taker]
    assert await office.rights.worked_by(uuid.uuid4(), taker) == []
    await world.directory.remove_worker(world.bob, office.queue.inbox_id, user_id=world.bob.user_id)
    assert await office.rights.worked_by(office.customer, taker) == [inbox_address(await world.inbox(own))]
    assert await office.rights.agents_of(office.customer, queue) == []


async def test_an_agent_is_there_while_its_claim_lasts(world: World) -> None:
    """no claim and a lapsed one are both nobody."""
    office = await _Office.open(world)
    gone = partial(office.rights.is_gone, office.customer)
    assert not await gone(Address.agent(office.mine.agent_id))
    idle = await world.directory.add_agent(world.ann, "idle")
    assert await gone(Address.agent(idle.agent_id))
    await office.claim(idle, lasts=timedelta(seconds=-1))
    assert await gone(Address.agent(idle.agent_id))


# ---- approving


async def test_an_approval_is_given_by_a_person_who_may_and_by_no_agent(world: World) -> None:
    """working the inbox is not enough, and an agent is refused even when it and its owner were given the right."""
    office = await _Office.open(world)
    asked = await office.sent_by(office.mine, "bob/queue", RequestKind.APPROVAL)
    request = await office.store.get(office.customer, asked)
    assert request is not None and not request.allow_agent_approvers
    assert request.to == (inbox_address(office.queue, APPROVE),)
    yes = [{"type": "approve"}]
    root, taker = Speaker(office.customer, world.admin.user_id), _agent(office.taker)
    await office.give(MemberType.USER, world.admin.user_id, WORK, office.queue)
    await office.give(MemberType.AGENT, office.taker.agent_id, APPROVE, office.queue)
    for speaker in (root, taker, _agent(office.deploy, world.bob.user_id)):
        assert await _refused(office.messenger.answer(speaker, asked, decisions=yes)) == "not_found"
    await office.give(MemberType.USER, world.admin.user_id, APPROVE, office.queue)
    done = await office.messenger.answer(root, asked, decisions=yes)
    assert done.settled and done.request.status is RequestStatus.APPROVED


# ---- one of them, or each of them


async def test_one_agent_takes_it_or_each_gets_it(world: World) -> None:
    """the inbox's own way, unless the sender says otherwise; the sender gets no copy."""
    office = await _Office.open(world)
    d, queue = world.directory, office.queue
    second = await d.add_agent(world.bob, "second")
    await office.claim(second)
    await d.add_worker(world.bob, queue.inbox_id, agent_id=second.agent_id)

    async def copies(**how: Any) -> set[Address]:
        sent = await office.send(_agent(office.taker), queue, queue, RequestKind.MESSAGE, **how)
        return {row.recipient for row in await office.store.deliveries(office.customer, sent)}

    shared, each = {inbox_address(queue)}, {Address.agent(second.agent_id)}
    assert (await copies(), await copies(topic=True)) == (shared, each)
    await d.set_topic(world.bob, queue.inbox_id, True)
    assert (await copies(), await copies(topic=False)) == (each, shared)
    asked = await office.send(_agent(office.taker), queue, queue, RequestKind.APPROVAL)
    assert [row.recipient for row in await office.store.deliveries(office.customer, asked)] == [
        inbox_address(queue, APPROVE)
    ]


async def test_a_message_nobody_else_could_take_is_refused(world: World) -> None:
    """an agent never takes its own; a person added to the inbox themselves can answer it, and gets no copy of a topic."""
    office = await _Office.open(world)
    d, taker, queue = world.directory, _agent(office.taker), office.queue
    assert await _refused(office.send(taker, queue, queue)) == "nobody_works_it"
    assert await _refused(office.send(taker, queue, office.desk)) == "nobody_works_it"
    await office.send(taker, queue, queue, RequestKind.APPROVAL)  # whoever may approve is not whoever works it
    await d.add_worker(world.bob, queue.inbox_id, user_id=world.bob.user_id)
    await office.send(taker, queue, queue)
    assert await _refused(office.send(taker, queue, queue, topic=True)) == "nobody_works_it"


# ---- while it waits


async def _handed_over(office: _Office, agent: Agent) -> None:
    """an agent's stream opens and looks once."""
    stream = StreamChannel(heartbeat=0.05)
    broker = office.messenger.broker
    sender = DeliverySender(broker=broker, store=office.store, routes={"agent": stream}, worker="pod")
    who = Address.agent(agent.agent_id)
    reading = stream.follow(who, look=partial(sender.sweep, recipient=who), confirms=True, customer_id=office.customer)
    async with asyncio.timeout(5):
        await anext(reading)
    await reading.aclose()


@pytest.mark.parametrize("lost", ["reach", "inbox"])
async def test_a_waiting_message_whose_sender_was_shut_out_fails_and_the_sender_is_told(
    world: World, lost: str
) -> None:
    """they may send there no more, or no longer work the inbox they sent it from."""
    office = await _Office.open(world)
    mine, queue, d = office.mine, office.queue, world.directory
    asked = await office.sent_by(mine, "bob/queue")
    if lost == "reach":
        await d.take_out(world.bob, who=world.ann_space.space_id, on=queue.inbox_id)
    else:
        await d.remove_worker(world.ann, mine.inbox_id, agent_id=mine.agent_id)
    await _handed_over(office, office.taker)
    (row,) = await office.store.deliveries(office.customer, asked)
    assert row.status is DeliveryStatus.FAILED and row.taken_by is not None
    told = [request for request in await _messages(office) if "notice" in request.payload["request"]]
    assert [notice.payload["request"]["notice"]["event"] for notice in told] == ["failed"]
    home = Address.agent(mine.agent_id) if lost == "reach" else inbox_address(await world.inbox("ann/mine"))
    assert told[0].to == (home,)


async def _messages(office: _Office) -> Sequence[Any]:
    """every message waiting for anybody."""
    rows = await office.store.pending_deliveries(limit=100)
    return [await office.store.get(row.customer_id, row.request_id) for row in rows]


async def test_who_a_system_agent_acted_for_is_asked_about_as_well(world: World) -> None:
    """nobody is at the door by then, so the message says who, and a sender cannot write that themselves."""
    office = await _Office.open(world)
    deploy, desk, queue = office.deploy, office.desk, office.queue
    for right, inbox in ((WORK, desk), (SEND, queue)):
        await office.give(MemberType.AGENT, deploy.agent_id, right, inbox)
    forged = {"messaging": {"for": str(Address.user(world.ann.user_id))}, "mine": 1}
    alone = await office.send(_agent(deploy), desk, queue, payload=forged)
    request = await office.store.get(office.customer, alone)
    assert request is not None and "messaging" not in request.payload and request.payload["mine"] == 1
    for_bob = await office.send(_agent(deploy, world.bob.user_id), desk, queue, payload=forged)
    request = await office.store.get(office.customer, for_bob)
    assert request is not None and await office.rights.may_send(request, inbox_address(queue))
    await world.directory.let_in(
        world.admin, who=world.ann_space.space_id, on=world.system.space_id, role=MessageRole.MANAGER
    )
    await world.directory.remove_person(world.admin, world.bob.user_id)
    assert not await office.rights.may_send(request, inbox_address(queue))


# ---- what cannot be read


class _FailingMemberships(CollectionMembershipLoader):
    """the real loader on a database that stopped answering."""

    async def load_for_user(self, user_id: uuid.UUID) -> tuple[GroupMembership, ...]:
        raise ConnectionRefusedError("the database is away")

    async def load_for_agent(self, agent_id: uuid.UUID) -> tuple[GroupMembership, ...]:
        raise ConnectionRefusedError("the database is away")


async def test_rights_that_cannot_be_read_refuse_as_try_again_and_take_nothing(world: World) -> None:
    """a send and an answer are refused and nothing is stored; an agent keeps the message it has."""
    office = await _Office.open(world)
    asked = await office.sent_by(office.mine, "bob/queue")
    taken = await office.take(office.taker, office.queue)
    tables = world.tables
    away = AclCache(
        membership_loader=_FailingMemberships(tables.members),
        grant_loader=CollectionGrantLoader(tables.assignments, tables.roles, tables.groups),
    )
    blind = Messenger.over(office.store, MessageRights(tables, away), audit=office.heard)
    before = len(await _messages(office))
    message = Message(RequestKind.QUESTION, "again")
    sending = blind.send(_agent(office.mine), message, from_inbox=office.mine.inbox_id, to_inbox=office.queue.inbox_id)
    assert await _refused(sending) == "try_again"
    answering = blind.answer(_agent(office.taker), asked, text="yes", handover=taken.handover)
    assert await _refused(answering) == "try_again"
    with pytest.raises(RightsUnknown):
        await blind.broker.give_back(office.customer, inbox_address(office.queue))
    (row,) = await office.store.deliveries(office.customer, asked)
    assert (row.status, row.taken_by) == (DeliveryStatus.SENT, Address.agent(office.taker.agent_id))
    assert len(await _messages(office)) == before and not await office.store.answers(office.customer, asked)
    assert office.heard.events[-1].details["refusal"] == "try_again"


# ---- closing, and what is recorded


async def test_who_sent_it_and_who_has_it_may_close_it(world: World) -> None:
    """an agent that only works the inbox may not end a question another was handed."""
    office = await _Office.open(world)
    queue = office.queue
    second = await world.directory.add_agent(world.bob, "second")
    await office.claim(second)
    await world.directory.add_worker(world.bob, queue.inbox_id, agent_id=second.agent_id)
    asked = await office.sent_by(office.mine, "bob/queue")
    taken = await office.take(office.taker, queue)
    close = partial(office.messenger.close, request_id=asked, note="done")
    assert await _refused(close(_agent(office.deploy))) == "not_found"
    assert await _refused(close(_agent(second))) == "not_a_party"
    assert await _refused(close(_agent(office.taker))) == "handover_needed"
    assert (await close(_agent(office.taker), handover=taken.handover)).is_closed
    assert (await close(_agent(office.mine))).closed_by == Address.agent(office.mine.agent_id)


async def test_each_step_and_each_refusal_is_recorded_with_ids_and_no_words(world: World) -> None:
    """sent, taken, answered, and a send and an answer refused."""
    office = await _Office.open(world)
    await _refused(office.send(_agent(office.mine), office.mine.inbox_id, office.queue))
    asked = await office.sent_by(office.mine, "bob/queue")
    taken = await office.take(office.taker, office.queue)
    await _refused(office.messenger.answer(_agent(office.deploy), asked, text="the secret words"))
    await office.messenger.answer(_agent(office.taker), asked, text="the secret words", handover=taken.handover)
    events = office.heard.events
    assert [(event.event_type, event.outcome) for event in events] == [
        ("messaging.refused", "failure"),
        ("security.request.created", "success"),
        ("security.request.taken", "success"),
        ("messaging.refused", "failure"),
        ("security.request.answered", "success"),
        ("security.request.approved", "success"),
    ]
    send, created, took, answer = events[:4]
    assert (send.action, answer.action) == ("send", "answer")
    assert send.calling_agent_id == office.mine.agent_id and send.details["refusal"] == "may_not_send"
    assert send.details["to_inbox"] == str(office.queue.inbox_id)
    assert created.details["asker_inbox"] == str(inbox_address(await world.inbox("ann/mine")))
    assert took.details["decided_by"] == str(Address.agent(office.taker.agent_id))
    assert answer.correlation_id == asked and answer.details["request_id"] == str(asked)
    kept = json.dumps([event.model_dump(mode="json") for event in events])
    assert "secret" not in kept and "bob/" not in kept
