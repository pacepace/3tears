"""
the audit trail of requests.

every state change of a request is one ``security.request.*`` event:
``created``, ``answered``, ``approved``, ``denied``, ``expired``, ``withdrawn``,
``reopened``, ``closed``, ``stopped``, ``failed``, and for an inbox ``taken``.
each carries the request's kind and whether yolo auto-approved it, so an
auto-approval is as visible as an approval a person gave.

for one release an approval also emits the names the hub's broker used --
``security.exploit.approval.requested`` / ``.approved`` / ``.denied``, one per
gated tool -- so audit readers move over without a gap. the
``security.tool.approver.*`` grant events are the hub's and are unchanged.

events are built here and nowhere else, and handed to an :class:`AuditSink`.
:class:`_NatsAuditSink` publishes them with
:func:`~threetears.agent.audit.publish_audit`; a consumer with its own audit
store implements the protocol.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Protocol
from uuid import UUID, uuid7

from threetears.agent.audit import AuditEvent, publish_audit
from threetears.conversations.requests.model import Address, ConversationRequest, RequestKind

__all__ = [
    "AuditSink",
    "EVENT_REQUEST_ANSWERED",
    "EVENT_REQUEST_APPROVED",
    "EVENT_REQUEST_CLOSED",
    "EVENT_REQUEST_CREATED",
    "EVENT_REQUEST_DENIED",
    "EVENT_REQUEST_EXPIRED",
    "EVENT_REQUEST_FAILED",
    "EVENT_REQUEST_REOPENED",
    "EVENT_REQUEST_STOPPED",
    "EVENT_REQUEST_TAKEN",
    "EVENT_REQUEST_WITHDRAWN",
]

#: a request was recorded.
EVENT_REQUEST_CREATED: Final[str] = "security.request.created"

#: one answer was accepted.
EVENT_REQUEST_ANSWERED: Final[str] = "security.request.answered"

#: a request settled approved (or answered, for a question; or partial, for a mixed approval).
EVENT_REQUEST_APPROVED: Final[str] = "security.request.approved"

#: a request settled denied.
EVENT_REQUEST_DENIED: Final[str] = "security.request.denied"

#: a request timed out.
EVENT_REQUEST_EXPIRED: Final[str] = "security.request.expired"

#: the asker took a request back.
EVENT_REQUEST_WITHDRAWN: Final[str] = "security.request.withdrawn"

#: an addressee reopened a settled question (or took back a close).
EVENT_REQUEST_REOPENED: Final[str] = "security.request.reopened"

#: a party closed a request: done with it.
EVENT_REQUEST_CLOSED: Final[str] = "security.request.closed"

#: somebody in charge ended a request, or what was still waiting of a message.
EVENT_REQUEST_STOPPED: Final[str] = "security.request.stopped"

#: an agent was handed an inbox's message.
EVENT_REQUEST_TAKEN: Final[str] = "security.request.taken"

#: a copy of a request can never be delivered.
EVENT_REQUEST_FAILED: Final[str] = "security.request.failed"

#: the hub broker's name for a recorded approval, emitted alongside for one release.
_LEGACY_EVENT_APPROVAL_REQUESTED: Final[str] = "security.exploit.approval.requested"

#: the hub broker's name for an approved call, emitted alongside for one release.
_LEGACY_EVENT_APPROVAL_APPROVED: Final[str] = "security.exploit.approval.approved"

#: the hub broker's name for a denied call, emitted alongside for one release.
_LEGACY_EVENT_APPROVAL_DENIED: Final[str] = "security.exploit.approval.denied"

#: the ACL action an approval event records, as the hub's broker did.
_APPROVE_ACTION: Final[str] = "tool.approve"

#: the action every other request event records.
_REQUEST_ACTION: Final[str] = "request.answer"


class AuditSink(Protocol):
    """where request audit events go."""

    async def emit(self, event: AuditEvent) -> None:
        """
        take one event. must not raise: audit never blocks a request.

        :param event: the event
        :ptype event: AuditEvent
        :return: nothing
        :rtype: None
        """
        ...


class _NatsAuditSink:
    """an :class:`AuditSink` that publishes on ``{namespace}.audit.{event_type}``.

    :param nats_client: the connected 3tears NATS client, or ``None`` for a no-op
    :ptype nats_client: Any
    :param namespace: the subject namespace
    :ptype namespace: str
    """

    def __init__(self, *, nats_client: Any, namespace: str) -> None:
        """
        keep the client and namespace.

        :param nats_client: the connected 3tears NATS client, or ``None``
        :ptype nats_client: Any
        :param namespace: the subject namespace
        :ptype namespace: str
        """
        self._nats_client = nats_client
        self._namespace = namespace

    async def emit(self, event: AuditEvent) -> None:
        """
        publish one event; :func:`publish_audit` contains every failure.

        :param event: the event
        :ptype event: AuditEvent
        :return: nothing
        :rtype: None
        """
        await publish_audit(event, nats_client=self._nats_client, namespace=self._namespace)


def _user_of(address: Address | None) -> UUID | None:
    """
    the user id of a ``user:`` address.

    :param address: an address, or ``None``
    :ptype address: Address | None
    :return: the id, or ``None`` for anything but a person
    :rtype: UUID | None
    """
    return address.id if address is not None and address.is_person else None


def _agent_of(address: Address | None) -> UUID | None:
    """
    the agent id of an ``agent:`` address.

    :param address: an address, or ``None``
    :ptype address: Address | None
    :return: the id, or ``None`` for anything but an agent
    :rtype: UUID | None
    """
    return address.id if address is not None and address.is_agent else None


def request_event(
    *,
    event_type: str,
    request: ConversationRequest,
    now: datetime,
    by: Address | None = None,
    decision: str | None = None,
) -> AuditEvent:
    """
    build one ``security.request.*`` event.

    :param event_type: one of the ``EVENT_REQUEST_*`` names
    :ptype event_type: str
    :param request: the request as it stands after the change
    :ptype request: ConversationRequest
    :param now: when it happened
    :ptype now: datetime
    :param by: who caused it (the answerer, the asker), or ``None`` for the system
    :ptype by: Address | None
    :param decision: an answer's verdict (``approve``, ``reject``, ``respond``), when there is one
    :ptype decision: str | None
    :return: the event
    :rtype: AuditEvent
    """
    return AuditEvent(
        id=uuid7(),
        timestamp=now,
        event_type=event_type,
        actor_user_id=_user_of(by),
        calling_agent_id=_agent_of(request.asker),
        owner_agent_id=_agent_of(request.asker),
        customer_id=request.customer_id,
        action=_APPROVE_ACTION if request.kind is RequestKind.APPROVAL else _REQUEST_ACTION,
        correlation_id=request.request_id,
        conversation_id=request.conversation_id,
        details={
            "request_id": str(request.request_id),
            "kind": request.kind.value,
            "status": request.status.value,
            "asker": str(request.asker),
            "asker_inbox": str(request.asker_inbox) if request.asker_inbox is not None else None,
            "sent_to": [str(address) for address in request.to],
            "auto_approved": request.auto_approved,
            "yolo_by": str(request.yolo_by) if request.yolo_by is not None else None,
            "decision": decision,
            "decided_by": str(by) if by is not None else None,
            "settled_by": request.settled_by,
            "tool_names": list(request.tool_names),
            "revision": request.revision,
        },
    )


def legacy_requested_event(*, request: ConversationRequest, now: datetime) -> AuditEvent:
    """
    build the hub broker's old ``requested`` event: one event naming every gated tool.

    :param request: the approval
    :ptype request: ConversationRequest
    :param now: when it was recorded
    :ptype now: datetime
    :return: the event
    :rtype: AuditEvent
    """
    return AuditEvent(
        id=uuid7(),
        timestamp=now,
        event_type=_LEGACY_EVENT_APPROVAL_REQUESTED,
        calling_agent_id=_agent_of(request.asker),
        owner_agent_id=_agent_of(request.asker),
        customer_id=request.customer_id,
        action=_APPROVE_ACTION,
        correlation_id=request.request_id,
        conversation_id=request.conversation_id,
        details={
            "conversation_id": str(request.conversation_id) if request.conversation_id else None,
            "tool_names": list(request.tool_names),
        },
    )


def legacy_decided_events(
    *,
    request: ConversationRequest,
    now: datetime,
    by: Address | None,
    decisions: Sequence[Mapping[str, Any]],
) -> list[AuditEvent]:
    """
    build the hub broker's old ``approved`` / ``denied`` events: one per gated tool, by its own decision.

    :param request: the settled approval
    :ptype request: ConversationRequest
    :param now: when it settled
    :ptype now: datetime
    :param by: whose answer settled it, or ``None`` for the system
    :ptype by: Address | None
    :param decisions: the settled decisions, one per tool
    :ptype decisions: Sequence[Mapping[str, Any]]
    :return: the events
    :rtype: list[AuditEvent]
    """
    return [
        AuditEvent(
            id=uuid7(),
            timestamp=now,
            event_type=_LEGACY_EVENT_APPROVAL_DENIED
            if decision.get("type") == "reject"
            else _LEGACY_EVENT_APPROVAL_APPROVED,
            actor_user_id=_user_of(by),
            calling_agent_id=_agent_of(request.asker),
            owner_agent_id=_agent_of(request.asker),
            customer_id=request.customer_id,
            action=_APPROVE_ACTION,
            correlation_id=request.request_id,
            conversation_id=request.conversation_id,
            details={
                "conversation_id": str(request.conversation_id) if request.conversation_id else None,
                "tool_names": [name],
                "decision": str(decision.get("type")),
                "decided_by": str(by.id) if by is not None and by.is_person else None,  # convert at border: audit JSON
            },
        )
        for name, decision in zip(request.tool_names, decisions, strict=False)
    ]
