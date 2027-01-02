"""
the request record: one shape for approvals, questions and messages.

a *request* is one thing asked of, or told to, one or more addressees in a
conversation. its kind says what comes back: an approval takes LangChain HITL
decisions, a question takes a value, a message takes nothing. the payload of an
approval is LangChain's stock ``HITLRequest`` (``action_requests`` /
``review_configs``) unchanged; a question or message carries a ``request``
block beside those keys, never inside them.

everything here is a plain value: frozen dataclasses and string enums. the
broker (:mod:`threetears.conversations.requests.broker`) changes requests; the
stores (:mod:`threetears.conversations.requests.store`) keep them. the design is
``docs/conversation-requests-design.md``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

__all__ = [
    "Address",
    "AddressKind",
    "Answer",
    "AnswerShape",
    "AnswerShapeType",
    "ConversationRequest",
    "Delivery",
    "DeliveryStatus",
    "NewRequest",
    "OnTimeout",
    "Recipient",
    "RequestKind",
    "RequestRefused",
    "RequestStatus",
    "SETTLED_BY_TIMEOUT",
    "TakenBack",
]

#: the ``settled_by`` value of a request its timeout settled: no person or agent answered it.
SETTLED_BY_TIMEOUT: Final[str] = "system:timeout"

#: the most choices a ``choose_one`` or ``pick`` shape offers.
_MAX_CHOICES: Final[int] = 50

#: the longest typed answer a ``text`` shape takes when it names no limit of its own.
_DEFAULT_MAX_TEXT: Final[int] = 8000


class RequestKind(StrEnum):
    """what a request asks for.

    :cvar APPROVAL: run this, or not: answered with LangChain HITL decisions
    :cvar QUESTION: answered with a value that fits the request's answer shape
    :cvar MESSAGE: told, not asked: no answer; delivery and reading are recorded
    """

    APPROVAL = "approval"
    QUESTION = "question"
    MESSAGE = "message"


class RequestStatus(StrEnum):
    """where a request stands.

    ``pending`` is the one open status; every other is final.

    :cvar PENDING: waiting for answers
    :cvar APPROVED: every action of an approval was approved
    :cvar DENIED: every action of an approval was rejected, or it timed out denied
    :cvar PARTIAL: an approval of several actions settled with some approved and some rejected
    :cvar ANSWERED: a question settled under its policy
    :cvar SENT: a message was recorded; it takes no answer
    :cvar EXPIRED: its time ran out with ``on_timeout="expire"``
    :cvar WITHDRAWN: the asker took it back before it settled
    :cvar STOPPED: somebody in charge ended it before it settled (:meth:`RequestBroker.stop`); never opened again
    """

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    PARTIAL = "partial"
    ANSWERED = "answered"
    SENT = "sent"
    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"
    STOPPED = "stopped"


class TakenBack(StrEnum):
    """
    what came of taking a message back.

    :cvar TAKEN_BACK: nobody was given it, and nobody will be
    :cvar LANDED: a receiver read it
    :cvar UNKNOWN: it was handed over and whoever had it may have read it. never to be shown as taken back
    """

    TAKEN_BACK = "taken_back"
    LANDED = "landed"
    UNKNOWN = "unknown"


class OnTimeout(StrEnum):
    """what a request's expiry does to it.

    :cvar DENY: settle it denied (an approval's default): the paused call is rejected
    :cvar EXPIRE: settle it expired (a question's and a message's default)
    :cvar APPROVE: settle it approved; refused on an approval, which needs someone to say yes
    """

    DENY = "deny"
    EXPIRE = "expire"
    APPROVE = "approve"


class DeliveryStatus(StrEnum):
    """one recipient's copy of a request, on its way.

    :cvar PENDING: not yet taken by a sender
    :cvar CLAIMED: one sender took it; it is not known to have gone
    :cvar SENT: it went
    :cvar READ: the channel saw the recipient read it
    :cvar FAILED: the channel refused it for good
    """

    PENDING = "pending"
    CLAIMED = "claimed"
    SENT = "sent"
    READ = "read"
    FAILED = "failed"


class AddressKind(StrEnum):
    """the four ways to say who a request is for.

    :cvar USER: one person, by id
    :cvar AGENT: one agent, by id
    :cvar GROUP: an ACL group, expanded to its members when the request is sent
    :cvar RIGHT: whoever holds an action on a namespace (``right:tool.approve@tools.mail.1``)
    """

    USER = "user"
    AGENT = "agent"
    GROUP = "group"
    RIGHT = "right"


class RequestRefused(Exception):
    """a request operation the broker will not do, with a stable code saying why.

    the code is the part a caller branches on (``not_pending``, ``not_an_addressee``,
    ``agent_cannot_approve`` ...); the message is for a person.

    :param code: stable refusal code
    :ptype code: str
    :param message: human-readable reason
    :ptype message: str
    :param existing_request_id: the request standing in the way, for a refusal that has one
        (``duplicate_pending``: the pending request with the same ``dedupe_key``)
    :ptype existing_request_id: UUID | None
    """

    def __init__(self, code: str, message: str, *, existing_request_id: UUID | None = None) -> None:
        """
        keep the code, the message and the request in the way.

        :param code: stable refusal code
        :ptype code: str
        :param message: human-readable reason
        :ptype message: str
        :param existing_request_id: the request standing in the way, or ``None``
        :ptype existing_request_id: UUID | None
        """
        self.code = code
        self.existing_request_id = existing_request_id
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Address:
    """who a request is for, or who answered it: ``<kind>:<value>``.

    ``user:`` and ``agent:`` carry a UUID; ``group:`` a group UUID; ``right:`` an
    ``<action>@<namespace name>`` pair.

    :ivar kind: which of the four forms
    :ivar value: the part after the colon, as written
    """

    kind: AddressKind
    value: str

    @classmethod
    def parse(cls, text: str) -> Address:
        """
        read an address from its written form.

        :param text: ``user:<uuid>``, ``agent:<uuid>``, ``group:<uuid>`` or ``right:<action>@<namespace>``
        :ptype text: str
        :return: the address
        :rtype: Address
        :raises RequestRefused: ``bad_address`` when the text is none of the four forms
        """
        kind_text, sep, value = text.partition(":")
        if not sep or not value:
            raise RequestRefused("bad_address", f"{text!r} is not <kind>:<value>")
        try:
            kind = AddressKind(kind_text)
        except ValueError as exc:
            raise RequestRefused("bad_address", f"{kind_text!r} is not user, agent, group or right") from exc
        if kind is AddressKind.RIGHT:
            action, at, namespace = value.partition("@")
            if not at or not action or not namespace:
                raise RequestRefused("bad_address", f"{text!r} is not right:<action>@<namespace>")
        else:
            try:
                value = str(UUID(value))
            except ValueError as exc:
                raise RequestRefused("bad_address", f"{text!r} does not carry a UUID") from exc
        return cls(kind=kind, value=value)

    @classmethod
    def user(cls, user_id: UUID) -> Address:
        """
        the address of one person.

        :param user_id: the person's id
        :ptype user_id: UUID
        :return: ``user:<id>``
        :rtype: Address
        """
        return cls(kind=AddressKind.USER, value=str(user_id))  # convert at border: an address is its written form

    @classmethod
    def agent(cls, agent_id: UUID) -> Address:
        """
        the address of one agent.

        :param agent_id: the agent's id
        :ptype agent_id: UUID
        :return: ``agent:<id>``
        :rtype: Address
        """
        return cls(kind=AddressKind.AGENT, value=str(agent_id))  # convert at border: an address is its written form

    @classmethod
    def group(cls, group_id: UUID) -> Address:
        """
        the address of an ACL group.

        :param group_id: the group's id
        :ptype group_id: UUID
        :return: ``group:<id>``
        :rtype: Address
        """
        return cls(kind=AddressKind.GROUP, value=str(group_id))  # convert at border: an address is its written form

    @classmethod
    def right(cls, action: str, namespace: str) -> Address:
        """
        the address of whoever holds ``action`` on ``namespace``.

        :param action: the ACL action, e.g. ``tool.approve``
        :ptype action: str
        :param namespace: the namespace name, e.g. ``tools.mail.1``
        :ptype namespace: str
        :return: ``right:<action>@<namespace>``
        :rtype: Address
        """
        return cls.parse(f"right:{action}@{namespace}")

    @property
    def is_person(self) -> bool:
        """
        whether this names one person.

        :return: ``True`` for a ``user:`` address
        :rtype: bool
        """
        return self.kind is AddressKind.USER

    @property
    def is_agent(self) -> bool:
        """
        whether this names one agent.

        :return: ``True`` for an ``agent:`` address
        :rtype: bool
        """
        return self.kind is AddressKind.AGENT

    @property
    def id(self) -> UUID:
        """
        the UUID a ``user:``, ``agent:`` or ``group:`` address carries.

        :return: the id
        :rtype: UUID
        :raises ValueError: on a ``right:`` address, which names no single id
        """
        if self.kind is AddressKind.RIGHT:
            raise ValueError(f"{self} names a right, not an id")
        return UUID(self.value)

    @property
    def action(self) -> str:
        """
        the action of a ``right:`` address.

        :return: the action, e.g. ``tool.approve``
        :rtype: str
        :raises ValueError: on any other kind of address
        """
        if self.kind is not AddressKind.RIGHT:
            raise ValueError(f"{self} is not a right")
        return self.value.partition("@")[0]

    @property
    def namespace(self) -> str:
        """
        the namespace name of a ``right:`` address.

        :return: the namespace name
        :rtype: str
        :raises ValueError: on any other kind of address
        """
        if self.kind is not AddressKind.RIGHT:
            raise ValueError(f"{self} is not a right")
        return self.value.partition("@")[2]

    def __str__(self) -> str:
        """
        the written form.

        :return: ``<kind>:<value>``
        :rtype: str
        """
        return f"{self.kind.value}:{self.value}"


@dataclass(frozen=True)
class Recipient:
    """one addressee a request was sent to, and the address that named it.

    a ``group:`` address expands to one recipient per member when the request is
    sent; the expansion is recorded so a later membership change does not change
    who was asked. a ``user:``, ``agent:`` or ``right:`` address is its own
    recipient.

    :ivar address: who it was sent to
    :ivar via: the address on the request that named them
    :ivar inbox: whether the app named ``via`` as an inbox when the request was sent
    """

    address: Address
    via: Address
    inbox: bool = False

    def to_json(self) -> dict[str, Any]:
        """
        the stored form.

        :return: ``{"address": ..., "via": ...}``, and ``"inbox": true`` when it is one
        :rtype: dict[str, Any]
        """
        stored: dict[str, Any] = {"address": str(self.address), "via": str(self.via)}
        return stored | {"inbox": True} if self.inbox else stored

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Recipient:
        """
        read the stored form.

        :param data: what :meth:`to_json` gives
        :ptype data: Mapping[str, Any]
        :return: the recipient
        :rtype: Recipient
        """
        return cls(
            address=Address.parse(str(data["address"])),
            via=Address.parse(str(data["via"])),
            inbox=bool(data.get("inbox")),
        )


class AnswerShapeType(StrEnum):
    """what an answer looks like.

    :cvar APPROVE_REJECT: LangChain HITL decisions, one per action
    :cvar YES_NO: a boolean
    :cvar CHOOSE_ONE: one of ``choices``
    :cvar TEXT: free words
    :cvar PICK: some of ``choices``, between ``min_picks`` and ``max_picks``
    :cvar DETAILS: the app's own answer (tiles tapped, boxes drawn), carried in the answer's ``details``
        and checked by the app; a value and words are optional
    :cvar NONE: no answer (a message)
    """

    APPROVE_REJECT = "approve_reject"
    YES_NO = "yes_no"
    CHOOSE_ONE = "choose_one"
    TEXT = "text"
    PICK = "pick"
    DETAILS = "details"
    NONE = "none"


@dataclass(frozen=True)
class AnswerShape:
    """the form an answer must take, checked before it is stored.

    ``details`` is the app's own extension (a tile sheet, boxed areas): the broker
    stores it and passes it through, and checks nothing in it.

    :ivar type: which shape
    :ivar choices: the options of ``choose_one`` / ``pick``
    :ivar allowed_decisions: the HITL decisions an ``approve_reject`` answer may use
    :ivar min_picks: fewest options a ``pick`` answer takes
    :ivar max_picks: most options a ``pick`` answer takes, or ``None`` for any number
    :ivar max_length: longest ``text`` answer taken; a longer one is refused, never cut
    :ivar details: the app's own shape fields
    """

    type: AnswerShapeType
    choices: tuple[str, ...] = ()
    allowed_decisions: tuple[str, ...] = ("approve", "reject")
    min_picks: int = 1
    max_picks: int | None = None
    max_length: int = _DEFAULT_MAX_TEXT
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """
        refuse a shape no answer could fit.

        :raises RequestRefused: ``bad_answer_shape`` for choices out of range or a pick range that is empty
        """
        if self.type in (AnswerShapeType.CHOOSE_ONE, AnswerShapeType.PICK):
            fewest = 2 if self.type is AnswerShapeType.CHOOSE_ONE else 1
            if not fewest <= len(self.choices) <= _MAX_CHOICES:
                raise RequestRefused("bad_answer_shape", f"{self.type} needs {fewest} to {_MAX_CHOICES} choices")
            if len(set(self.choices)) != len(self.choices):
                raise RequestRefused("bad_answer_shape", "choices repeat")
        if self.type is AnswerShapeType.PICK:
            top = self.max_picks if self.max_picks is not None else len(self.choices)
            if not 0 <= self.min_picks <= top <= len(self.choices):
                raise RequestRefused("bad_answer_shape", "the pick range is empty")

    def check_value(self, value: Any) -> Any:
        """
        check a question's answer against this shape, and return it as stored.

        :param value: the answer as given
        :ptype value: Any
        :return: the answer to store (a ``text`` answer trimmed; a ``pick`` answer as a list)
        :rtype: Any
        :raises RequestRefused: ``answer_does_not_fit`` when it does not fit; ``answer_too_long`` for words over the limit
        """
        result: Any = value
        if self.type is AnswerShapeType.YES_NO:
            if not isinstance(value, bool):
                raise RequestRefused("answer_does_not_fit", "a yes/no answer is true or false")
        elif self.type is AnswerShapeType.CHOOSE_ONE:
            if value not in self.choices:
                raise RequestRefused("answer_does_not_fit", f"{value!r} is not one of the choices")
        elif self.type is AnswerShapeType.TEXT:
            if not isinstance(value, str) or not value.strip():
                raise RequestRefused("answer_does_not_fit", "a text answer has words")
            result = value.strip()
            if len(result) > self.max_length:
                raise RequestRefused(
                    "answer_too_long",
                    f"the answer is {len(result)} characters and {self.max_length} is the most: nothing was stored, send"
                    " a shorter one",
                )
        elif self.type is AnswerShapeType.PICK:
            picks = list(value) if isinstance(value, (list, tuple)) else None
            top = self.max_picks if self.max_picks is not None else len(self.choices)
            if picks is None or any(pick not in self.choices for pick in picks) or len(set(picks)) != len(picks):
                raise RequestRefused("answer_does_not_fit", "a pick answer is distinct choices")
            if not self.min_picks <= len(picks) <= top:
                raise RequestRefused("answer_does_not_fit", f"pick {self.min_picks} to {top}")
            result = picks
        elif self.type is AnswerShapeType.DETAILS:
            result = value  # the app checks its own answer; the broker stores it whole
        else:
            raise RequestRefused("answer_does_not_fit", f"a {self.type} shape takes no value")
        return result

    def to_json(self) -> dict[str, Any]:
        """
        the stored form.

        :return: the shape as a JSON object
        :rtype: dict[str, Any]
        """
        return {
            "type": self.type.value,
            "choices": list(self.choices),
            "allowed_decisions": list(self.allowed_decisions),
            "min_picks": self.min_picks,
            "max_picks": self.max_picks,
            "max_length": self.max_length,
            "details": dict(self.details),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> AnswerShape:
        """
        read the stored form; a field it does not name takes its default.

        :param data: the shape as a JSON object
        :ptype data: Mapping[str, Any]
        :return: the shape
        :rtype: AnswerShape
        """
        max_picks = data.get("max_picks")
        return cls(
            type=AnswerShapeType(str(data["type"])),
            choices=tuple(str(choice) for choice in data.get("choices") or ()),
            allowed_decisions=tuple(str(item) for item in data.get("allowed_decisions") or ("approve", "reject")),
            min_picks=int(data.get("min_picks", 1)),
            max_picks=int(max_picks) if max_picks is not None else None,
            max_length=int(data.get("max_length", _DEFAULT_MAX_TEXT)),
            details=dict(data.get("details") or {}),
        )


@dataclass(frozen=True)
class NewRequest:
    """what a caller asks the broker to record.

    :ivar customer_id: the tenant; the partition of every row
    :ivar kind: approval, question or message
    :ivar asker: who asks (``agent:<id>`` for a paused agent)
    :ivar to: the addressees, as addresses
    :ivar payload: the stock HITL request for an approval; the ``request`` block is added by the broker
    :ivar conversation_id: where it was asked
    :ivar interrupt_id: the LangGraph interrupt a settled request resumes
    :ivar answer_shape: the shape of an answer; defaults by kind
    :ivar policy: the registered policy name
    :ivar policy_args: the policy's arguments, e.g. ``{"n": 2}``
    :ivar allow_agent_approvers: whether agents may approve (approvals only)
    :ivar never_skippable: whether yolo may skip it
    :ivar expires_at: when it times out, or ``None``
    :ivar on_timeout: what its timeout does; defaults by kind
    :ivar text: the words of a question or message
    :ivar details: the app's own fields
    :ivar held: a held call: stored whole, run once on approval, nothing paused
    :ivar made_against: a held call's view of the value it would replace
    :ivar request_id: an id the app keeps, or ``None`` for a new one
    :ivar closers: who besides the asker and the addressees may close it (any address form)
    :ivar dedupe_key: the app's key for "the same request": while one request with this key is pending and not
        closed in the tenant, recording another is refused (``duplicate_pending``, naming that one); ``None`` for no
        such rule. settling, expiring, withdrawing or closing a request frees its key. a message is never pending, so
        it takes none
    :ivar asker_inbox: the inbox the asking agent speaks as, or ``None`` for itself. it must work it
    :ivar to_each: send what goes to an inbox to each agent that works it now, the asker left out, in place of the one
        copy that one of them takes
    :ivar wakes: whether it wakes an idle agent, for whoever hands it over; ``None`` for a question or an approval does,
        and a message does not
    """

    customer_id: UUID
    kind: RequestKind
    asker: Address
    to: Sequence[Address]
    payload: Mapping[str, Any] = field(default_factory=dict)
    conversation_id: UUID | None = None
    interrupt_id: str | None = None
    answer_shape: AnswerShape | None = None
    policy: str = "any"
    policy_args: Mapping[str, Any] = field(default_factory=dict)
    allow_agent_approvers: bool = False
    never_skippable: bool = False
    expires_at: datetime | None = None
    on_timeout: OnTimeout | None = None
    text: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
    held: bool = False
    made_against: Any = None
    request_id: UUID | None = None
    closers: Sequence[Address] = ()
    dedupe_key: str | None = None
    asker_inbox: Address | None = None
    to_each: bool = False
    wakes: bool | None = None


@dataclass(frozen=True)
class ConversationRequest:
    """one stored request, as read.

    ``version`` is the row's ``date_updated``: every change is a compare-and-set
    against it, so two writers race correctly.

    :ivar customer_id: the tenant
    :ivar request_id: the request's id
    :ivar kind: approval, question or message
    :ivar status: where it stands
    :ivar asker: who asked
    :ivar to: the addresses as given
    :ivar recipients: the addressees it was sent to (groups expanded)
    :ivar policy: the policy name
    :ivar policy_args: the policy's arguments
    :ivar answer_shape: what an answer looks like
    :ivar payload: the stock HITL request plus the ``request`` block
    :ivar conversation_id: where it was asked
    :ivar interrupt_id: the interrupt it resumes
    :ivar allow_agent_approvers: whether agents may approve
    :ivar never_skippable: whether yolo may skip it
    :ivar details: the app's own fields
    :ivar held: whether it is a held call
    :ivar made_against: a held call's view of what it would replace
    :ivar outcome: the settled result (decisions, answers), or ``None`` while pending
    :ivar auto_approved: whether yolo approved it
    :ivar yolo_by: who turned yolo on, when yolo approved it
    :ivar expires_at: when it times out
    :ivar on_timeout: what its timeout does
    :ivar settled_by: the address whose answer settled it, or ``system:timeout``
    :ivar date_settled: when it settled
    :ivar date_created: when it was recorded
    :ivar version: the CAS fence (``date_updated``)
    :ivar revision: how many times it was reopened; only this revision's answers count
    :ivar closers: who besides the asker and the addressees may close it
    :ivar closed_by: who closed it (done with it, whatever its status), or ``None`` while it is not
    :ivar date_closed: when it was closed
    :ivar close_note: what was done about it, in the closer's words
    :ivar dedupe_key: the app's key for "the same request", or ``None``: no two pending, unclosed requests in a
        tenant share one
    :ivar asker_inbox: the inbox the asking agent spoke as, or ``None``
    :ivar date_words_gone: when its words were taken away, long after it settled; ``None`` while they are there
    """

    customer_id: UUID
    request_id: UUID
    kind: RequestKind
    status: RequestStatus
    asker: Address
    to: tuple[Address, ...]
    recipients: tuple[Recipient, ...]
    policy: str
    policy_args: Mapping[str, Any]
    answer_shape: AnswerShape
    payload: Mapping[str, Any]
    conversation_id: UUID | None
    interrupt_id: str | None
    allow_agent_approvers: bool
    never_skippable: bool
    details: Mapping[str, Any]
    held: bool
    made_against: Any
    outcome: Mapping[str, Any] | None
    auto_approved: bool
    yolo_by: Address | None
    expires_at: datetime | None
    on_timeout: OnTimeout
    settled_by: str | None
    date_settled: datetime | None
    date_created: datetime
    version: datetime
    revision: int = 0
    closers: tuple[Address, ...] = ()
    closed_by: Address | None = None
    date_closed: datetime | None = None
    close_note: str | None = None
    dedupe_key: str | None = None
    asker_inbox: Address | None = None
    date_words_gone: datetime | None = None

    @property
    def _block(self) -> Mapping[str, Any]:
        """
        the block of the payload only the broker writes.

        :return: the block
        :rtype: Mapping[str, Any]
        """
        block = self.payload.get("request")
        return block if isinstance(block, Mapping) else {}

    @property
    def notice(self) -> Mapping[str, Any] | None:
        """
        what it tells of another request or of a conversation, when it is a notice the broker stored.

        :return: the notice's body, or ``None`` for what somebody sent
        :rtype: Mapping[str, Any] | None
        """
        notice = self._block.get("notice")
        return notice if isinstance(notice, Mapping) else None

    @property
    def wakes(self) -> bool:
        """
        whether it wakes an idle agent. one that does not say, as a row written before it was recorded, goes by its kind.

        :return: whether
        :rtype: bool
        """
        said = self._block.get("wakes")
        return said if isinstance(said, bool) else self.kind is not RequestKind.MESSAGE

    @property
    def is_open(self) -> bool:
        """
        whether it still takes answers.

        :return: ``True`` while pending
        :rtype: bool
        """
        return self.status is RequestStatus.PENDING

    @property
    def is_closed(self) -> bool:
        """
        whether someone closed it: done with it, nothing more to do.

        :return: ``True`` once closed, until it is reopened
        :rtype: bool
        """
        return self.closed_by is not None

    @property
    def action_count(self) -> int:
        """
        how many decisions an approval's answer carries: one per action, at least one.

        :return: the number of actions
        :rtype: int
        """
        actions = self.payload.get("action_requests")
        return max(len(actions), 1) if isinstance(actions, list) else 1

    @property
    def tool_names(self) -> tuple[str, ...]:
        """
        the names of the actions an approval gates.

        :return: each ``action_requests[].name``, in order
        :rtype: tuple[str, ...]
        """
        actions = self.payload.get("action_requests")
        names: list[str] = []
        if isinstance(actions, list):
            names = [str(action.get("name")) for action in actions if isinstance(action, dict)]
        return tuple(names)


@dataclass(frozen=True)
class Answer:
    """one recipient's reply to a request.

    :ivar customer_id: the tenant
    :ivar request_id: the request it answers
    :ivar answer_id: its id: one per answerer per request
    :ivar answerer: who answered
    :ivar fills: the address it was accepted under
    :ivar proved_by: the verifier's tag for how the answerer was proved
    :ivar decisions: an approval's HITL decisions, one per action
    :ivar value: a question's answer, as its shape stores it
    :ivar text: the typed words, kept whole
    :ivar date_created: when it was given
    :ivar revision: the request's revision it answers; a reopened request takes fresh answers
    :ivar details: the app's own parts of the answer (notes on tiles, boxes drawn), stored whole, checked by the app
    """

    customer_id: UUID
    request_id: UUID
    answer_id: UUID
    answerer: Address
    fills: Address
    proved_by: str
    decisions: tuple[Mapping[str, Any], ...] | None
    value: Any
    text: str | None
    date_created: datetime
    revision: int = 0
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        """
        the form a resume directive and the outcome carry.

        :return: the answer as a JSON object
        :rtype: dict[str, Any]
        """
        return {
            "answer_id": str(self.answer_id),
            "answerer": str(self.answerer),
            "decisions": [dict(item) for item in self.decisions] if self.decisions is not None else None,
            "value": self.value,
            "text": self.text,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class Delivery:
    """one recipient's copy of a request, and how far it got.

    :ivar customer_id: the tenant
    :ivar request_id: the request
    :ivar recipient: who it is for
    :ivar status: how far it got
    :ivar claimed_by: the sender that holds the claim
    :ivar channel: where it went
    :ivar date_claimed: when it was claimed
    :ivar date_sent: when it went
    :ivar date_read: when it was read
    :ivar failure: why it failed for good
    :ivar version: the CAS fence (``date_updated``)
    :ivar handover: how many times it was claimed for a receiver that confirms; a confirmation names the one it is for
    :ivar confirm_by: when a claim that waits for the receiver's confirmation lapses; ``None`` for any other row
    :ivar conversation_id: the request's conversation, or ``None`` for none
    :ivar taken_by: the agent that has it, when ``recipient`` is an inbox several work; ``None`` while nobody has,
        and for a recipient that is its own reader
    :ivar recipient_customer_id: the recipient's tenant, or ``None`` on a row written before it was recorded:
        :attr:`read_in` is the one to read
    :ivar needs_answer: whether the request expects an answer, or ``None`` on a row written before it was recorded:
        :attr:`asks` is the one to read
    :ivar attempts: how many times it was handed to a receiver that confirms, a repeat to the same one included
    :ivar look_at: when it is next looked at for having heard nothing, or ``None`` for never
    :ivar told: what its asker was last told of it while it was silent, or ``None``
    """

    customer_id: UUID
    request_id: UUID
    recipient: Address
    status: DeliveryStatus
    claimed_by: str | None
    channel: str | None
    date_claimed: datetime | None
    date_sent: datetime | None
    date_read: datetime | None
    failure: str | None
    version: datetime
    handover: int = 0
    confirm_by: datetime | None = None
    conversation_id: UUID | None = None
    taken_by: Address | None = None
    recipient_customer_id: UUID | None = None
    needs_answer: bool | None = None
    attempts: int = 0
    look_at: datetime | None = None
    told: str | None = None

    @property
    def asks(self) -> bool:
        """
        whether it waits for an answer, so that a plain message never holds it back. one that does not say is taken to.

        :return: whether
        :rtype: bool
        """
        return self.needs_answer is not False

    @property
    def read_in(self) -> UUID:
        """
        the tenant its recipient reads it in: the recipient's own, or the request's where none was recorded.

        :return: the tenant
        :rtype: UUID
        """
        return self.recipient_customer_id or self.customer_id

    @property
    def reader(self) -> Address:
        """
        who reads it: the agent that took it from an inbox, or its recipient.

        :return: the reader's address
        :rtype: Address
        """
        return self.taken_by or self.recipient
