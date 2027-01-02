"""what somebody may read: the inboxes they can do something with, an inbox's messages, and one message.

An inbox the caller can do nothing with is never listed, and asking for it by id is answered as for one that does not exist. Only
an administrator sees every one.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from threetears.agent.acl import MemberType
from threetears.conversations.requests import (
    Address,
    ConversationRequest,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestKind,
    RequestStatus,
)
from threetears.core.keyed import AnyOf, Fragment, KeyPage, Sort, keyset_page, read_by

from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.model import Agent, Inbox, Person, Speaker
from threetears.messaging.permissions import MessageAction, named_id
from threetears.messaging.rights import MessageRights, inbox_address
from threetears.messaging.service.names import Names
from threetears.messaging.service.refusals import CallRefused

__all__ = ["Reading", "Which", "described_inbox"]

#: how many of a customer's inboxes one page looks at, and how many messages one holds
_INBOXES: Final[int] = 100
_MESSAGES: Final[int] = 50


class Which(StrEnum):
    """which of an inbox's messages.

    :cvar WAITING: nobody has them yet
    :cvar TAKEN: an agent has them and has not read them
    :cvar READ: read, newest first
    :cvar APPROVALS: approvals still to be given, newest first
    """

    WAITING = "waiting"
    TAKEN = "taken"
    READ = "read"
    APPROVALS = "approvals"


#: what a list is made of: how far each message is, whose words are then read by its id
_COLUMNS: Final[tuple[str, ...]] = ("request_id", "taken_by", "handover", "date_created", "date_sent", "date_read")


class Reading:
    """what one service's people and agents may read."""

    def __init__(
        self,
        tables: DirectoryTables,
        rights: MessageRights,
        broker: RequestBroker,
        deliveries: RequestDeliveriesCollection,
        names: Names,
        directory: MessageDirectory,
    ) -> None:
        """read for one service.

        :param tables: the directory's collections
        :ptype tables: DirectoryTables
        :param rights: who may do what
        :ptype rights: MessageRights
        :param broker: the messages
        :ptype broker: RequestBroker
        :param deliveries: their copies
        :ptype deliveries: RequestDeliveriesCollection
        :param names: readable names
        :ptype names: Names
        :param directory: who administers
        :ptype directory: MessageDirectory
        """
        self._tables = tables
        self._rights = rights
        self._broker = broker
        self._deliveries = deliveries
        self._names = names
        self._directory = directory

    async def administers(self, who: Speaker) -> bool:
        """whether somebody is an administrator, who sees everything of their customer. An agent is none.

        :param who: who
        :ptype who: Speaker
        :return: whether
        :rtype: bool
        """
        if who.agent_id is not None or who.user_id is None:
            return False
        return await self._directory.administers(Person(who.customer_id, who.user_id))

    async def _may(self, who: Speaker, inbox: Inbox) -> list[str]:
        """everything somebody may do with an inbox.

        :param who: who
        :ptype who: Speaker
        :param inbox: the inbox
        :ptype inbox: Inbox
        :return: the actions, as their words: ``work``, ``send``
        :rtype: list[str]
        """
        reaches = {MessageAction.SEND, MessageAction.ASK_APPROVAL}
        return [
            action.removeprefix("message.")
            for action in MessageAction
            if await (
                self._rights.may_reach(who, inbox, action)
                if action in reaches
                else self._rights.holds(who, action, inbox)
            )
        ]

    async def inboxes(
        self, who: Speaker, may: str | None, cursor: str | None, *, paused: bool = False
    ) -> dict[str, Any]:
        """a page of the inboxes somebody can do something with, each with what. An administrator is shown every one.

        :param who: who
        :ptype who: Speaker
        :param may: only those they may do this with (``work``: their own; ``send``: whom they may contact)
        :ptype may: str | None
        :param cursor: where the last page ended
        :ptype cursor: str | None
        :param paused: only those somebody paused
        :ptype paused: bool
        :return: the page. One with nothing in it may have another after it
        :rtype: dict[str, Any]
        """
        inboxes, administers = self._tables.inboxes, await self.administers(who)
        page = await keyset_page(
            inboxes.required_l3_pool,
            "message_inboxes",
            columns=None,
            by={"customer_id": who.customer_id},
            order=[Sort("inbox_id", cast="uuid")],
            limit=_INBOXES,
            cursor=cursor,
        )
        may_do = []
        for row in inboxes.coerced(page.rows):
            inbox = Inbox.from_row(row)
            if paused and not inbox.paused:
                continue
            allowed = await self._may(who, inbox)
            if may in allowed or (may is None and (allowed or administers)):
                may_do.append((inbox, row["paused_by"], allowed))
        states = await self._states(who.customer_id, [inbox for inbox, _, _ in may_do])
        found = []
        for inbox, paused_by, allowed in may_do:
            by = None if paused_by is None else Address.user(paused_by)
            found.append(
                described_inbox(inbox)
                | {
                    "paused_by": None if by is None else f"{by}",
                    "paused_by_name": None if by is None else await self._names.of(who.customer_id, by),
                    "you_may": allowed,
                    "state": states[inbox.inbox_id],
                }
            )
        return {"inboxes": found, "next": page.next_cursor}

    async def _states(self, customer_id: UUID, inboxes: list[Inbox]) -> dict[UUID, str]:
        """what whoever works each inbox is doing. Of several agents, the one that would read a message soonest.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param inboxes: the inboxes
        :ptype inboxes: list[Inbox]
        :return: the word for each, by its id: as :meth:`doing` has it, or ``person`` where no agent works it
        :rtype: dict[UUID, str]
        """
        members = await self._tables.members.members_of_groups([inbox.workers_group_id for inbox in inboxes])
        agents: dict[UUID, list[UUID]] = {}
        for one in members:
            if one.member_type == MemberType.AGENT:
                agents.setdefault(one.group_id, []).append(one.member_id)
        doing = await self.doing(customer_id, {each for those in agents.values() for each in those})
        return {
            inbox.inbox_id: min((doing[each] for each in agents.get(inbox.workers_group_id, ())), key=_soonest)
            if agents.get(inbox.workers_group_id)
            else "person"
            for inbox in inboxes
        }

    async def doing(self, customer_id: UUID, agents: Collection[UUID]) -> dict[UUID, str]:
        """what some agents are doing, as their connectors last said.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param agents: the agents
        :ptype agents: Collection[UUID]
        :return: each agent's word: what its connector calls it, ``connected`` when that says nothing, ``away`` when no session
            is it
        :rtype: dict[UUID, str]
        """
        if not agents:
            return {}
        claims, now = self._tables.claims, datetime.now(UTC)
        found = await read_by(
            claims.required_l3_pool,
            "message_claims",
            by={"customer_id": customer_id, "agent_id": AnyOf(sorted(agents), cast="uuid")},
        )
        said = {
            row["agent_id"]: str(row["session"].get("state") or "connected")
            for row in claims.coerced(found)
            if row["expires_at"] > now
        }
        return {agent_id: said.get(agent_id, "away") for agent_id in agents}

    async def known(self, who: Speaker, inbox_id: UUID) -> bool:
        """whether somebody may know that an inbox exists: they can do something with it.

        :param who: who
        :ptype who: Speaker
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :return: whether
        :rtype: bool
        """
        inbox = await self._rights.inbox(who.customer_id, inbox_id)
        return inbox is not None and bool(await self._may(who, inbox))

    async def messages(self, who: Speaker, inbox_id: UUID, which: Which, cursor: str | None) -> dict[str, Any]:
        """a page of an inbox's messages.

        :param who: who reads it: who works the inbox, or may read it
        :ptype who: Speaker
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param which: which of them
        :ptype which: Which
        :param cursor: where the last page ended
        :ptype cursor: str | None
        :return: the page. One with nothing in it may have another after it
        :rtype: dict[str, Any]
        :raises CallRefused: when they may not, or there is no such inbox
        """
        action = MessageAction.APPROVE if which is Which.APPROVALS else MessageAction.WORK
        inbox = await self._rights.inbox(who.customer_id, inbox_id)
        if inbox is None or not (
            await self._rights.holds(who, MessageAction.READ, inbox) or await self._rights.holds(who, action, inbox)
        ):
            raise CallRefused(
                "may_not_read",
                f"there is no such inbox, or you may not read it: that takes {MessageAction.READ} or {action} on it",
                403,
                "whoever is in charge of the inbox",
            )
        page = await self._page(who.customer_id, f"{inbox_address(inbox, action)}", which, cursor)
        found = []
        for row in page.rows:
            request = await self._broker.get(who.customer_id, row["request_id"])
            if request is None or (which is Which.APPROVALS and not _open(request)):
                continue
            taken_by = None if row["taken_by"] is None else Address.parse(row["taken_by"])
            found.append(
                await self.described(request)
                | {
                    "taken_by": None if taken_by is None else f"{taken_by}",
                    "taken_by_name": None if taken_by is None else await self._names.of(who.customer_id, taken_by),
                }
            )
        return {"messages": found, "next": page.next_cursor}

    async def _page(self, customer_id: UUID, recipient: str, which: Which, cursor: str | None) -> KeyPage:
        """a page of one list. Each is read by an index of its own, so a page costs a page whatever the inbox has had.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param recipient: the inbox's address
        :ptype recipient: str
        :param which: which list
        :ptype which: Which
        :param cursor: where the page before ended
        :ptype cursor: str | None
        :return: the page
        :rtype: KeyPage
        """
        pool = self._deliveries.required_l3_pool
        match which:
            case Which.WAITING:
                return await keyset_page(
                    pool,
                    "conversation_request_deliveries",
                    columns=_COLUMNS,
                    by={"customer_id": customer_id, "recipient": recipient},
                    where=[Fragment("t.\"status\" = 'pending'")],
                    order=[Sort("date_created", cast="timestamptz"), Sort("request_id", cast="uuid")],
                    limit=_MESSAGES,
                    cursor=cursor,
                )
            case Which.TAKEN:
                return await keyset_page(
                    pool,
                    "conversation_request_deliveries",
                    columns=_COLUMNS,
                    by={"customer_id": customer_id, "recipient": recipient},
                    where=[Fragment("t.\"taken_by\" IS NOT NULL AND t.\"status\" IN ('claimed', 'sent')")],
                    order=[Sort("date_created", cast="timestamptz"), Sort("request_id", cast="uuid")],
                    limit=_MESSAGES,
                    cursor=cursor,
                )
            case Which.READ:
                return await keyset_page(
                    pool,
                    "conversation_request_deliveries",
                    columns=_COLUMNS,
                    by={"customer_id": customer_id, "recipient": recipient, "status": "read"},
                    order=[
                        Sort("date_sent", descending=True, cast="timestamptz", nullable=True),
                        Sort("request_id", descending=True, cast="uuid"),
                    ],
                    limit=_MESSAGES,
                    cursor=cursor,
                )
            case Which.APPROVALS:
                return await keyset_page(
                    pool,
                    "conversation_request_deliveries",
                    columns=_COLUMNS,
                    by={"customer_id": customer_id, "recipient": recipient},
                    where=[Fragment("t.\"status\" = 'pending'")],
                    order=[
                        Sort("date_created", descending=True, cast="timestamptz"),
                        Sort("request_id", descending=True, cast="uuid"),
                    ],
                    limit=_MESSAGES,
                    cursor=cursor,
                )

    async def message(self, who: Speaker, message_id: UUID) -> dict[str, Any]:
        """one message and what came of it.

        :param who: who reads it: who sent it, who may answer it, who works or may read the inbox it is from or came to, and
            an administrator
        :ptype who: Speaker
        :param message_id: the message
        :ptype message_id: UUID
        :return: the message
        :rtype: dict[str, Any]
        :raises CallRefused: when they may not, or there is no such message
        """
        request = await self._broker.get(who.customer_id, message_id)
        if request is None or not (await self.may_see(who, request) or await self.administers(who)):
            raise CallRefused(
                "not_found",
                f"there is no such message, or it is not yours to read: that takes {MessageAction.READ} on the inbox it came to",
                404,
                "whoever is in charge of the inbox",
            )
        return await self.described(request)

    async def may_see(self, who: Speaker, request: ConversationRequest) -> bool:
        """whether somebody may read a message.

        :param who: who
        :ptype who: Speaker
        :param request: the message
        :ptype request: ConversationRequest
        :return: whether
        :rtype: bool
        """
        if request.asker == who.address:
            return True
        # who works an inbox sees what was sent from it, as what came to it
        for address in (*request.to, *filter(None, (request.asker_inbox,))):
            if await self._rights.answers_for(who, address):
                return True
            inbox_id = named_id(address.namespace)
            inbox = None if inbox_id is None else await self._rights.inbox(who.customer_id, inbox_id)
            if inbox is not None and await self._rights.holds(who, MessageAction.READ, inbox):
                return True
        return False

    async def agent(self, agent: Agent) -> dict[str, Any]:
        """an agent as callers are sent it.

        :param agent: the agent
        :ptype agent: Agent
        :return: the JSON
        :rtype: dict[str, Any]
        """
        owner = None if agent.owner_user_id is None else Address.user(agent.owner_user_id)
        return {
            "agent_id": f"{agent.agent_id}",
            "customer_id": f"{agent.customer_id}",
            "name": await self._names.of(agent.customer_id, Address.agent(agent.agent_id)),
            "inbox": f"{agent.inbox_id}",
            "owner": None if owner is None else f"{owner.id}",
            "owner_name": None if owner is None else await self._names.of(agent.customer_id, owner),
            "paused": agent.paused,
        }

    async def described(self, request: ConversationRequest) -> dict[str, Any]:
        """a message as its readers are sent it.

        :param request: the message
        :ptype request: ConversationRequest
        :return: the JSON
        :rtype: dict[str, Any]
        """
        customer_id = request.customer_id
        said = request.payload.get("request") or {}
        return {
            "message_id": f"{request.request_id}",
            "kind": request.kind,
            "status": request.status,
            "from": f"{request.asker}",
            "from_name": await self._names.of(customer_id, request.asker),
            "from_inbox": None if request.asker_inbox is None else f"{request.asker_inbox}",
            "from_inbox_name": None
            if request.asker_inbox is None
            else await self._names.of(customer_id, request.asker_inbox),
            "to": [f"{address}" for address in request.to],
            "to_names": [await self._names.of(customer_id, address) for address in request.to],
            "text": said.get("text"),
            "action_requests": request.payload.get("action_requests") or [],
            "answer_shape": None if request.kind is RequestKind.MESSAGE else request.answer_shape.to_json(),
            "conversation_id": None if request.conversation_id is None else f"{request.conversation_id}",
            "details": dict(request.details),
            "outcome": request.outcome,
            # a person or an agent, or the clock: ``system:timeout``
            "settled_by": request.settled_by,
            "settled_by_name": None
            if request.settled_by is None or request.settled_by.startswith("system:")
            else await self._names.of(customer_id, Address.parse(request.settled_by)),
            "sent_at": request.date_created.isoformat(),
            "wakes": request.wakes,
            "expires_at": None if request.expires_at is None else request.expires_at.isoformat(),
            "closed_by": None if request.closed_by is None else f"{request.closed_by}",
            "closed_by_name": None
            if request.closed_by is None
            else await self._names.of(customer_id, request.closed_by),
            "close_note": request.close_note,
            # when its words were taken away, long after it settled
            "words_removed_at": None if request.date_words_gone is None else request.date_words_gone.isoformat(),
        }


def _soonest(state: str) -> int:
    """how soon an agent reads a message, by what it is doing: a smaller number is sooner.

    :param state: the word for it
    :ptype state: str
    :return: the number
    :rtype: int
    """
    order = ("idle", "working", "connected")
    return order.index(state) if state in order else len(order) + (state == "away")


def described_inbox(inbox: Inbox) -> dict[str, Any]:
    """an inbox as callers are sent it.

    :param inbox: the inbox
    :ptype inbox: Inbox
    :return: the JSON
    :rtype: dict[str, Any]
    """
    return {
        "inbox": f"{inbox.inbox_id}",
        "name": inbox.name,
        "topic": inbox.topic,
        "one_agent": inbox.one_agent,
        "wake_on_request": inbox.wake_on_request,
        "paused": inbox.paused,
        "retired": inbox.retired,
    }


def _open(request: ConversationRequest) -> bool:
    """whether a message still waits for somebody.

    :param request: the message
    :ptype request: ConversationRequest
    :return: whether
    :rtype: bool
    """
    return request.status is RequestStatus.PENDING and request.closed_by is None
