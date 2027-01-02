"""sending, answering and closing, each checked against who may (:mod:`threetears.messaging.rights`) and each refusal kept.

Messages are stored and delivered by ``threetears.conversations.requests``. This module decides what goes in: who it is from
and to, whether one agent takes it or each gets a copy, and that an approval is a person's to give.

An act is refused with a :class:`~threetears.conversations.requests.RequestRefused`, whose ``code`` a program can read. When
who may do what cannot be read the code is ``try_again``, and nothing was done.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import fields
from typing import Any, Self
from uuid import UUID

from threetears.conversations.requests import (
    Address,
    Answerer,
    AnswerResult,
    AuditSink,
    ConversationRequest,
    NewRequest,
    RequestBroker,
    RequestKind,
    RequestRefused,
    RequestStore,
    SessionVerifier,
)

from threetears.messaging.audit import Act, act_event
from threetears.messaging.model import Inbox, Message, RightsUnknown, Speaker
from threetears.messaging.permissions import MessageAction
from threetears.messaging.rights import ACTS_FOR, MessageRights, inbox_address

__all__ = ["Messenger"]


class Messenger:
    """sends, answers and closes messages between inboxes.

    :ivar broker: the request broker behind it, for the deliveries and the stream
    """

    def __init__(self, broker: RequestBroker, rights: MessageRights, *, audit: AuditSink | None = None) -> None:
        """send through a broker that asks ``rights``; :meth:`over` makes one.

        :param broker: the broker
        :ptype broker: RequestBroker
        :param rights: who may do what
        :ptype rights: MessageRights
        :param audit: where refusals are recorded, beside what the broker records; ``None`` for nowhere
        :ptype audit: AuditSink | None
        """
        self.broker = broker
        self._rights = rights
        self._audit = audit

    @classmethod
    def over(cls, store: RequestStore, rights: MessageRights, *, audit: AuditSink | None = None, **broker: Any) -> Self:
        """make one on a store.

        :param store: where messages are
        :ptype store: RequestStore
        :param rights: who may do what
        :ptype rights: MessageRights
        :param audit: where every message, answer, hand-over and refusal is recorded; ``None`` for nowhere
        :ptype audit: AuditSink | None
        :param broker: more of the broker's own settings: ``clock``, ``listeners``
        :ptype broker: Any
        :return: it
        :rtype: Self
        """
        made = RequestBroker(
            store=store,
            resolver=rights,
            inboxes=rights,
            # whoever built the speaker checked them, and this is never behind a door of its own
            verifier=SessionVerifier(),
            audit=audit,
            legacy_events=False,
            # a person reads the answer on the page
            stores_notices_for=lambda asker: asker.is_agent,
            **broker,
        )
        return cls(made, rights, audit=audit)

    async def send(
        self, speaker: Speaker, message: Message, *, from_inbox: UUID, to_inbox: UUID, topic: bool | None = None
    ) -> ConversationRequest:
        """send a message, a question or an approval from one inbox to another.

        :param speaker: who sends it
        :ptype speaker: Speaker
        :param message: what
        :ptype message: Message
        :param from_inbox: the inbox they speak as
        :ptype from_inbox: UUID
        :param to_inbox: the inbox it goes to
        :ptype to_inbox: UUID
        :param topic: a copy to each agent working it, or one copy for one of them; ``None`` for the inbox's own way.
            An approval is neither: it goes to the people who may give it
        :ptype topic: bool | None
        :return: it, as stored
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_your_inbox``, ``may_not_send`` (also when there is no such inbox),
            ``nobody_works_it``, ``try_again``, or the broker's own
        """
        approval = message.kind is RequestKind.APPROVAL
        action = MessageAction.ASK_APPROVAL if approval else MessageAction.SEND
        async with self._refusals(self._act("send", speaker, from_inbox=from_inbox, to_inbox=to_inbox)):
            source = await self._rights.inbox(speaker.customer_id, from_inbox)
            if source is None or not await self._rights.holds(speaker, MessageAction.WORK, source):
                raise RequestRefused(
                    "not_your_inbox",
                    f"there is no such inbox to send from, or you do not work it: that takes {MessageAction.WORK} on it,"
                    " which whoever is in charge of it gives",
                )
            target = await self._rights.inbox(speaker.customer_id, to_inbox)
            if target is None or not await self._rights.may_reach(speaker, target, action):
                raise RequestRefused(
                    "may_not_send",
                    f"there is no such inbox to send to, or you may not: that takes {action} on it, which whoever is in"
                    " charge of it gives",
                )
            to_each = not approval and (target.topic if topic is None else topic)
            if not approval:
                await self._somebody_works(target, speaker, to_each)
            said = {field.name: getattr(message, field.name) for field in fields(message)}
            payload = {key: value for key, value in message.payload.items() if key != ACTS_FOR}
            if speaker.agent_id is not None and speaker.user_id is not None:
                # asked again as it is handed over, when nobody is at the door to name the person
                payload[ACTS_FOR] = {"for": str(Address.user(speaker.user_id))}
            new = NewRequest(
                **{**said, "payload": payload},
                customer_id=speaker.customer_id,
                asker=speaker.address,
                asker_inbox=inbox_address(source),
                to=[inbox_address(target, MessageAction.APPROVE if approval else MessageAction.WORK)],
                to_each=to_each,
                allow_agent_approvers=False,
            )
            return await self.broker.record(new)

    async def _somebody_works(self, target: Inbox, speaker: Speaker, to_each: bool) -> None:
        """refuse a message nobody but its sender could ever take.

        :param target: the inbox it goes to
        :ptype target: Inbox
        :param speaker: who sends it
        :ptype speaker: Speaker
        :param to_each: whether each agent gets a copy: a person gets none
        :ptype to_each: bool
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``nobody_works_it``
        """
        agents = await self._rights.agents_of(target.customer_id, inbox_address(target))
        people = () if to_each else map(Address.user, target.people_added)
        if not {*agents, *people} - {speaker.address}:
            who = "no other agent works" if to_each else "nobody else works"
            raise RequestRefused("nobody_works_it", f"{who} that inbox, so the message would wait for ever")

    async def answer(
        self,
        speaker: Speaker,
        request_id: UUID,
        *,
        text: str | None = None,
        value: Any = None,
        decisions: Sequence[Mapping[str, Any]] | None = None,
        details: Mapping[str, Any] | None = None,
        handover: int | None = None,
    ) -> AnswerResult:
        """answer a question, or give or refuse an approval.

        :param speaker: who answers
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :param text: the words
        :ptype text: str | None
        :param value: the answer, where the question wants more than words
        :ptype value: Any
        :param decisions: an approval's decisions, one for each action
        :ptype decisions: Sequence[Mapping[str, Any]] | None
        :param details: fields of the answerer's own
        :ptype details: Mapping[str, Any] | None
        :param handover: the number the message came with; an agent must name it
        :ptype handover: int | None
        :return: what the answer did
        :rtype: AnswerResult
        :raises RequestRefused: ``not_found`` (also when it is not theirs to answer), ``try_again``, or the broker's own
        """
        async with self._refusals(self._act("answer", speaker, request_id=request_id)):
            await self._theirs(speaker, request_id)
            return await self.broker.answer(
                speaker.customer_id,
                request_id,
                Answerer(address=speaker.address, proved_by="session"),
                text=text,
                value=value,
                decisions=decisions,
                details=details,
                handover=handover,
            )

    async def close(
        self, speaker: Speaker, request_id: UUID, *, note: str, handover: int | None = None
    ) -> ConversationRequest:
        """be done with a message: who sent it may, and who could answer it now.

        :param speaker: who closes it
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :param note: what was done about it
        :ptype note: str
        :param handover: the number the message came with; an agent that did not send it must name it
        :ptype handover: int | None
        :return: it, closed
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_found`` (also when it is not theirs to close), ``try_again``, or the broker's own
        """
        async with self._refusals(self._act("close", speaker, request_id=request_id)):
            await self._theirs(speaker, request_id, asker=True)
            return await self.broker.close(
                speaker.customer_id,
                request_id,
                Answerer(address=speaker.address, proved_by="session"),
                note=note,
                handover=handover,
            )

    async def _theirs(self, speaker: Speaker, request_id: UUID, *, asker: bool = False) -> None:
        """refuse what is not somebody's to act on exactly as what does not exist.

        The broker checks the agent, and its owner. Here the person a system agent acts for is checked too.

        :param speaker: who acts
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :param asker: whether who sent it may as well
        :ptype asker: bool
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``not_found``
        """
        request = await self.broker.get(speaker.customer_id, request_id)
        if request is not None:
            if asker and request.asker == speaker.address:
                return
            for address in request.to:
                if await self._rights.answers_for(speaker, address):
                    return
        raise RequestRefused(
            "not_found",
            f"there is no such message, or it is not yours: answering takes {MessageAction.WORK} on the inbox it came to,"
            f" and approving takes {MessageAction.APPROVE}, which whoever is in charge of the inbox gives",
        )

    @staticmethod
    def _act(name: str, speaker: Speaker, **about: Any) -> Act:
        """an act as the audit trail names it.

        :param name: the act
        :ptype name: str
        :param speaker: who
        :ptype speaker: Speaker
        :param about: the ids it is about, by :class:`~threetears.messaging.audit.Act`'s fields
        :ptype about: Any
        :return: it
        :rtype: Act
        """
        return Act(
            name=name, customer_id=speaker.customer_id, by_user=speaker.user_id, by_agent=speaker.agent_id, **about
        )

    @asynccontextmanager
    async def _refusals(self, act: Act) -> AsyncGenerator[None]:
        """audit the refusal the block ends in, and make one of rights that could not be read.

        :param act: what was asked for
        :ptype act: Act
        :return: nothing
        :rtype: AsyncGenerator[None]
        :raises RequestRefused: the block's own, or ``try_again``
        """
        try:
            try:
                yield
            except RightsUnknown as unknown:
                raise RequestRefused(
                    "try_again", "who may do this could not be read just now, so nothing was done: try again"
                ) from unknown
        except RequestRefused as refused:
            if self._audit is not None:
                await self._audit.emit(act_event(act, refusal=refused.code))
            raise
