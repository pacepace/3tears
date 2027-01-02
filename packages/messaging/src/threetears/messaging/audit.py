"""the audit trail: one event for every command of the directory and every refusal, with ids and never the words.

An act that writes to the database writes its event with it (:meth:`Recording.within`); every other event is written right
after. What becomes of a message itself is the request broker's to record (``security.request.*``). Readable names are words people
chose, so they are not here either.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID, uuid7

from threetears.agent.audit import AuditEvent
from threetears.conversations.requests import AuditSink, RequestRefused

from threetears.messaging.audit_record import AuditRecord
from threetears.messaging.identity import IdentityRefused
from threetears.messaging.model import DirectoryRefused, RightsUnknown
from threetears.messaging.permissions import MESSAGE_NAMESPACE_TYPE

__all__ = ["Act", "Recording", "act_event", "audited"]

#: an act was done; the event's ``action`` says which
_EVENT_DONE: Final[str] = "messaging.done"

#: an act was refused, and why is in its details
_EVENT_REFUSED: Final[str] = "messaging.refused"


@dataclass(frozen=True, slots=True, kw_only=True)
class Act:
    """something somebody asked for, as the audit trail names it.

    :ivar name: what: ``let_in``, ``send``
    :ivar customer_id: the customer
    :ivar by_user: the person who asked; for an agent, the one it acts for, or ``None``
    :ivar by_agent: the agent that asked, or ``None``
    :ivar user_id: the person it is about
    :ivar agent_id: the agent it is about
    :ivar inbox_id: the inbox it is about
    :ivar space_id: the space it is about
    :ivar who: the space or inbox let in, or taken out
    :ivar on: the space or inbox they are let in to
    :ivar role: the role given
    :ivar topic: whether the inbox sends to each
    :ivar kept: a removed person's grants that stay
    :ivar taken_back: a removed person's grants that go
    :ivar from_inbox: the inbox a message is sent from
    :ivar to_inbox: the inbox a message is sent to
    :ivar request_id: the message answered or closed
    :ivar conversation_id: the conversation it is about
    :ivar generation: the number of an agent's claim
    :ivar to: what something was set to
    """

    name: str
    customer_id: UUID
    by_user: UUID | None = None
    by_agent: UUID | None = None
    user_id: UUID | None = None
    agent_id: UUID | None = None
    inbox_id: UUID | None = None
    space_id: UUID | None = None
    who: UUID | None = None
    on: UUID | None = None
    role: str | None = None
    topic: bool | None = None
    kept: Collection[UUID] = ()
    taken_back: Collection[UUID] = ()
    from_inbox: UUID | None = None
    to_inbox: UUID | None = None
    request_id: UUID | None = None
    conversation_id: UUID | None = None
    generation: int | None = None
    to: bool | None = None


def _text(of: UUID | None) -> str | None:
    """an id as its event holds it.

    :param of: the id, or ``None``
    :ptype of: UUID | None
    :return: its text, or ``None``
    :rtype: str | None
    """
    return None if of is None else f"{of}"


def act_event(act: Act, *, refusal: str | None = None) -> AuditEvent:
    """the ``messaging.done`` or ``messaging.refused`` event of an act.

    :param act: what was asked for
    :ptype act: Act
    :param refusal: why it was refused, for a program; ``None`` when it was done
    :ptype refusal: str | None
    :return: the event
    :rtype: AuditEvent
    """
    about = act.on or act.inbox_id or act.to_inbox or act.space_id
    event_id = uuid7()
    return AuditEvent(
        id=event_id,
        timestamp=datetime.now(UTC),
        event_type=_EVENT_DONE if refusal is None else _EVENT_REFUSED,
        actor_user_id=act.by_user,
        calling_agent_id=act.by_agent,
        customer_id=act.customer_id,
        resource_namespace_id=about,
        resource_namespace_type=None if about is None else MESSAGE_NAMESPACE_TYPE,
        action=act.name,
        outcome="success" if refusal is None else "failure",
        correlation_id=act.request_id or event_id,
        details={
            "refusal": refusal,
            "user_id": _text(act.user_id),
            "agent_id": _text(act.agent_id),
            "inbox_id": _text(act.inbox_id),
            "space_id": _text(act.space_id),
            "who": _text(act.who),
            "on": _text(act.on),
            "role": act.role,
            "topic": act.topic,
            "kept": sorted(f"{grant}" for grant in act.kept),
            "taken_back": sorted(f"{grant}" for grant in act.taken_back),
            "from_inbox": _text(act.from_inbox),
            "to_inbox": _text(act.to_inbox),
            "request_id": _text(act.request_id),
            "conversation_id": _text(act.conversation_id),
            "generation": act.generation,
            "to": act.to,
        },
    )


class Recording:
    """the event of one act, while it is done."""

    def __init__(self, audit: AuditSink | None, act: Act) -> None:
        """record an act.

        :param audit: where it is recorded, or ``None`` for nowhere
        :ptype audit: AuditSink | None
        :param act: what was asked for
        :ptype act: Act
        """
        self._audit = audit
        self._act = act
        self._event: AuditEvent | None = None

    async def within(self, conn: Any, **made: UUID) -> None:
        """write that it was done in the transaction that does it. Each try of an act that is tried again says so again.

        :param conn: the transaction's connection
        :ptype conn: Any
        :param made: the ids of what it made, by :class:`Act`'s fields
        :ptype made: UUID
        :return: nothing
        :rtype: None
        """
        self._event = act_event(replace(self._act, **made))  # type: ignore[arg-type]  # ids, each a field of its own
        if isinstance(self._audit, AuditRecord):
            await self._audit.write(conn, self._event)

    async def done(self) -> None:
        """record that it was done. What was written with it is not written twice: it is the same event, by its id.

        :return: nothing
        :rtype: None
        """
        if self._audit is not None:
            await self._audit.emit(self._event or act_event(self._act))

    async def refused(self, why: str) -> None:
        """record that it was refused.

        :param why: why, for a program
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        if self._audit is not None:
            await self._audit.emit(act_event(self._act, refusal=why))


@asynccontextmanager
async def audited(audit: AuditSink | None, act: Act, *, done: bool = True) -> AsyncGenerator[Recording]:
    """record the act the block does, or the refusal it ends in, and make one of rights that could not be read.

    :param audit: where it is recorded, or ``None`` for nowhere
    :ptype audit: AuditSink | None
    :param act: what was asked for
    :ptype act: Act
    :param done: whether it is recorded when it was done, and not only when it was refused
    :ptype done: bool
    :return: the act's event, for a block that does it in a transaction
    :rtype: AsyncGenerator[Recording]
    :raises RequestRefused: the block's own, or ``try_again``
    :raises DirectoryRefused: the block's own
    :raises IdentityRefused: the block's own
    """
    recording = Recording(audit, act)
    try:
        try:
            yield recording
        except RightsUnknown as unknown:
            raise RequestRefused(
                "try_again", "who may do this could not be read just now, so nothing was done: try again"
            ) from unknown
    except (RequestRefused, DirectoryRefused, IdentityRefused) as refused:
        await recording.refused(refused.code if isinstance(refused, RequestRefused) else refused.refusal.value)
        raise
    if done:
        await recording.done()
