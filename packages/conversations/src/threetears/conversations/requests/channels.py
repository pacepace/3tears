"""
channels: what a request delivery channel is, what it carries, and the registry of kinds.

a channel is anything with a ``name``, ``send`` and ``notify`` (:class:`DeliveryChannel`): ``send`` carries
one delivery to its recipient, ``notify`` carries a :class:`Notice` to an agent that asked. a new kind (a
Slack DM, a webhook) is a class registered by name with :func:`register_channel`, as policies are; a sender
given a channel's name instead of an instance makes one from the registry (:func:`channel_class`).
:func:`delivery_body` and :func:`notice_body` are the JSON every channel sends, so recipients read one shape.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

from threetears.observe import BuildOnce
from threetears.conversations.requests.model import (
    Address,
    Answer,
    ConversationRequest,
    Delivery,
    RequestKind,
)

__all__ = [
    "DeliveryChannel",
    "DeliveryRefused",
    "EventKind",
    "Notice",
    "channel_class",
    "delivery_body",
    "notice_body",
    "register_channel",
]

#: what a notice tells. the first six are of the request itself, ``failed`` when a copy of it can never be delivered.
#: ``stopped`` and ``closed``: it was ended by somebody in charge, or closed. ``turn_*``: the turn of the agent that has it
#: was stopped by a person, failed, or ended with no answer, and it stays open. ``progress``, ``waiting`` (nobody has it
#: yet), ``stuck`` (an agent has it and was silent) and ``landed`` (after either): it stays open. ``handed_on``: another
#: agent has it now. ``conversation_closed`` and ``held`` are of a conversation. ``check`` is of nothing: an agent's program
#: asked for it, to see that what it is sent arrives
EventKind = Literal[
    "recorded",
    "answered",
    "settled",
    "withdrawn",
    "expired",
    "failed",
    "stopped",
    "closed",
    "turn_stopped",
    "turn_failed",
    "turn_ended",
    "progress",
    "waiting",
    "stuck",
    "landed",
    "handed_on",
    "conversation_closed",
    "held",
    "check",
]

#: the notices that wake an idle asker: its answer, or word that none is coming from what it asked, as things stand
_WAKING: Final[frozenset[EventKind]] = frozenset(
    {"answered", "settled", "expired", "failed", "stopped", "closed", "turn_stopped", "turn_failed", "turn_ended"}
)


@dataclass(frozen=True)
class Notice:
    """
    what an agent that asked hears: its request was answered or settled, or could not be delivered.

    :ivar to: the asker
    :ivar event: the event kind
    :ivar request: the request as it stands
    :ivar answer: the answer, when one was given
    :ivar by: who answered or settled it
    :ivar failure: why it could not be delivered (``failed``)
    :ivar about: more that the event says: why it waits, how a turn failed and until when
    """

    to: Address
    event: EventKind
    request: ConversationRequest
    answer: Answer | None = None
    by: Address | None = None
    failure: str | None = None
    about: Mapping[str, Any] = field(default_factory=dict)

    @property
    def wakes(self) -> bool:
        """
        whether it wakes its asker when that is idle. ``settled`` by an answer does not: ``answered`` told of it already.

        :return: whether
        :rtype: bool
        """
        return self.event in _WAKING and not (self.event == "settled" and self.answer is not None)


class DeliveryRefused(Exception):
    """a channel can never carry this delivery (the address is unknown to it): it is marked failed, not retried.

    :param reason: why, recorded on the delivery row
    :ptype reason: str
    """


class DeliveryChannel(Protocol):
    """one way to reach a recipient.

    ``send`` returns ``True`` when the delivery went, ``False`` when nobody is there to take it now (it stays
    pending and goes on the next sweep or when the recipient connects); it raises :class:`DeliveryRefused`
    for a delivery it can never carry. ``notify`` returns whether the notice reached anyone.
    """

    name: str

    async def send(self, request: ConversationRequest, delivery: Delivery) -> bool:
        """
        push one delivery.

        :param request: the request
        :ptype request: ConversationRequest
        :param delivery: the claimed row
        :ptype delivery: Delivery
        :return: whether it went
        :rtype: bool
        """
        ...

    async def notify(self, notice: Notice) -> bool:
        """
        push one notice to the agent that asked.

        :param notice: the notice
        :ptype notice: Notice
        :return: whether it reached anyone
        :rtype: bool
        """
        ...


#: each channel class by its name, registered once: a second class under a taken name is refused
_CHANNELS: BuildOnce[str, type[Any]] = BuildOnce()


def register_channel(name: str, cls: type[Any]) -> None:
    """
    make a channel class known by name, so an app names it in its settings.

    :param name: the channel's name
    :ptype name: str
    :param cls: the class
    :ptype cls: type
    :return: nothing
    :rtype: None
    :raises ValueError: when the name is taken by another class
    """
    if _CHANNELS.get(name, lambda: cls) is not cls:
        raise ValueError(f"channel {name!r} is registered already")


def channel_class(name: str) -> type[Any]:
    """
    a registered channel class.

    :param name: its name
    :ptype name: str
    :return: the class
    :rtype: type
    :raises KeyError: when none is registered under the name
    """
    found = _CHANNELS.peek(name)
    if found is None:
        raise KeyError(f"no channel {name!r} is registered")
    return found


def _words(request: ConversationRequest) -> str:
    block = request.payload.get("request") or {}
    text = block.get("text") if isinstance(block, Mapping) else None
    if text:
        return str(text)
    actions = request.payload.get("action_requests") or ()
    names = [str(a.get("name")) for a in actions if isinstance(a, Mapping) and a.get("name")]
    return f"may I run {', '.join(names)}?" if names else ""


def _answered(answer: Answer) -> str:
    """an answer in words: what was typed, or the value given without any."""
    if answer.text or answer.value is None:
        return answer.text or ""
    return answer.value if isinstance(answer.value, str) else json.dumps(answer.value, ensure_ascii=False, default=str)


def delivery_body(request: ConversationRequest, delivery: Delivery) -> dict[str, Any]:
    """
    a delivery as JSON for a channel: what was asked, by whom, of whom, and how to answer.

    a notice stored for an asker is the notice's own body. a copy claimed for a receiver that confirms carries its
    ``delivery_id`` and ``handover`` number, which the confirmation names. one that came through an inbox names it in
    ``inbox``; one the asker sent as an inbox names that in ``from_inbox``. ``to`` is always whose copy it is: the inbox
    for one an agent took from it, and what the agent names when it says it has it or read it.

    ``sent_at`` is when it was sent, ``wakes`` whether it wakes an idle agent, and ``may_have_started`` whether a receiver was
    given it before and may have acted on it.

    :param request: the request
    :ptype request: ConversationRequest
    :param delivery: the row
    :ptype delivery: Delivery
    :return: the body
    :rtype: dict[str, Any]
    """
    block = request.payload.get("request") or {}
    notice = block.get("notice") if isinstance(block, Mapping) else None
    body: dict[str, Any] = (
        dict(notice)
        if isinstance(notice, Mapping)
        else {
            "type": "delivery",
            "request_id": str(request.request_id),
            "kind": request.kind.value,
            "from": str(request.asker),
            "to": str(delivery.recipient),
            "text": _words(request),
            "conversation_id": str(request.conversation_id) if request.conversation_id else None,
            "answer_shape": block.get("answer_shape") if isinstance(block, Mapping) else None,
            "expects_answer": request.kind is not RequestKind.MESSAGE,
            "expires_at": request.expires_at.isoformat() if request.expires_at else None,
            "details": dict(request.details),
        }
    )
    sent_to = next((item for item in request.recipients if item.address == delivery.recipient), None)
    if delivery.taken_by is not None:
        body |= {"to": str(delivery.recipient), "inbox": str(delivery.recipient)}
    elif sent_to is not None and sent_to.inbox and delivery.recipient.is_agent:
        body["inbox"] = str(sent_to.via)
    if request.asker_inbox is not None:
        body["from_inbox"] = str(request.asker_inbox)
    body |= {
        "sent_at": request.date_created.isoformat(),
        "wakes": request.wakes,
        "may_have_started": delivery.attempts > 1,
    }
    if delivery.confirm_by is not None:
        body |= {"delivery_id": str(request.request_id), "handover": delivery.handover}
    return body


def notice_body(notice: Notice) -> dict[str, Any]:
    """
    a notice as JSON for a channel.

    :param notice: the notice
    :ptype notice: Notice
    :return: the body
    :rtype: dict[str, Any]
    """
    answer = notice.answer
    body: dict[str, Any] = {
        "type": "notice",
        "event": notice.event,
        "request_id": str(notice.request.request_id),
        "kind": notice.request.kind.value,
        "status": notice.request.status.value,
        "to": str(notice.to),
        "by": str(notice.by) if notice.by is not None else None,
        "text": _words(notice.request),
        "answer": _answered(answer) if answer is not None else None,
        "outcome": notice.request.outcome,
        "conversation_id": str(notice.request.conversation_id) if notice.request.conversation_id else None,
        "wakes": notice.wakes,
        **notice.about,
    }
    return body if notice.failure is None else body | {"failure": notice.failure}
