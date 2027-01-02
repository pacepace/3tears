"""a customer whose agents message each other, for the tests of what is sent, held, stopped and told."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Self

import pytest

from threetears.agent.acl import MemberType, ensure_platform_role
from threetears.agent.audit import AuditEvent
from threetears.conversations.requests import (
    Address,
    Delivery,
    MemoryRequestStore,
    RequestKind,
    RequestRefused,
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
    Speaker,
    inbox_address,
)

from .world import World

__all__ = ["APPROVAL", "Heard", "Office", "refused", "speaker_of"]

APPROVAL = {
    "action_requests": [{"name": "deploy", "args": {}}],
    "review_configs": [{"action_name": "deploy", "allowed_decisions": ["approve", "reject"]}],
}


class Heard:
    """keeps what is recorded."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


class Office:
    """a customer whose agents message each other. Ann's agent is an outsider to Bob's two inboxes, ``desk`` and ``queue``;
    Bob's own agent works ``queue``."""

    world: World
    mine: Agent
    taker: Agent
    deploy: Agent
    desk: Inbox
    queue: Inbox
    heard: Heard
    store: MemoryRequestStore
    rights: MessageRights
    messenger: Messenger

    @classmethod
    async def open(cls, world: World) -> Self:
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
        office.heard = Heard()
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
        payload = APPROVAL if kind is RequestKind.APPROVAL else more.pop("payload", {})
        message = Message(kind, "the secret words", payload=payload, conversation_id=more.pop("conversation_id", None))
        sent = await self.messenger.send(speaker, message, from_inbox=of[0], to_inbox=of[1], **more)
        return sent.request_id

    async def sent_by(self, agent: Agent, name: str, kind: RequestKind = RequestKind.QUESTION) -> uuid.UUID:
        """something Ann's agent sent to an inbox it was let in to."""
        inbox = await self.world.inbox(name)
        await self.world.directory.let_in(
            self.world.bob, who=self.world.ann_space.space_id, on=inbox.inbox_id, role=MessageRole.SENDER
        )
        return await self.send(speaker_of(agent), agent.inbox_id, inbox, kind)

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


def speaker_of(agent: Agent, acts_for: uuid.UUID | None = None) -> Speaker:
    return Speaker(agent.customer_id, user_id=acts_for, agent_id=agent.agent_id)


async def refused(act: Any) -> str:
    """the code an act is refused with."""
    with pytest.raises(RequestRefused) as caught:
        await act
    return caught.value.code
