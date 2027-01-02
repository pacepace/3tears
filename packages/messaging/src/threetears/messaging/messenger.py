"""sending, answering and closing, each checked against who may (:mod:`threetears.messaging.rights`) and each refusal kept,
and what becomes of a message after that.

Messages are stored and delivered by ``threetears.conversations.requests``. This module decides what goes in: who it is from
and to, whether one agent takes it or each gets a copy, and that an approval is a person's to give.

A question stays open until it is answered, closed, stopped, taken back or runs out. Short of that its connector says what
happens: it landed (:meth:`Messenger.landed`), the agent is at it (:meth:`Messenger.progress`), or the turn that had it
ended with no answer (:meth:`Messenger.turn_ended`). Whoever asked is told, in messages like any other, each saying whether
it wakes them.

An act is refused with a :class:`~threetears.conversations.requests.RequestRefused`, whose ``code`` a program can read. When
who may do what cannot be read the code is ``try_again``, and nothing was done.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import fields
from datetime import datetime
from typing import Any, Self
from uuid import UUID, uuid7

from threetears.conversations.requests import (
    Address,
    Answerer,
    AnswerResult,
    AuditSink,
    ConversationRequest,
    Delivery,
    DeliveryStatus,
    NewRequest,
    RequestBroker,
    RequestKind,
    RequestRefused,
    RequestStatus,
    RequestStore,
    SessionVerifier,
    TakenBack,
)
from threetears.core.collections.caller_transaction import CallerTransaction

from threetears.messaging.audit import Act, Recording, audited
from threetears.messaging.conversations import Cause, Conversations, Counted, no_such_conversation
from threetears.messaging.model import (
    Inbox,
    Message,
    OpenQuestion,
    Speaker,
    HowFar,
    Turn,
    TurnEnd,
    TurnOpener,
)
from threetears.messaging.permissions import MessageAction, named_id
from threetears.messaging.rights import ACTS_FOR, MessageRights, inbox_address, wakes_left
from threetears.messaging.rows import again, agent_row, change_row

__all__ = ["Messenger"]


class Messenger:
    """sends, answers and closes messages between inboxes.

    :ivar broker: the request broker behind it, for the deliveries and the stream
    :ivar conversations: the conversations it counts messages in
    :ivar rights: who may do what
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
        self.rights = rights
        self.conversations = Conversations(rights.tables, rights.limits, rights.clock)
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
            **{
                "clock": rights.clock,
                "max_handovers": rights.limits.hand_overs,
                "waiting_after": rights.limits.waiting,
                "stuck_after": rights.limits.stuck,
                **broker,
            },
        )
        return cls(made, rights, audit=audit)

    async def send(
        self,
        speaker: Speaker,
        message: Message,
        *,
        from_inbox: UUID,
        to_inbox: UUID,
        topic: bool | None = None,
        turn: Turn = Turn(),  # noqa: B008 - frozen
    ) -> ConversationRequest:
        """send a message, a question or an approval from one inbox to another.

        One with no conversation starts one, whose id is its own. It is stored even when its run is held: then it waits.
        Sent again with the same id and the same words, it is the one already there.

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
        :param turn: the turn an agent sends it in, as its connector saw it
        :ptype turn: Turn
        :return: it, as stored
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_your_inbox``, ``may_not_send`` (also when there is no such inbox),
            ``inbox_retired``, ``nobody_works_it``, ``no_such_conversation``, ``conversation_closed``, ``request_exists``
            (the same id, with other words), ``try_again``, or the broker's own
        """
        approval = message.kind is RequestKind.APPROVAL
        action = MessageAction.ASK_APPROVAL if approval else MessageAction.SEND
        async with self._asked(self._act("send", speaker, from_inbox=from_inbox, to_inbox=to_inbox)):
            source = await self.rights.inbox(speaker.customer_id, from_inbox)
            if source is None or not await self.rights.holds(speaker, MessageAction.WORK, source):
                raise RequestRefused(
                    "not_your_inbox",
                    f"there is no such inbox to send from, or you do not work it: that takes {MessageAction.WORK} on it,"
                    " which whoever is in charge of it gives",
                )
            target = await self.rights.inbox(speaker.customer_id, to_inbox)
            if target is None or not await self.rights.may_reach(speaker, target, action):
                raise RequestRefused(
                    "may_not_send",
                    f"there is no such inbox to send to, or you may not: that takes {action} on it, which whoever is in"
                    " charge of it gives",
                )
            if source.retired or target.retired:
                name = (source if source.retired else target).name
                raise RequestRefused("inbox_retired", f"{name} was retired: nothing is sent to it or from it any more")
            to_each = not approval and (target.topic if topic is None else topic)
            if not approval:
                await self._somebody_works(target, speaker, to_each)
            to = inbox_address(target, MessageAction.APPROVE if approval else MessageAction.WORK)
            if (had := await self._sent_before(speaker, message, to)) is not None:
                return had
            request_id = message.request_id or uuid7()
            counted = await self.conversations.sent(
                speaker.customer_id,
                message.conversation_id or request_id,
                speaker=speaker.address,
                from_inbox=from_inbox,
                to_inbox=to_inbox,
                words=message.text,
                cause=await self._cause(speaker, turn),
            )
            said = {field.name: getattr(message, field.name) for field in fields(message) if field.name != "wake"}
            payload = {key: value for key, value in message.payload.items() if key != ACTS_FOR}
            own: dict[str, Any] = {"run": f"{counted.run}", "number": counted.number}
            if speaker.agent_id is not None:
                own["opened_by"] = turn.opened_by.value
            if speaker.agent_id is not None and speaker.user_id is not None:
                # asked again as it is handed over, when nobody is at the door to name the person
                own["for"] = str(Address.user(speaker.user_id))
            payload[ACTS_FOR] = own
            said |= {"payload": payload, "request_id": request_id}
            if message.kind is not RequestKind.MESSAGE and message.expires_at is None:
                # a forgotten question ends too, by the one way a question runs out of time
                said["expires_at"] = self.rights.clock() + self.rights.limits.kept
            said["conversation_id"] = message.conversation_id or request_id
            # news for everybody is no part of an exchange, so it wakes them only when its sender asks for that
            wakes = (counted.both_write and not to_each) or (message.wake and target.wake_on_request)
            new = NewRequest(
                **said,
                wakes=wakes if message.kind is RequestKind.MESSAGE else None,
                customer_id=speaker.customer_id,
                asker=speaker.address,
                asker_inbox=inbox_address(source),
                to=[to],
                to_each=to_each,
                allow_agent_approvers=False,
            )
            try:
                sent = await self.broker.record(new)
            except RequestRefused as refused:
                # the same one at the same moment: its first reply was slow
                again_sent = await self._sent_before(speaker, message, to) if refused.code == "request_exists" else None
                if again_sent is None:
                    raise
                return again_sent
            if counted.let_go:
                await self.look_again(speaker.customer_id, counted.run)
            if counted.first_held:
                await self._tell_held(sent, counted, source, target)
            return sent

    async def _sent_before(self, speaker: Speaker, message: Message, to: Address) -> ConversationRequest | None:
        """the message already stored under the id a sender chose.

        :param speaker: who sends it
        :ptype speaker: Speaker
        :param message: what
        :ptype message: Message
        :param to: where to
        :ptype to: Address
        :return: it, or ``None`` when there is none
        :rtype: ConversationRequest | None
        :raises RequestRefused: ``request_exists`` when it is somebody else's, or says something else
        """
        had = None if message.request_id is None else await self.broker.get(speaker.customer_id, message.request_id)
        if had is None:
            return None
        said = (had.payload.get("request") or {}).get("text")
        same = (had.asker, had.kind, had.to, said) == (speaker.address, message.kind, (to,), message.text)
        if not same or message.conversation_id not in (None, had.conversation_id):
            raise RequestRefused("request_exists", "that id was used for another message: an id is used once")
        return had

    async def _cause(self, speaker: Speaker, turn: Turn) -> Cause:
        """what somebody sends something because of.

        :param speaker: who sends it
        :ptype speaker: Speaker
        :param turn: the turn an agent sends it in
        :ptype turn: Turn
        :return: the cause
        :rtype: Cause
        """
        if speaker.agent_id is None or turn.opened_by is TurnOpener.PERSON:
            return Cause(person=True)
        if turn.opened_by is not TurnOpener.MESSAGE or turn.request_id is None:
            return Cause()
        opener = await self.broker.get(speaker.customer_id, turn.request_id)
        had = None if opener is None else await self._copy_of(speaker, turn.request_id)
        if opener is None or had is None:  # not one it was given: nothing is known then
            return Cause()
        # the time it lay unread is a pause. the time the agent then worked on it is not
        if (had.date_read or self.rights.clock()) - opener.date_created > self.rights.limits.pause:
            return Cause()
        run = (opener.payload.get(ACTS_FOR) or {}).get("run")
        if run is None and opener.conversation_id is not None:
            row = await self.conversations.row(speaker.customer_id, opener.conversation_id)
            run = None if row is None else row["counts_in"]
        return Cause(run=None if run is None else UUID(f"{run}"))

    async def _copy_of(self, speaker: Speaker, request_id: UUID) -> Delivery | None:
        """the copy of a message that somebody has.

        :param speaker: who
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :return: the copy, or ``None``
        :rtype: Delivery | None
        """
        rows = await self.broker.deliveries(speaker.customer_id, request_id)
        return next((row for row in rows if row.reader == speaker.address), None)

    async def _tell_held(self, sent: ConversationRequest, counted: Counted, source: Inbox, target: Inbox) -> None:
        """tell the people in charge, and whoever sent it, that a run is held.

        :param sent: the first message held
        :ptype sent: ConversationRequest
        :param counted: how it was counted
        :ptype counted: Counted
        :param source: the inbox it is from
        :ptype source: Inbox
        :param target: the inbox it goes to
        :ptype target: Inbox
        :return: nothing
        :rtype: None
        """
        told = {sent.asker, *await self.rights.in_charge_of_agent(sent.customer_id, sent.asker.id)}
        for inbox in (source, target):
            told.update(await self.rights.in_charge_of(inbox))
        await self._tell_limit(sent, told, {"why": counted.held, "request_id": f"{sent.request_id}"})

    async def _tell_limit(self, of: ConversationRequest, told: Collection[Address], about: Mapping[str, Any]) -> None:
        """tell some that a limit was reached.

        :param of: the message it was reached with
        :ptype of: ConversationRequest
        :param told: who
        :ptype told: Collection[Address]
        :param about: which, and with what
        :ptype about: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        if of.conversation_id is not None:
            for who in sorted(told, key=str):
                await self.broker.tell_of_conversation(
                    of.customer_id, of.conversation_id, "held", to=who, by=of.asker, about=about
                )

    async def look_again(self, customer_id: UUID, conversation_id: UUID) -> None:
        """have the agents of a conversation's inboxes look for messages now, as some are no longer held back.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :return: nothing
        :rtype: None
        """
        row = await self.conversations.row(customer_id, conversation_id)
        for inbox_id in () if row is None else row["parties"]:
            inbox = await self.rights.inbox(customer_id, UUID(inbox_id))
            if inbox is not None:
                await self.broker.nudge(customer_id, inbox_address(inbox))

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
        agents = await self.rights.agents_of(target.customer_id, inbox_address(target))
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
        :raises RequestRefused: ``not_found`` (also when it is not theirs to answer), ``key_cannot_approve`` (an approval, and the
            person's key is not for those), ``asker_shut_out`` (an approval whose
            asker may ask no more, which ends it), ``try_again``, or the broker's own
        """
        async with self._asked(self._act("answer", speaker, request_id=request_id)):
            request = await self._theirs(speaker, request_id)
            if request.kind is RequestKind.APPROVAL and not speaker.approves:
                raise RequestRefused(
                    "key_cannot_approve",
                    "this machine's key answers no approvals, as an agent on it could use it. Answer on a machine that was signed"
                    " in to approve",
                )
            if (
                request.kind is RequestKind.APPROVAL
                and request.is_open
                and not await self.rights.may_still_ask(request)
            ):
                why = "whoever asked may no longer ask this inbox for approvals"
                await self.broker.stop(speaker.customer_id, request_id, by=speaker.address, why=why)
                raise RequestRefused("asker_shut_out", f"{why}, so this one was ended")
            result = await self.broker.answer(
                speaker.customer_id,
                request_id,
                Answerer(address=speaker.address, proved_by="session"),
                text=text,
                value=value,
                decisions=decisions,
                details=details,
                handover=handover,
            )
            fills = None if result.answer is None else named_id(result.answer.fills.namespace)
            if fills is not None and request.conversation_id is not None:
                of = request.conversation_id
                if await self.conversations.answered(speaker.customer_id, of, speaker=speaker.address, as_inbox=fills):
                    await self.look_again(speaker.customer_id, of)
            return result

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
        async with self._asked(self._act("close", speaker, request_id=request_id)):
            await self._theirs(speaker, request_id, asker=True)
            return await self.broker.close(
                speaker.customer_id,
                request_id,
                Answerer(address=speaker.address, proved_by="session"),
                note=note,
                handover=handover,
            )

    # ---- what becomes of it

    async def landed(
        self, speaker: Speaker, request_id: UUID, *, handover: int | None = None, woke: bool = False
    ) -> None:
        """say that a message is in the agent's context: it was read.

        :param speaker: the agent
        :ptype speaker: Speaker
        :param request_id: the message, or the notice
        :ptype request_id: UUID
        :param handover: the number it came with
        :ptype handover: int | None
        :param woke: whether it woke the agent, which counts towards its limit for the day
        :ptype woke: bool
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``old_handover`` when it was taken back, given to another, or was never theirs; it is not to be
            shown then
        """
        async with self._asked(self._act("landed", speaker, request_id=request_id)):
            row = await self._copy_of(speaker, request_id)
            by = speaker.address if row is not None and row.recipient != speaker.address else None
            read = None
            if row is not None:
                read = await self.broker.mark_read(
                    speaker.customer_id, request_id, row.recipient, by=by, handover=handover
                )
            if read is None:
                raise RequestRefused(
                    "old_handover", "the message was taken back, or another agent has it now: leave it alone"
                )
        if woke and speaker.agent_id is not None:
            await self._woken(speaker.customer_id, speaker.agent_id, request_id)

    async def _woken(self, customer_id: UUID, agent_id: UUID, request_id: UUID) -> None:
        """count that an agent was woken, and tell its owner when that was the last time for the day.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param request_id: what woke it
        :ptype request_id: UUID
        :return: nothing
        :rtype: None
        """
        agents = self.rights.tables.agents

        async def once() -> bool:
            row = await agent_row(agents, customer_id, agent_id)
            if row is None:
                return False
            now = self.rights.clock()
            today = now.date().isoformat()
            if row["wakes_day"] != today:
                to = {"wakes_day": today, "wakes": 1}
            else:
                to = {"wakes": row["wakes"] + 1}
            async with agents.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                await change_row(conn, agents, row, **to)
            return wakes_left({**row, **to}, self.rights.limits, now) == 0

        last = await again(once)
        request = await self.broker.get(customer_id, request_id) if last else None
        if request is not None:
            told = await self.rights.in_charge_of_agent(customer_id, agent_id)
            await self._tell_limit(request, told, {"why": "wake_limit", "agent_id": f"{agent_id}"})

    async def progress(self, speaker: Speaker, request_id: UUID, text: str, *, handover: int | None = None) -> bool:
        """tell whoever asked how far a question is. It stays open and nobody is woken.

        :param speaker: the agent that has it
        :ptype speaker: Speaker
        :param request_id: the question
        :ptype request_id: UUID
        :param text: how far it is
        :ptype text: str
        :param handover: the number it came with
        :ptype handover: int | None
        :return: whether they are told: not once it is settled
        :rtype: bool
        :raises RequestRefused: ``not_found``, ``handover_needed``, ``old_handover``, ``not_an_addressee``
        """
        async with self._asked(self._act("progress", speaker, request_id=request_id)):
            return await self.broker.report(
                speaker.customer_id,
                request_id,
                speaker.address,
                "progress",
                handover=handover,
                text=text,
                about={"said": text},
            )

    async def turn_ended(
        self,
        speaker: Speaker,
        request_id: UUID,
        end: TurnEnd,
        *,
        handover: int | None = None,
        failure: str | None = None,
        until: datetime | None = None,
        text: str | None = None,
    ) -> bool:
        """say that the turn that had a message is over and did not answer it. Whoever asked is told, and it stays open.

        Called for each message the turn had and did not answer. A turn that a usage limit refused before it began is to be
        reported as failed too, and its messages shown again when there is room. Said twice, it is told once.

        :param speaker: the agent that has it
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :param end: how the turn ended
        :ptype end: TurnEnd
        :param handover: the number it came with
        :ptype handover: int | None
        :param failure: how it failed, for a program: ``usage_limit``, ``model_error``
        :ptype failure: str | None
        :param until: when what it failed for is over, when that is known
        :ptype until: datetime | None
        :param text: what the agent had written by then. It is marked incomplete and is never the answer
        :ptype text: str | None
        :return: whether anybody is told: not of a plain message, nor of a question settled by then
        :rtype: bool
        :raises RequestRefused: ``not_found``, ``handover_needed``, ``old_handover``, ``not_an_addressee``
        """
        about: dict[str, Any] = {}
        if failure is not None:
            about["turn_failure"] = failure
        if until is not None:
            about["until"] = until.isoformat()
        if text is not None:
            about |= {"said": text, "incomplete": True}
        async with self._asked(self._act("turn_ended", speaker, request_id=request_id)):
            return await self.broker.report(
                speaker.customer_id, request_id, speaker.address, end.value, handover=handover, about=about
            )

    async def take_back(self, speaker: Speaker, request_id: UUID) -> TakenBack:
        """take back something one sent, as far as that can still be done.

        :param speaker: who sent it
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :return: what came of it
        :rtype: TakenBack
        :raises RequestRefused: ``not_found``: also when somebody else sent it
        """
        async with self._asked(self._act("take_back", speaker, request_id=request_id)):
            await self._sent_by(speaker, request_id)
            return await self.broker.take_back(speaker.customer_id, request_id, by=speaker.address)

    async def how_far(self, speaker: Speaker, request_id: UUID) -> OpenQuestion:
        """how far something one sent has got, and why it waits.

        :param speaker: who sent it
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :return: it
        :rtype: OpenQuestion
        :raises RequestRefused: ``not_found``: also when somebody else sent it
        """
        async with self._asked(self._act("how_far", speaker, request_id=request_id)):
            return await self.reached(await self._sent_by(speaker, request_id))

    async def waiting_for(self, speaker: Speaker, *, to_inbox: UUID | None = None) -> list[OpenQuestion]:
        """what somebody asked and still has no answer to, oldest first: what an agent is reminded of at each turn.

        :param speaker: who asked
        :ptype speaker: Speaker
        :param to_inbox: only what they asked this inbox, as its send tool shows; ``None`` for all
        :ptype to_inbox: UUID | None
        :return: the questions
        :rtype: list[OpenQuestion]
        """
        async with self._asked(self._act("waiting_for", speaker, to_inbox=to_inbox)):
            asked = await self.broker.asked_by(speaker.customer_id, speaker.address)
            return [
                await self.reached(request)
                for request in asked
                if to_inbox is None or to_inbox in {named_id(address.namespace) for address in request.to}
            ]

    async def holding(self, speaker: Speaker) -> list[tuple[ConversationRequest, Delivery]]:
        """the questions an agent has and has not answered, oldest first: what it is given back when its memory was cut.

        :param speaker: the agent
        :ptype speaker: Speaker
        :return: each with its copy, whose ``handover`` the answer names
        :rtype: list[tuple[ConversationRequest, Delivery]]
        """
        customer_id, me = speaker.customer_id, speaker.address
        async with self._asked(self._act("holding", speaker)):
            found: dict[UUID, tuple[ConversationRequest, Delivery]] = {}
            for address in (me, *await self.broker.inboxes_of(customer_id, me)):
                for request in await self.broker.addressed_to(customer_id, address, (RequestStatus.PENDING,)):
                    row = None if request.is_closed else await self._copy_of(speaker, request.request_id)
                    if row is not None and row.status in (DeliveryStatus.SENT, DeliveryStatus.READ):
                        found[request.request_id] = (request, row)
            return sorted(found.values(), key=lambda pair: pair[0].date_created)

    async def _sent_by(self, speaker: Speaker, request_id: UUID) -> ConversationRequest:
        """something somebody sent, refused alike when it is not there or another sent it.

        :param speaker: who
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :return: it
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_found``
        """
        request = await self.broker.get(speaker.customer_id, request_id)
        if request is None or request.asker != speaker.address or request.notice is not None:
            raise RequestRefused("not_found", "there is no such message of yours")
        return request

    async def reached(self, request: ConversationRequest) -> OpenQuestion:
        """how far something has got: as far as the copy that got furthest.

        :param request: what was sent
        :ptype request: ConversationRequest
        :return: it
        :rtype: OpenQuestion
        """
        rows = await self.broker.deliveries(request.customer_id, request.request_id)
        by_status = {row.status: row for row in rows}
        if DeliveryStatus.READ in by_status:
            return OpenQuestion(request, HowFar.LANDED)
        if DeliveryStatus.SENT in by_status or DeliveryStatus.CLAIMED in by_status:
            return OpenQuestion(request, HowFar.HANDED_OVER)
        if (waits := by_status.get(DeliveryStatus.PENDING)) is not None:
            return OpenQuestion(request, HowFar.WAITING, await self.why_waiting(request, waits))
        failed = by_status.get(DeliveryStatus.FAILED)
        return OpenQuestion(request, HowFar.FAILED, None if failed is None else failed.failure)

    async def why_waiting(self, request: ConversationRequest, row: Delivery) -> str:
        """why nobody was given a message yet.

        :param request: the message
        :ptype request: ConversationRequest
        :param row: its copy
        :ptype row: Delivery
        :return: what :meth:`~threetears.messaging.rights.MessageRights.holds_back` says, or ``nobody_connected``, ``busy``
            (everyone connected has enough to do), ``for_a_person``
        :rtype: str
        """
        held = await self.rights.holds_back(request, row.reader)
        if held is not None:
            return held
        customer_id = request.customer_id
        if row.recipient.is_agent:
            agents: Sequence[Address] = [row.recipient]
        elif self.rights.names_inbox(row.recipient):
            agents = await self.rights.agents_of(customer_id, row.recipient)
        else:
            return "for_a_person"
        here = [agent for agent in agents if not await self.rights.is_gone(customer_id, agent)]
        why = [await self.rights.holds_back(request, agent) for agent in here]
        if not here:
            return "nobody_connected"
        return why[0] if why[0] is not None and None not in why else "busy"

    async def close_conversation(self, speaker: Speaker, conversation_id: UUID, *, note: str) -> None:
        """end a conversation: nothing more is sent in it. The other side is told once, and woken only for a question of its
        that this leaves without an answer.

        :param speaker: who ends it: an agent that spoke in it or has it, or a person who works one of its inboxes
        :ptype speaker: Speaker
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param note: why
        :ptype note: str
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``no_such_conversation``: also for one they are not in
        """
        act = self._act("close_conversation", speaker, conversation_id=conversation_id)
        async with audited(self._audit, act) as recording:
            row = await self.conversations.row(speaker.customer_id, conversation_id)
            if row is None or not await self._in_it(speaker, row):
                raise no_such_conversation()
            await self.end_conversation(
                speaker.customer_id, conversation_id, by=speaker.address, why=note, recording=recording
            )

    async def _in_it(self, speaker: Speaker, row: Mapping[str, Any]) -> bool:
        """whether somebody may end a conversation.

        :param speaker: who
        :ptype speaker: Speaker
        :param row: the conversation's row
        :ptype row: Mapping[str, Any]
        :return: whether
        :rtype: bool
        """
        for inbox_id, spoke in row["parties"].items():
            inbox = await self.rights.inbox(speaker.customer_id, UUID(inbox_id))
            if inbox is None or not await self.rights.holds(speaker, MessageAction.WORK, inbox):
                continue
            if speaker.agent_id is None or str(speaker.address) in spoke:
                return True
            taker = await self.broker.taker_of(speaker.customer_id, inbox_address(inbox), row["conversation_id"])
            if taker == speaker.address:
                return True
        return False

    async def end_conversation(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        *,
        by: Address,
        why: str,
        everything: bool = False,
        recording: Recording | None = None,
    ) -> None:
        """close a conversation, end what is open in it and tell the others once. Who may is for the caller to have checked.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param by: who ends it
        :ptype by: Address
        :param why: why
        :ptype why: str
        :param everything: whether messages that still wait are ended too, as when a person stops it
        :ptype everything: bool
        :param recording: what records it in the transaction that closes it; ``None`` when nothing does
        :ptype recording: Recording | None
        :return: nothing
        :rtype: None
        """
        now = self.rights.clock()
        row = await self.conversations.change(
            customer_id,
            conversation_id,
            lambda row: None if row["date_closed"] is not None else {"date_closed": now, "closed_by": str(by)},
            recording=recording,
        )
        waited: set[Address] = set()
        told: set[Address] = set()
        statuses = (RequestStatus.PENDING, RequestStatus.SENT) if everything else (RequestStatus.PENDING,)
        for request in await self.broker.open_requests(customer_id, conversation_id, statuses=statuses):
            if request.notice is not None:  # an answer on its way still gets there
                continue
            if request.is_open:
                waited.add(request.asker)
                told |= {one.reader for one in await self.broker.deliveries(customer_id, request.request_id)}
            await self.broker.stop(customer_id, request.request_id, by=by, why=why, tell=False)
        for inbox_id, spoke in ({} if row is None else row["parties"]).items():
            told |= {Address.parse(who) for who in spoke}
            inbox = await self.rights.inbox(customer_id, UUID(inbox_id))
            taker = None
            if inbox is not None:
                taker = await self.broker.taker_of(customer_id, inbox_address(inbox), conversation_id)
            told |= set() if taker is None else {taker}
        about = {"note": why, "stopped": everything}
        for who in sorted((told | waited) - {by}, key=str):
            if who.is_agent:  # a person sees it on the page
                await self.broker.tell_of_conversation(
                    customer_id,
                    conversation_id,
                    "conversation_closed",
                    to=who,
                    by=by,
                    text=why,
                    about=about,
                    wakes=who in waited,
                )

    async def _theirs(self, speaker: Speaker, request_id: UUID, *, asker: bool = False) -> ConversationRequest:
        """refuse what is not somebody's to act on exactly as what does not exist.

        The broker checks the agent, and its owner. Here the person a system agent acts for is checked too.

        :param speaker: who acts
        :ptype speaker: Speaker
        :param request_id: the message
        :ptype request_id: UUID
        :param asker: whether who sent it may as well
        :ptype asker: bool
        :return: it
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_found``
        """
        request = await self.broker.get(speaker.customer_id, request_id)
        if request is not None:
            if asker and request.asker == speaker.address:
                return request
            for address in request.to:
                if await self.rights.answers_for(speaker, address):
                    return request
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

    def _asked(self, act: Act) -> AbstractAsyncContextManager[Recording]:
        """record the refusal the block ends in. What is done is the request broker's to record.

        :param act: what was asked for
        :ptype act: Act
        :return: the block's guard
        :rtype: AbstractAsyncContextManager[Recording]
        """
        return audited(self._audit, act, done=False)
