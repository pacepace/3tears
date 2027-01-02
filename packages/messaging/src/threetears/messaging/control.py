"""what people in charge do about conversations, inboxes and agents: pause, let go on, stop, retire, hand on.

None of it needs the words of a message, so it will work the same when messages are encrypted.

- **Paused is waiting.** What would be given out stays where it is, in order, until it goes on. A pause outlives a restart.
- **Stopped is over.** A question is settled ``stopped``, what nobody had read is never given out, and the agents in it are
  told once. A service shutting down stops nothing.
- A conversation is for whoever works one of its inboxes, as its managers do, and for the customer's administrators, who see
  everything anyway. An inbox is for its managers, an agent for its owner or an administrator.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import UUID

from threetears.conversations.requests import (
    Address,
    AuditSink,
    Delivery,
    RequestRefused,
    RequestStatus,
    StaleRequestError,
)

from threetears.messaging.audit import Act, Recording, audited
from threetears.messaging.conversations import no_such_conversation
from threetears.messaging.directory import MessageDirectory
from threetears.messaging.messenger import Messenger
from threetears.messaging.model import Agent, Inbox, Person, Speaker
from threetears.messaging.permissions import MessageAction, named_id
from threetears.messaging.rights import inbox_address

__all__ = ["MessageControl"]


class MessageControl:
    """the actions of people in charge. See the module."""

    def __init__(self, messenger: Messenger, directory: MessageDirectory, *, audit: AuditSink | None = None) -> None:
        """act through a messenger and a directory on the same database.

        :param messenger: the messenger
        :ptype messenger: Messenger
        :param directory: the directory, which records its own commands
        :ptype directory: MessageDirectory
        :param audit: where the rest is recorded, done or refused; ``None`` for nowhere
        :ptype audit: AuditSink | None
        """
        self._messenger = messenger
        self._directory = directory
        self._audit = audit

    # ---- a conversation

    async def set_conversation_paused(self, caller: Person, conversation_id: UUID, paused: bool) -> None:
        """give out nothing of a conversation for now, or go on.

        :param caller: who says so
        :ptype caller: Person
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param paused: whether it is paused
        :ptype paused: bool
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``no_such_conversation``: also for one they are not in
        """
        about = {"conversation_id": conversation_id, "to": paused}
        async with self._done("set_conversation_paused", caller, **about) as recording:
            await self._theirs(caller, conversation_id)
            to = {"paused_by": caller.user_id if paused else None}
            await self._messenger.conversations.change(
                caller.customer_id, conversation_id, lambda _row: to, recording=recording
            )
            if not paused:
                await self._messenger.look_again(caller.customer_id, conversation_id)

    async def let_go_on(self, caller: Person, conversation_id: UUID) -> None:
        """let the messages a conversation's run holds go on, in order, and as many again after them.

        :param caller: who says so
        :ptype caller: Person
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``no_such_conversation``: also for one they are not in
        """
        async with self._done("let_go_on", caller, conversation_id=conversation_id) as recording:
            await self._theirs(caller, conversation_id)
            await self._messenger.conversations.let_go_on(caller.customer_id, conversation_id, recording=recording)
            await self._messenger.look_again(caller.customer_id, conversation_id)

    async def stop_conversation(self, caller: Person, conversation_id: UUID, *, why: str) -> None:
        """end a conversation now, whoever is in it, and everything in it that waits. It is never run again.

        :param caller: who stops it
        :ptype caller: Person
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param why: why, for the agents in it
        :ptype why: str
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``no_such_conversation``: also for one they are not in
        """
        async with self._done("stop_conversation", caller, conversation_id=conversation_id) as recording:
            await self._theirs(caller, conversation_id)
            await self._messenger.end_conversation(
                caller.customer_id,
                conversation_id,
                by=Address.user(caller.user_id),
                why=why,
                everything=True,
                recording=recording,
            )

    # ---- an inbox

    async def set_inbox_paused(self, caller: Person, inbox_id: UUID, paused: bool) -> Inbox:
        """give out nothing of an inbox for now, or go on.

        :param caller: who says so, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param paused: whether it is paused
        :ptype paused: bool
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not
        """
        inbox = await self._directory.set_inbox_paused(caller, inbox_id, paused)
        if not paused:
            await self._messenger.broker.nudge(caller.customer_id, inbox_address(inbox))
        return inbox

    async def retire_inbox(self, caller: Person, inbox_id: UUID) -> Inbox:
        """end an inbox for good, and everything open in it or asked from it. Whoever sent it is told. Safe to ask for again.

        :param caller: who retires it, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not
        """
        inbox = await self._directory.set_retired(caller, inbox_id)  # first, so that nothing new comes meanwhile
        broker, customer_id, by = self._messenger.broker, caller.customer_id, Address.user(caller.user_id)
        why = f"{inbox.name} was retired"
        for request in await broker.addressed_to(customer_id, None, (RequestStatus.PENDING,)):
            of = {named_id(one.namespace) for one in (*request.to, *filter(None, (request.asker_inbox,)))}
            if inbox_id in of:
                await broker.stop(customer_id, request.request_id, by=by, why=why)
        while waiting := await broker.undelivered(customer_id, inbox_address(inbox)):
            for row in waiting:
                left = await broker.get(customer_id, row.request_id)
                await broker.stop(customer_id, row.request_id, by=by, why=why, tell=left is None or left.notice is None)
        return inbox

    async def hand_on(self, caller: Person, request_id: UUID, *, to_agent: UUID) -> Delivery:
        """give a question an agent has, and the rest of its conversation, to another agent that works the inbox.

        :param caller: who hands it on, in charge of the inbox
        :ptype caller: Person
        :param request_id: the question
        :ptype request_id: UUID
        :param to_agent: the agent that is to have it
        :ptype to_agent: UUID
        :return: its copy
        :rtype: Delivery
        :raises RequestRefused: ``not_found`` (also when they are not in charge of its inbox), ``one_agent_inbox`` (the next
            agent takes over by itself), ``not_taken``, ``not_pending``, ``not_an_addressee``, ``try_again``
        """
        async with self._done("hand_on", caller, request_id=request_id, agent_id=to_agent):
            broker, rights = self._messenger.broker, self._messenger.rights
            request = await broker.get(caller.customer_id, request_id)
            address = None if request is None else next(filter(rights.names_inbox, request.to), None)
            inbox_id = None if address is None else named_id(address.namespace)
            inbox = None if inbox_id is None else await rights.inbox(caller.customer_id, inbox_id)
            me = Speaker(caller.customer_id, caller.user_id)
            if address is None or inbox is None or not await rights.holds(me, MessageAction.MANAGE, inbox):
                raise RequestRefused("not_found", "there is no such question, or you are not in charge of its inbox")
            if inbox.one_agent:
                raise RequestRefused("one_agent_inbox", "one agent works that inbox at a time: pause or stop that one")
            try:
                return await broker.hand_on(
                    caller.customer_id, request_id, inbox=address, to=Address.agent(to_agent), by=me.address
                )
            except StaleRequestError as moved:
                raise RequestRefused("try_again", "the question moved just now: try again") from moved

    # ---- an agent

    async def set_agent_paused(self, caller: Person, agent_id: UUID, paused: bool) -> Agent:
        """give an agent nothing for now, and hold what it sends, or go on.

        :param caller: who says so: its owner, or an administrator
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param paused: whether it is paused
        :ptype paused: bool
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when they may not
        """
        agent = await self._directory.set_agent_paused(caller, agent_id, paused)
        if not paused:
            await self._look_again(agent)
        return agent

    async def allow_more_wakes(self, caller: Person, agent_id: UUID) -> Agent:
        """let an agent that was woken as often as it may be today be woken as often again.

        :param caller: who says so: its owner, or an administrator
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when they may not
        """
        agent = await self._directory.allow_more_wakes(caller, agent_id)
        await self._look_again(agent)
        return agent

    async def _look_again(self, agent: Agent) -> None:
        """have an agent look for messages now, and whoever it asked something. A plain message it sent goes at their next look.

        :param agent: the agent
        :ptype agent: Agent
        :return: nothing
        :rtype: None
        """
        broker, address = self._messenger.broker, Address.agent(agent.agent_id)
        asked = {to for request in await broker.asked_by(agent.customer_id, address) for to in request.to}
        for recipient in {address, *await broker.inboxes_of(agent.customer_id, address), *asked}:
            await broker.nudge(agent.customer_id, recipient)

    # ---- what they share

    def _done(self, name: str, caller: Person, **about: Any) -> AbstractAsyncContextManager[Recording]:
        """record the act the block does, or its refusal.

        :param name: the act
        :ptype name: str
        :param caller: who
        :ptype caller: Person
        :param about: the ids it is about
        :ptype about: Any
        :return: the act's event, while the block does it
        :rtype: AbstractAsyncContextManager[Recording]
        """
        return audited(self._audit, Act(name=name, customer_id=caller.customer_id, by_user=caller.user_id, **about))

    async def _theirs(self, caller: Person, conversation_id: UUID) -> None:
        """refuse a conversation somebody works no inbox of, unless they are an administrator.

        :param caller: who
        :ptype caller: Person
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``no_such_conversation``
        """
        rights, me = self._messenger.rights, Speaker(caller.customer_id, caller.user_id)
        row = await self._messenger.conversations.row(caller.customer_id, conversation_id)
        for inbox_id in () if row is None else row["parties"]:
            inbox = await rights.inbox(caller.customer_id, UUID(inbox_id))
            if inbox is not None and await rights.holds(me, MessageAction.WORK, inbox):
                return
        if row is None or not await self._directory.administers(caller):
            raise no_such_conversation()
