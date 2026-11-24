"""
conversation requests: one system for approvals, questions and messages.

a request is asked of people, agents, ACL groups or holders of a right, inside a
conversation. :class:`RequestBroker` records it, delivers it once to each
recipient, takes answers from those allowed to give them, lets a pluggable
policy settle it, and returns the value the consumer resumes its own LangGraph
graph with (``Command(resume=...)``). it never runs a tool and never touches a
checkpoint; a held call runs through the consumer's own :class:`HeldCallRunner`.

the design, with the owner's rulings and the migration paths for existing
brokers and asks tables, is ``docs/conversation-requests-design.md``.
"""

from __future__ import annotations

from threetears.conversations.requests.addresses import (
    AclAddressResolver,
    AddressResolver,
    StaticAddressResolver,
)
from threetears.conversations.requests.audit import (
    EVENT_REQUEST_ANSWERED,
    EVENT_REQUEST_APPROVED,
    EVENT_REQUEST_CLOSED,
    EVENT_REQUEST_CREATED,
    EVENT_REQUEST_DENIED,
    EVENT_REQUEST_EXPIRED,
    EVENT_REQUEST_REOPENED,
    EVENT_REQUEST_WITHDRAWN,
    AuditSink,
    NatsAuditSink,
)
from threetears.conversations.requests.broker import (
    AnswerResult,
    HeldCallRunner,
    RequestBroker,
)
from threetears.conversations.requests.collections import (
    CollectionRequestStore,
    ConversationRequestsCollection,
    RequestAnswersCollection,
    RequestDeliveriesCollection,
)
from threetears.conversations.requests.expiry import (
    EXPIRY_JOB_KIND,
    expiry_dispatch,
    expiry_job_payload,
)
from threetears.conversations.requests.hitl import interrupt_on_for, record_pause
from threetears.conversations.requests.identity import Answerer, AnswererVerifier, SessionVerifier
from threetears.conversations.requests.migrations import register_requests
from threetears.conversations.requests.model import (
    SETTLED_BY_TIMEOUT,
    Address,
    AddressKind,
    Answer,
    AnswerShape,
    AnswerShapeType,
    ConversationRequest,
    Delivery,
    DeliveryStatus,
    NewRequest,
    OnTimeout,
    Recipient,
    RequestKind,
    RequestRefused,
    RequestStatus,
)
from threetears.conversations.requests.policies import (
    RequestPolicy,
    Verdict,
    policy_for,
    register_policy,
    registered_policies,
)
from threetears.conversations.requests.store import MemoryRequestStore, RequestStore, StaleRequestError
from threetears.conversations.requests.wire import (
    RequestEventBody,
    RequestRecordBody,
    RequestRecordReply,
    RequestResolveBody,
    RequestResolveReply,
    RequestToolRef,
    RequestWithdrawBody,
)
from threetears.conversations.requests.words import read_yes_no
from threetears.conversations.requests.yolo import (
    AskMode,
    ConfirmationRule,
    SkippedCall,
    YoloLedger,
    YoloSwitch,
    confirmation_rule_for,
)

__all__ = [
    "EVENT_REQUEST_ANSWERED",
    "EVENT_REQUEST_APPROVED",
    "EVENT_REQUEST_CLOSED",
    "EVENT_REQUEST_CREATED",
    "EVENT_REQUEST_DENIED",
    "EVENT_REQUEST_EXPIRED",
    "EVENT_REQUEST_REOPENED",
    "EVENT_REQUEST_WITHDRAWN",
    "EXPIRY_JOB_KIND",
    "SETTLED_BY_TIMEOUT",
    "AclAddressResolver",
    "Address",
    "AddressKind",
    "AddressResolver",
    "Answer",
    "AnswerResult",
    "AnswerShape",
    "AnswerShapeType",
    "Answerer",
    "AnswererVerifier",
    "AskMode",
    "AuditSink",
    "CollectionRequestStore",
    "ConfirmationRule",
    "ConversationRequest",
    "ConversationRequestsCollection",
    "Delivery",
    "DeliveryStatus",
    "HeldCallRunner",
    "MemoryRequestStore",
    "NatsAuditSink",
    "NewRequest",
    "OnTimeout",
    "Recipient",
    "RequestAnswersCollection",
    "RequestBroker",
    "RequestDeliveriesCollection",
    "RequestEventBody",
    "RequestKind",
    "RequestPolicy",
    "RequestRecordBody",
    "RequestRecordReply",
    "RequestRefused",
    "RequestResolveBody",
    "RequestResolveReply",
    "RequestStatus",
    "RequestStore",
    "RequestToolRef",
    "RequestWithdrawBody",
    "SessionVerifier",
    "SkippedCall",
    "StaleRequestError",
    "StaticAddressResolver",
    "Verdict",
    "YoloLedger",
    "YoloSwitch",
    "confirmation_rule_for",
    "expiry_dispatch",
    "expiry_job_payload",
    "interrupt_on_for",
    "policy_for",
    "read_yes_no",
    "record_pause",
    "register_policy",
    "register_requests",
    "registered_policies",
]
