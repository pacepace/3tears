"""what callers send, by call. Fields nobody here knows are ignored, so a newer caller works with an older service.

Who the caller is, and whose agent it is, are never in a body: they come from the verified token and the directory. A body that
names them is refused and not ignored, or a caller would believe it had acted as somebody else.
"""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from threetears.conversations.requests import AnswerShape, AnswerShapeType, OnTimeout, RequestKind
from threetears.core.wire import TolerantWireModel

from threetears.messaging.model import KeyPurpose, Turn, TurnEnd, TurnOpener
from threetears.messaging.permissions import MessageRole

__all__ = [
    "AccessBody",
    "AgentBody",
    "AnswerBody",
    "ClaimBody",
    "CloseBody",
    "HandOnBody",
    "InboxBody",
    "KeyBody",
    "MessageBody",
    "NameBody",
    "NewPersonBody",
    "OneAgentBody",
    "PausedBody",
    "PersonKeyBody",
    "PersonTokenBody",
    "ProgressBody",
    "ReadBody",
    "ReceivedBody",
    "RemovePersonBody",
    "RenewBody",
    "RevokeBody",
    "RevokePersonKeyBody",
    "SpaceBody",
    "StopBody",
    "TakeOutBody",
    "TokenBody",
    "TopicBody",
    "TurnEndedBody",
    "WakeBody",
    "WorkerBody",
]

#: an id or a readable name, and nothing longer than one can be
_Named = Annotated[str, Field(min_length=1, max_length=200)]


class _CallBody(TolerantWireModel):
    """any call's body. :attr:`refused_fields` name who the caller is, which its token says."""

    refused_fields: ClassVar[frozenset[str]] = frozenset(
        {"customer_id", "user_id", "agent_id", "owner_user_id", "asker", "acts_for"}
    )


class KeyBody(_CallBody):
    """register an agent's key."""

    code: str


class TokenBody(TolerantWireModel):
    """get a token: the one call that says which agent it is, as the proof of its key decides whether that is true."""

    customer_id: UUID
    agent_id: UUID


class PersonKeyBody(_CallBody):
    """register a machine of a person. ``name`` is the machine's, for people to read."""

    code: str
    name: str


class PersonCodeBody(_CallBody):
    """make a code for a machine of a person. ``purpose`` is what its key is for: no approvals unless it is said."""

    purpose: KeyPurpose = KeyPurpose.MANAGE


class PersonTokenBody(TolerantWireModel):
    """get a person's token: like :class:`TokenBody`, the proof decides whether it is them."""

    customer_id: UUID
    person_id: UUID


class ClaimBody(_CallBody):
    """be the agent from now on. ``session`` is shown to people and proves nothing."""

    take_over: StrictBool = False
    session: dict[str, Any] = Field(default_factory=dict)
    capabilities: list[str] = Field(default_factory=list)


class RenewBody(_CallBody):
    """keep the claim. ``state`` is what the session is doing, a word its connector knows: whoever may write to it is shown it."""

    state: str | None = Field(default=None, pattern=r"^[a-z_]{1,20}$")


class NameBody(_CallBody):
    """a person adding themselves, an inbox's new name, or the session an agent is for."""

    name: str


class NewPersonBody(_CallBody):
    """an administrator adding somebody. ``person_id`` is theirs where another sign-in service has one for them already."""

    name: str
    person_id: UUID | None = None


class RevokePersonKeyBody(_CallBody):
    """stop one key of a person, or all of them. All is said, so that a misspelt field is not taken for it."""

    thumbprint: str | None = None
    every: StrictBool = False

    @model_validator(mode="after")
    def _one(self) -> Self:
        """refuse neither and both.

        :return: itself
        :rtype: Self
        :raises ValueError: when it is not clear which keys are meant
        """
        if (self.thumbprint is None) != self.every:
            raise ValueError("name one key's thumbprint, or say every: true")
        return self


class AgentBody(_CallBody):
    """add an agent."""

    name: str
    system: StrictBool = False


class RevokeBody(_CallBody):
    """stop one key of an agent, or all of them."""

    thumbprint: str | None = None


class InboxBody(_CallBody):
    """make an inbox in a space."""

    space: UUID
    name: str


class TopicBody(_CallBody):
    """whether a message to the inbox goes to every agent working it."""

    topic: StrictBool


class OneAgentBody(_CallBody):
    """whether one agent works the inbox at a time."""

    one_agent: StrictBool


class WakeBody(_CallBody):
    """whether a plain message to the inbox may wake an idle agent when its sender asks for that."""

    wake_on_request: StrictBool


class PausedBody(_CallBody):
    """whether nothing is given out for now: of a conversation, an inbox or an agent."""

    paused: StrictBool


class SpaceBody(_CallBody):
    """a space, by its id or readable name."""

    space: _Named


class WorkerBody(_CallBody):
    """somebody who works an inbox, or no longer does: a person or an agent."""

    person: UUID | None = None
    agent: UUID | None = None

    @model_validator(mode="after")
    def _one(self) -> Self:
        """refuse neither and both.

        :return: itself
        :rtype: Self
        :raises ValueError: when not exactly one is named
        """
        if (self.person is None) == (self.agent is None):
            raise ValueError("name a person or an agent, and not both")
        return self


class AccessBody(_CallBody):
    """let somebody in. ``who`` and ``on`` are ids or readable names of a space or an inbox."""

    who: _Named
    on: _Named
    role: MessageRole


class TakeOutBody(_CallBody):
    """take back what somebody was let in to."""

    who: _Named
    on: _Named


class RemovePersonBody(_CallBody):
    """remove a person: each grant they made is kept or taken back."""

    keep: list[UUID] = Field(default_factory=list)
    take_back: list[UUID] = Field(default_factory=list)


class _ShapeBody(TolerantWireModel):
    """what an answer looks like."""

    type: AnswerShapeType
    choices: list[str] = Field(default_factory=list)
    allowed_decisions: list[str] = Field(default_factory=lambda: ["approve", "reject"])
    min_picks: StrictInt = 1
    max_picks: StrictInt | None = None
    details: dict[str, Any] = Field(default_factory=dict)

    def shape(self, longest: int) -> AnswerShape:
        """the shape, an answer's words held to the service's own limit.

        :param longest: the most characters
        :ptype longest: int
        :return: the shape
        :rtype: AnswerShape
        """
        return AnswerShape(
            type=self.type,
            choices=tuple(self.choices),
            allowed_decisions=tuple(self.allowed_decisions),
            min_picks=self.min_picks,
            max_picks=self.max_picks,
            max_length=longest,
            details=self.details,
        )


class _TurnBody(TolerantWireModel):
    """the turn an agent sends something in, as its connector saw it. A word not known here is taken as not knowing."""

    opened_by: str = TurnOpener.UNKNOWN
    message_id: UUID | None = None

    def turn(self) -> Turn:
        """the turn.

        :return: it
        :rtype: Turn
        """
        known = self.opened_by in set(TurnOpener)
        return Turn(TurnOpener(self.opened_by) if known else TurnOpener.UNKNOWN, self.message_id)


class MessageBody(_CallBody):
    """send a message, a question or an approval. ``from`` and ``to`` are an inbox's id or readable name."""

    kind: RequestKind = RequestKind.MESSAGE
    text: str
    from_: _Named = Field(alias="from")
    to: _Named
    topic: StrictBool | None = None
    conversation_id: UUID | None = None
    message_id: UUID | None = None
    action_requests: list[dict[str, Any]] = Field(default_factory=list)
    answer_shape: _ShapeBody | None = None
    policy: str = "any"
    policy_args: dict[str, Any] = Field(default_factory=dict)
    details: dict[str, Any] = Field(default_factory=dict)
    expires_at: AwareDatetime | None = None
    on_timeout: OnTimeout | None = None
    dedupe_key: _Named | None = None
    wake: StrictBool = False
    turn: _TurnBody = Field(default_factory=_TurnBody)


class AnswerBody(_CallBody):
    """answer a question, or decide an approval."""

    text: str | None = None
    value: Any = None
    decisions: list[dict[str, Any]] | None = None
    details: dict[str, Any] | None = None
    handover: StrictInt | None = None


class CloseBody(_CallBody):
    """be done with a message, and say what was done about it."""

    note: str
    handover: StrictInt | None = None


class StopBody(_CallBody):
    """stop a conversation, and say why."""

    note: str


class ProgressBody(_CallBody):
    """say how far a question is."""

    text: str
    handover: StrictInt | None = None


class TurnEndedBody(_CallBody):
    """say that the turn that had a message ended without answering it. ``text`` is what the agent had written by then."""

    end: TurnEnd
    handover: StrictInt | None = None
    failure: _Named | None = None
    until: AwareDatetime | None = None
    text: str | None = None


class HandOnBody(_CallBody):
    """give a question to another agent that works its inbox."""

    agent: UUID


class ReceivedBody(_CallBody):
    """say that an event arrived. All three are the event's own."""

    delivery_id: UUID
    handover: StrictInt
    to: str


class ReadBody(ReceivedBody):
    """say that an event was read, so that the next may come. ``woke`` is whether it woke the agent."""

    woke: StrictBool = False
