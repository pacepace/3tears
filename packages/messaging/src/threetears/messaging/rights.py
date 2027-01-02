"""who may send, take, answer and approve: the rules of ``docs/agent-messaging-design.md``, section 6.2, and nowhere else.

Every answer is ``agent-acl``'s ``evaluate_decision`` on an inbox's namespace, asked each time.

- **A personal agent and its owner must both hold a right.** The owner is read from the directory, so a caller that leaves
  them out, or names somebody else, changes nothing. A system agent is checked alone, or with the person it acts for.
- **Approving is for people.** No agent holds it, whatever it was granted.
- **What cannot be read is not a no.** It is raised as :class:`~threetears.messaging.model.RightsUnknown`, so a send is
  refused as "try again" and no agent loses a message it has.

:class:`MessageRights` is also what the request broker asks: who works an inbox (``Inboxes``) and who may answer under an
address (``AddressResolver``).
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

import asyncpg

from threetears.agent.acl import (
    AclCache,
    EvaluationContext,
    MemberType,
    ScopeType,
    evaluate_decision,
)
from threetears.agent.acl.evaluator import read_group_grants
from threetears.conversations.requests import Address, AddressKind, AddressResolver, ConversationRequest, Inboxes
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.exceptions import DataLayerUnavailableError, GenerationUnavailableError
from threetears.core.keyed import read_by

from threetears.messaging.directory import DirectoryTables
from threetears.messaging.model import Agent, Inbox, Limits, RightsUnknown, Speaker
from threetears.messaging.permissions import MessageAction, named_id, stored_name
from threetears.messaging.rows import again, change_row, conversation_row

__all__ = ["ACTS_FOR", "MessageRights", "inbox_address", "wakes_left"]

#: where a request's payload says which person a system agent acted for, and the run it is counted in and its number there.
#: Only the service writes it
ACTS_FOR: Final[str] = "messaging"

#: what reading the directory or the grants fails with when they cannot be reached
_UNREADABLE: Final = (
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    DataLayerUnavailableError,
    GenerationUnavailableError,
    OSError,
    TimeoutError,
)


def inbox_address(inbox: Inbox, action: MessageAction = MessageAction.WORK) -> Address:
    """an inbox as a request is addressed to it.

    :param inbox: the inbox
    :ptype inbox: Inbox
    :param action: what whoever it reaches must hold: working it, or approving for it
    :ptype action: MessageAction
    :return: the address
    :rtype: Address
    """
    return Address.right(action, stored_name(inbox.space_id, inbox.inbox_id))


@contextmanager
def _reading() -> Generator[None]:
    """turn a failure to read into :class:`~threetears.messaging.model.RightsUnknown`.

    :return: nothing
    :rtype: Generator[None]
    :raises RightsUnknown: when the block could not read
    """
    try:
        yield
    except _UNREADABLE as exc:
        raise RightsUnknown("who may do what could not be read") from exc


class MessageRights(Inboxes, AddressResolver):
    """who may do what with an inbox, as the grants say now, and what is held back.

    :ivar tables: the directory's collections
    :ivar limits: what messages and agents are held to
    :ivar clock: the time source
    """

    def __init__(
        self,
        tables: DirectoryTables,
        cache: AclCache,
        *,
        limits: Limits = Limits(),  # noqa: B008 - frozen
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """decide over one database's directory.

        :param tables: the directory's collections
        :ptype tables: DirectoryTables
        :param cache: the service's access cache, the one its directory was given
        :ptype cache: AclCache
        :param limits: what messages and agents are held to
        :ptype limits: Limits
        :param clock: the time source
        :ptype clock: Callable[[], datetime]
        """
        self.tables = tables
        self.limits = limits
        self.clock = clock
        self._cache = cache

    # ---- the rules

    async def holds(self, speaker: Speaker, action: MessageAction, inbox: Inbox) -> bool:
        """whether somebody holds a right on an inbox: both an agent and its person, where it has one.

        :param speaker: who
        :ptype speaker: Speaker
        :param action: the right
        :ptype action: MessageAction
        :param inbox: the inbox
        :ptype inbox: Inbox
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        user_id = speaker.user_id
        with _reading():
            if speaker.agent_id is not None:
                row = await self.tables.agents.get((speaker.customer_id, speaker.agent_id))
                agent = None if row is None else Agent.from_row(row.to_dict())
                if agent is None or agent.removed or action is MessageAction.APPROVE:
                    return False
                user_id = agent.owner_user_id or user_id
            return await evaluate_decision(
                EvaluationContext(namespace=inbox.namespace, action=action, user_id=user_id, agent_id=speaker.agent_id),
                cache=self._cache,
            )

    async def may_reach(self, sender: Speaker, to: Inbox, action: MessageAction) -> bool:
        """whether a sender may reach an inbox. The only place that compares two customers: nobody reaches another's yet.

        :param sender: who sends
        :ptype sender: Speaker
        :param to: the inbox sent to
        :ptype to: Inbox
        :param action: sending to it, or asking it for an approval
        :ptype action: MessageAction
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        return sender.customer_id == to.customer_id and await self.holds(sender, action, to)

    # ---- the directory, as the rules read it

    async def inbox(self, customer_id: UUID, inbox_id: UUID) -> Inbox | None:
        """an inbox of a customer.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :return: the inbox, or ``None``
        :rtype: Inbox | None
        :raises RightsUnknown: when it cannot be read
        """
        with _reading():
            row = await self.tables.inboxes.get((customer_id, inbox_id))
        return None if row is None else Inbox.from_row(row.to_dict())

    async def _addressed(self, customer_id: UUID, address: Address) -> Inbox | None:
        """the inbox an address names.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param address: the address
        :ptype address: Address
        :return: the inbox, or ``None``
        :rtype: Inbox | None
        """
        inbox_id = named_id(address.namespace) if address.kind is AddressKind.RIGHT else None
        inbox = None if inbox_id is None else await self.inbox(customer_id, inbox_id)
        return inbox if inbox is not None and inbox.namespace.name == address.namespace else None

    async def answers_for(self, speaker: Speaker, address: Address) -> bool:
        """whether somebody may answer what was sent to an address: who works the inbox, or approves for it.

        :param speaker: who
        :ptype speaker: Speaker
        :param address: one of a request's addresses
        :ptype address: Address
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        if address.kind is not AddressKind.RIGHT:
            return speaker.address == address
        inbox = await self._addressed(speaker.customer_id, address)
        if inbox is None or address.action not in (MessageAction.WORK, MessageAction.APPROVE):
            return False
        return await self.holds(speaker, MessageAction(address.action), inbox)

    # ---- what the request broker asks

    async def expand(self, customer_id: UUID, address: Address) -> tuple[Address, ...]:
        """who an address reaches: itself, as one shared copy. Nothing lists who holds a right.

        :param customer_id: the customer (unused)
        :ptype customer_id: UUID
        :param address: the address
        :ptype address: Address
        :return: the address
        :rtype: tuple[Address, ...]
        """
        return (address,)

    async def fills(self, customer_id: UUID, address: Address, answerer: Address) -> bool:
        """whether somebody may answer under an address.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param address: one of a request's addresses
        :ptype address: Address
        :param answerer: who
        :ptype answerer: Address
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        return await self.answers_for(_speaker(customer_id, answerer), address)

    def names_inbox(self, address: Address) -> bool:
        """whether an address is an inbox, each message of it taken by one agent. An approval's address is not.

        :param address: any address
        :ptype address: Address
        :return: whether
        :rtype: bool
        """
        return (
            address.kind is AddressKind.RIGHT
            and address.action == MessageAction.WORK
            and named_id(address.namespace) is not None
        )

    async def worked_by(self, customer_id: UUID, agent: Address) -> Sequence[Address]:
        """the inboxes an agent is a worker of and may take from now.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param agent: the agent
        :ptype agent: Address
        :return: their addresses
        :rtype: Sequence[Address]
        :raises RightsUnknown: when it cannot be read
        """
        with _reading():
            memberships = await self._cache.membership_loader.load_for_agent(agent.id)
            held = await read_group_grants(tuple({one.group_id for one in memberships}), self._cache)
        # a workers' group holds its grant on its inbox's own namespace
        granted = {
            (grant.scope_namespace_id, group_id)
            for group_id, entry in held.items()
            for grant in entry.assignments
            if grant.scope_type == ScopeType.NAMESPACE and grant.scope_namespace_id is not None
        }
        speaker = _speaker(customer_id, agent)
        found: list[Address] = []
        for inbox_id, group_id in sorted(granted):
            inbox = await self.inbox(customer_id, inbox_id)
            if inbox is None or inbox.workers_group_id != group_id or inbox.retired:
                continue
            if not await self.holds(speaker, MessageAction.WORK, inbox):
                continue
            if not inbox.one_agent or await self._seated(inbox, agent):
                found.append(inbox_address(inbox))
        return found

    async def _seated(self, inbox: Inbox, agent: Address) -> bool:
        """whether an agent is the one that works an inbox only one works at a time. It is from now on when nobody is.

        Asked as an agent's stream looks for messages. Whoever lost the inbox this way may still answer what it has read.

        :param inbox: the inbox
        :ptype inbox: Inbox
        :param agent: an agent that may work it, connected now
        :ptype agent: Address
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        inboxes = self.tables.inboxes
        key = {"customer_id": inbox.customer_id, "inbox_id": inbox.inbox_id}

        async def once() -> bool:
            found = inboxes.coerced(await read_by(inboxes.required_l3_pool, "message_inboxes", by=key))
            row = next(iter(found), None)
            held_by = None if row is None else row["held_by"]
            if row is None or held_by == agent.id:
                return row is not None
            if held_by is not None:
                holder = Address.agent(held_by)
                works = await self.holds(_speaker(inbox.customer_id, holder), MessageAction.WORK, inbox)
                if works and not await self.is_gone(inbox.customer_id, holder):
                    return False
            async with inboxes.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                await change_row(conn, inboxes, row, held_by=agent.id)
            return True

        with _reading():
            return await again(once)

    async def agents_of(self, customer_id: UUID, inbox: Address) -> Sequence[Address]:
        """the agents that work an inbox now, connected or not.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :return: their addresses
        :rtype: Sequence[Address]
        :raises RightsUnknown: when it cannot be read
        """
        of = await self._addressed(customer_id, inbox)
        if of is None or of.retired:
            return []
        with _reading():
            members = await self.tables.members.members_of_groups([of.workers_group_id])
        agents = sorted({one.member_id for one in members if one.member_type == MemberType.AGENT})
        return [
            Address.agent(agent_id)
            for agent_id in agents
            if await self.holds(Speaker(customer_id, agent_id=agent_id), MessageAction.WORK, of)
        ]

    async def may_work(self, customer_id: UUID, inbox: Address, agent: Address) -> bool:
        """whether an agent may take an inbox's messages and answer them now.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param agent: the agent
        :ptype agent: Address
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        return await self.fills(customer_id, inbox, agent)

    async def may_send(self, request: ConversationRequest, inbox: Address) -> bool:
        """whether who sent a waiting message could send it now: they work the inbox it is from and may reach this one.

        :param request: the message
        :ptype request: ConversationRequest
        :param inbox: the inbox it waits in
        :ptype inbox: Address
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        return await self._may_still(request, inbox, MessageAction.SEND)

    async def may_still_ask(self, request: ConversationRequest) -> bool:
        """whether who asked for an approval could ask for it now. Asked as it is given: a yes to somebody shut out is none.

        :param request: the approval
        :ptype request: ConversationRequest
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        return await self._may_still(request, request.to[0], MessageAction.ASK_APPROVAL)

    async def _may_still(self, request: ConversationRequest, inbox: Address, action: MessageAction) -> bool:
        """whether who sent something could send it now.

        :param request: what they sent
        :ptype request: ConversationRequest
        :param inbox: the inbox it went to
        :ptype inbox: Address
        :param action: sending to it, or asking it for an approval
        :ptype action: MessageAction
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        sender = _speaker(request.customer_id, request.asker)
        acts_for = (request.payload.get(ACTS_FOR) or {}).get("for")
        if acts_for is not None:
            sender = Speaker(request.customer_id, Address.parse(acts_for).id, sender.agent_id)
        to = await self._addressed(request.customer_id, inbox)
        return (
            to is not None
            and request.asker_inbox is not None
            and await self.answers_for(sender, request.asker_inbox)
            and await self.may_reach(sender, to, action)
        )

    async def holds_back(self, request: ConversationRequest, reader: Address) -> str | None:
        """why a waiting message is not given to somebody now. It waits in its place, and nothing of it is lost.

        :param request: the message, or a notice
        :ptype request: ConversationRequest
        :param reader: who would get it
        :ptype reader: Address
        :return: ``agent_paused``, ``wake_limit`` (the reader was woken as often as it may be today), ``conversation_paused``,
            ``sender_paused``, ``inbox_paused``, ``held`` (its run was); ``None`` when it may go
        :rtype: str | None
        :raises RightsUnknown: when it cannot be read
        """
        customer_id, of = request.customer_id, request.conversation_id
        with _reading():
            agent = await self._agent_row(customer_id, reader)
            if agent is not None and agent["paused_by"] is not None:
                return "agent_paused"
            if agent is not None and request.wakes and wakes_left(agent, self.limits, self.clock()) <= 0:
                return "wake_limit"
            row = None if of is None else await conversation_row(self.tables.conversations, customer_id, of)
            if row is not None and row["paused_by"] is not None:
                return "conversation_paused"
            if request.notice is not None:
                return None
            asker = await self._agent_row(customer_id, request.asker)
            if asker is not None and asker["paused_by"] is not None:
                return "sender_paused"
            for address in request.to:
                inbox = await self._addressed(customer_id, address)
                if inbox is not None and inbox.paused:
                    return "inbox_paused"
            counted = request.payload.get(ACTS_FOR) or {}
            if "run" in counted:
                run = UUID(counted["run"])
                if row is None or run != of:
                    row = await conversation_row(self.tables.conversations, customer_id, run)
                if row is not None and counted["number"] > row["allowed"]:
                    return "held"
        return None

    async def _agent_row(self, customer_id: UUID, who: Address) -> Mapping[str, Any] | None:
        """an agent's row.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param who: an address
        :ptype who: Address
        :return: the row, or ``None`` for who is no agent
        :rtype: Mapping[str, Any] | None
        """
        row = await self.tables.agents.get((customer_id, who.id)) if who.is_agent else None
        return None if row is None else row.to_dict()

    async def in_charge_of(self, inbox: Inbox) -> list[Address]:
        """the people who are told when something in an inbox needs a person: whoever's space it is in, and the
        administrators for ``system``. For a space whose people are gone it is the administrators who took it over, or all
        of them while none has.

        :param inbox: the inbox
        :ptype inbox: Inbox
        :return: their addresses
        :rtype: list[Address]
        :raises RightsUnknown: when it cannot be read
        """
        customer_id = inbox.customer_id
        with _reading():
            people = await self._managers_of(customer_id, inbox.space_id)
            customer = None if people else await self.tables.customers.get(customer_id)
            if customer is not None:
                administrators = await self._managers_of(customer_id, customer.to_dict()["system_space_id"])
                took_over = {
                    one
                    for one in administrators
                    if await self.holds(Speaker(customer_id, one), MessageAction.MANAGE, inbox)
                }
                people = took_over or administrators
        return sorted((Address.user(person) for person in people), key=str)

    async def _managers_of(self, customer_id: UUID, space_id: UUID) -> set[UUID]:
        """the people in charge of a space.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param space_id: the space
        :ptype space_id: UUID
        :return: the people
        :rtype: set[UUID]
        """
        space = await self.tables.spaces.get((customer_id, space_id))
        if space is None:
            return set()
        members = await self.tables.members.members_of_groups([space.to_dict()["managers_group_id"]])
        return {one.member_id for one in members if one.member_type == MemberType.USER}

    async def in_charge_of_agent(self, customer_id: UUID, agent_id: UUID) -> list[Address]:
        """who is told when an agent needs a person: its owner, or the administrators for a system agent.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param agent_id: the agent
        :ptype agent_id: UUID
        :return: their addresses
        :rtype: list[Address]
        :raises RightsUnknown: when it cannot be read
        """
        with _reading():
            row = await self._agent_row(customer_id, Address.agent(agent_id))
        if row is None:
            return []
        if row["owner_user_id"] is not None:
            return [Address.user(row["owner_user_id"])]
        inbox = await self.inbox(customer_id, row["inbox_id"])
        return [] if inbox is None else await self.in_charge_of(inbox)

    async def is_gone(self, customer_id: UUID, agent: Address) -> bool:
        """whether no session is the agent now: its claim ran out, or it never had one.

        Read from the database each time: a stored copy that is behind would take messages from an agent that is there.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param agent: the agent
        :ptype agent: Address
        :return: whether
        :rtype: bool
        :raises RightsUnknown: when it cannot be read
        """
        claims = self.tables.claims
        with _reading():
            rows = claims.coerced(
                await read_by(
                    claims.required_l3_pool, "message_claims", by={"customer_id": customer_id, "agent_id": agent.id}
                )
            )
        return all(row["expires_at"] <= self.clock() for row in rows)


def wakes_left(agent: Mapping[str, Any], limits: Limits, now: datetime) -> int:
    """how often an agent may still be woken today, by UTC.

    :param agent: its row
    :ptype agent: Mapping[str, Any]
    :param limits: the limits
    :ptype limits: Limits
    :param now: now
    :ptype now: datetime
    :return: how often
    :rtype: int
    """
    today = agent["wakes_day"] == now.date().isoformat()
    return limits.wakes - (int(agent["wakes"]) if today else 0)


def _speaker(customer_id: UUID, address: Address) -> Speaker:
    """a person's or an agent's address as a speaker.

    :param customer_id: the customer
    :ptype customer_id: UUID
    :param address: the address
    :ptype address: Address
    :return: the speaker
    :rtype: Speaker
    """
    return Speaker(customer_id, agent_id=address.id) if address.is_agent else Speaker(customer_id, address.id)
