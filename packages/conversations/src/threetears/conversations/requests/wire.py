"""
the NATS bodies of the request subjects.

a hub-style broker serves the library over NATS: ``hub.approval.record`` and
``hub.approval.resolve`` (their names kept, their bodies widened),
``hub.request.withdraw``, and the ``hub.request.events`` fan-out. every body is
a tolerant reader: an older sender's body still reads (every old field is here
and every new one is optional), and a newer sender's extra field is ignored.

who the caller is never rides in a body as a plain field. the record body
carries the agent's ``identity_token`` and the server derives the customer and
the agent from it, so ``customer_id`` and ``agent_id`` are refused there; the
resolve body carries the approver's ``approval_assertion``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID

from pydantic import Field

from threetears.core.wire import TolerantWireModel

__all__ = [
    "RequestEventBody",
    "RequestRecordBody",
    "RequestRecordReply",
    "RequestResolveBody",
    "RequestResolveReply",
    "RequestToolRef",
    "RequestWithdrawBody",
]


class RequestToolRef(TolerantWireModel):
    """one gated tool, by name and version, as the agent names it.

    :param name: the tool's name
    :ptype name: str
    :param version: its version, or empty when unknown
    :ptype version: str
    """

    name: str
    version: str = ""


class RequestRecordBody(TolerantWireModel):
    """``hub.approval.record``: an agent records a request (its own pause, a question, a message).

    the first six fields are the approval-only body this subject always carried;
    an agent that sends only those records an approval of its gated tools.

    :param identity_token: the agent's identity assertion; the customer and agent come from it
    :ptype identity_token: str
    :param correlation_id: the request's correlation id
    :ptype correlation_id: UUID
    :param conversation_id: where it was asked
    :ptype conversation_id: UUID
    :param tools: the gated tools of an approval
    :ptype tools: list[RequestToolRef]
    :param interrupt_id: the LangGraph interrupt a settled request resumes
    :ptype interrupt_id: str | None
    :param prompt: the rendered prompt, for a surface that cannot render the payload
    :ptype prompt: str | None
    :param request_id: an id the agent keeps, or ``None`` for a new one
    :ptype request_id: UUID | None
    :param kind: ``approval``, ``question`` or ``message``
    :ptype kind: str
    :param to: the addressees as address strings; empty means the tools' default approvers
    :ptype to: list[str]
    :param policy: the registered policy name
    :ptype policy: str
    :param policy_args: the policy's arguments
    :ptype policy_args: dict[str, Any]
    :param allow_agent_approvers: whether agents may approve
    :ptype allow_agent_approvers: bool
    :param never_skippable: whether yolo may skip it
    :ptype never_skippable: bool
    :param payload: the stock HITL request (plus any extension keys)
    :ptype payload: dict[str, Any]
    :param answer_shape: the answer shape as a JSON object
    :ptype answer_shape: dict[str, Any] | None
    :param text: a question's or message's words
    :ptype text: str | None
    :param details: the app's own fields
    :ptype details: dict[str, Any]
    :param expires_at: when it times out
    :ptype expires_at: datetime | None
    :param on_timeout: ``deny``, ``expire`` or ``approve``
    :ptype on_timeout: str | None
    :param held: a held call
    :ptype held: bool
    :param made_against: a held call's view of what it would replace
    :ptype made_against: Any
    """

    refused_fields: ClassVar[frozenset[str]] = frozenset({"customer_id", "agent_id", "asker"})

    identity_token: str
    correlation_id: UUID
    conversation_id: UUID
    tools: list[RequestToolRef] = Field(default_factory=list)
    interrupt_id: str | None = None
    prompt: str | None = None
    request_id: UUID | None = None
    kind: str = "approval"
    to: list[str] = Field(default_factory=list)
    policy: str = "any"
    policy_args: dict[str, Any] = Field(default_factory=dict)
    allow_agent_approvers: bool = False
    never_skippable: bool = False
    payload: dict[str, Any] = Field(default_factory=dict)
    answer_shape: dict[str, Any] | None = None
    text: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    expires_at: datetime | None = None
    on_timeout: str | None = None
    held: bool = False
    made_against: Any = None


class RequestRecordReply(TolerantWireModel):
    """the reply to ``hub.approval.record``.

    :param success: whether it was recorded
    :ptype success: bool
    :param correlation_id: the body's correlation id
    :ptype correlation_id: UUID
    :param error_code: the refusal code, empty on success
    :ptype error_code: str
    :param error_message: the refusal, for a person
    :ptype error_message: str
    :param request_id: the recorded request's id
    :ptype request_id: UUID | None
    :param status: its status (``pending``, or ``approved`` when yolo approved it)
    :ptype status: str | None
    """

    success: bool
    correlation_id: UUID
    error_code: str = ""
    error_message: str = ""
    request_id: UUID | None = None
    status: str | None = None


class RequestResolveBody(TolerantWireModel):
    """``hub.approval.resolve``: a door forwards an answer.

    the first seven fields are the body this subject always carried: a typed reply
    in a conversation, or a requested resume, for the conversation's pending
    approval. a body naming ``request_id`` answers that request instead.

    :param correlation_id: the answer's correlation id
    :ptype correlation_id: UUID
    :param conversation_id: where the answer arrived
    :ptype conversation_id: UUID
    :param agent_id: the paused agent the conversation belongs to
    :ptype agent_id: UUID
    :param user_id: the replier, accepted without proof only while the door's window is open
    :ptype user_id: UUID | None
    :param reply_text: the typed words
    :ptype reply_text: str
    :param requested_resume: a structured resume (``{"decision": {"decisions": [...]}}``)
    :ptype requested_resume: Any
    :param approval_assertion: the approver's minted assertion
    :ptype approval_assertion: str | None
    :param request_id: the request answered, when the door knows it
    :ptype request_id: UUID | None
    :param decisions: HITL decisions, one per action
    :ptype decisions: list[dict[str, Any]] | None
    :param value: a question's answer
    :ptype value: Any
    """

    correlation_id: UUID
    conversation_id: UUID
    agent_id: UUID
    user_id: UUID | None = None
    reply_text: str = ""
    requested_resume: Any = None
    approval_assertion: str | None = None
    request_id: UUID | None = None
    decisions: list[dict[str, Any]] | None = None
    value: Any = None


class RequestResolveReply(TolerantWireModel):
    """the reply to ``hub.approval.resolve``.

    ``status`` keeps the values doors already branch on -- ``resume``,
    ``not_pending``, ``ambiguous``, ``unauthorized`` -- and adds ``waiting`` (the
    answer counted; the policy needs more) and ``refused`` (any other refusal,
    named in ``error_code``).

    :param success: whether the broker answered
    :ptype success: bool
    :param correlation_id: the body's correlation id
    :ptype correlation_id: UUID
    :param status: what the answer did
    :ptype status: str
    :param resume: the value for ``Command(resume=...)`` when ``status`` is ``resume``
    :ptype resume: Any
    :param request_id: the request answered
    :ptype request_id: UUID | None
    :param request_status: the request's status after the answer
    :ptype request_status: str | None
    :param error_code: the refusal code
    :ptype error_code: str
    """

    success: bool
    correlation_id: UUID
    status: str
    resume: Any = None
    request_id: UUID | None = None
    request_status: str | None = None
    error_code: str = ""


class RequestWithdrawBody(TolerantWireModel):
    """``hub.request.withdraw``: the asking agent takes its request back.

    :param identity_token: the agent's identity assertion; only the asker withdraws
    :ptype identity_token: str
    :param correlation_id: the correlation id
    :ptype correlation_id: UUID
    :param request_id: the request
    :ptype request_id: UUID
    """

    refused_fields: ClassVar[frozenset[str]] = frozenset({"customer_id", "agent_id"})

    identity_token: str
    correlation_id: UUID
    request_id: UUID


class RequestEventBody(TolerantWireModel):
    """``hub.request.events``: a request changed; a channel updates its card.

    :param request_id: the request
    :ptype request_id: UUID
    :param customer_id: its tenant
    :ptype customer_id: UUID
    :param conversation_id: its conversation
    :ptype conversation_id: UUID | None
    :param kind: its kind
    :ptype kind: str
    :param status: its status after the change
    :ptype status: str
    :param event: ``created``, ``answered``, ``approved``, ``denied``, ``expired`` or ``withdrawn``
    :ptype event: str
    :param auto_approved: whether yolo approved it
    :ptype auto_approved: bool
    """

    request_id: UUID
    customer_id: UUID
    conversation_id: UUID | None = None
    kind: str
    status: str
    event: str
    auto_approved: bool = False
