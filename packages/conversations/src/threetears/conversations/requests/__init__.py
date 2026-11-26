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
from threetears.conversations.requests.channels import (
    DeliveryChannel,
    DeliveryRefused,
    Notice,
    channel_class,
    delivery_body,
    notice_body,
    register_channel,
)
from threetears.conversations.requests.delivery import (
    DeliverySender,
    RequestEvent,
    RequestListener,
    StreamChannel,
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
from threetears.conversations.requests.stream import Authenticate, stream_app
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
    "Authenticate",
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
    "DeliveryChannel",
    "DeliveryRefused",
    "DeliverySender",
    "DeliveryStatus",
    "HeldCallRunner",
    "MemoryRequestStore",
    "NatsAuditSink",
    "NewRequest",
    "Notice",
    "OnTimeout",
    "Recipient",
    "RequestAnswersCollection",
    "RequestBroker",
    "RequestDeliveriesCollection",
    "RequestEvent",
    "RequestEventBody",
    "RequestKind",
    "RequestListener",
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
    "StreamChannel",
    "Verdict",
    "YoloLedger",
    "YoloSwitch",
    "channel_class",
    "confirmation_rule_for",
    "delivery_body",
    "expiry_dispatch",
    "expiry_job_payload",
    "interrupt_on_for",
    "notice_body",
    "policy_for",
    "read_yes_no",
    "record_pause",
    "register_channel",
    "register_policy",
    "register_requests",
    "registered_policies",
    "stream_app",
]
