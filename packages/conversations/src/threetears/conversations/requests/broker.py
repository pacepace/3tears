"""
the request broker: record, deliver, answer, settle, withdraw, expire.

:class:`RequestBroker` is the one place a request changes. it runs in the
consumer's own process, against the consumer's own store; the hub runs the same
class behind its NATS subjects.

a request's life does not end when it settles. a question can be reopened by
an addressee (:meth:`RequestBroker.reopen`, :meth:`RequestBroker.revise`):
it is pending again under a new ``revision`` with fresh answers, its old
answers kept. any request can be closed by a party to it
(:meth:`RequestBroker.close`): done with it, with a note. the app's own fields
(``details``) change through :meth:`RequestBroker.update_details`.

what it never does: run a tool, touch a LangGraph checkpoint, or add anything
to a graph. a settled request comes back with a *resume value* -- exactly what
the consumer passes to ``Command(resume=...)`` on its own graph. for a stock
``HumanInTheLoopMiddleware`` pause that is ``{interrupt_id: {"decisions":
[...]}}``. a held call (an approval with nothing paused) is the one case where
something runs on approval, and it runs through the consumer's own
:class:`HeldCallRunner`, at most once.

every change is a compare-and-set on the row's version, re-read and re-decided
when it loses, so any number of workers may call any method at once.

**joining a caller's transaction.** :meth:`RequestBroker.record` and
:meth:`RequestBroker.answer` take ``within``, a
:class:`~threetears.core.collections.CallerTransaction` the caller opened: the
request's rows are written on its connection and commit or roll back with the
caller's own, and the audit events and the listeners' events are held until it
commits (``after_commit``), so a rolled-back caller announces nothing. the store
is handed ``conn=within.conn`` only when ``within`` is given; without it every
store call is made exactly as before, with no ``conn``, so a store written before
the parameter existed keeps working for every caller that does not pass ``within``.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol
from uuid import UUID, uuid7

from threetears.conversations.requests.addresses import AddressResolver
from threetears.conversations.requests.audit import (
    EVENT_REQUEST_ANSWERED,
    EVENT_REQUEST_APPROVED,
    EVENT_REQUEST_CLOSED,
    EVENT_REQUEST_CREATED,
    EVENT_REQUEST_DENIED,
    EVENT_REQUEST_EXPIRED,
    EVENT_REQUEST_FAILED,
    EVENT_REQUEST_REOPENED,
    EVENT_REQUEST_STOPPED,
    EVENT_REQUEST_TAKEN,
    EVENT_REQUEST_WITHDRAWN,
    AuditSink,
    legacy_decided_events,
    legacy_requested_event,
    request_event,
)
from threetears.conversations.requests.channels import EventKind, Notice, notice_body
from threetears.conversations.requests.delivery import RequestEvent, RequestListener
from threetears.conversations.requests.identity import Answerer, AnswererVerifier
from threetears.conversations.requests.inboxes import Inboxes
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
    TakenBack,
)
from threetears.conversations.requests.policies import policy_for
from threetears.conversations.requests.store import (
    DuplicatePendingError,
    RequestStore,
    StaleRequestError,
    StoredNotice,
    may_be_claimed,
)
from threetears.conversations.requests.words import read_yes_no
from threetears.conversations.requests.yolo import YoloLedger, YoloSwitch
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.observe import contain, get_logger

__all__ = [
    "AnswerResult",
    "HeldCallRunner",
    "RequestBroker",
]

log = get_logger(__name__)

#: who holds an old copy while it is ended, and how long at most: it is looked at again when that process dies
_ENDING: Final[str] = "ending-what-nobody-took"
_ENDING_TAKES: Final[timedelta] = timedelta(minutes=1)

#: how many times a settle re-reads after losing a compare-and-set before it gives up.
_SETTLE_ATTEMPTS: Final[int] = 8

#: the reject message a paused call gets when nobody answered in time.
_TIMEOUT_MESSAGE: Final[str] = "No answer came in time, so the call was not run."

#: the reject message a paused call gets when its asker took the request back.
_WITHDRAWN_MESSAGE: Final[str] = "The request was withdrawn, so the call was not run."

#: the first word of what an asker was told when nothing was heard: once its question lands, it is told that too.
_SILENCES: Final[frozenset[str]] = frozenset({"waiting", "stuck"})

#: decision types an approval answer may carry.
_DECISION_TYPES: Final[frozenset[str]] = frozenset({"approve", "edit", "reject", "respond"})


def _joined(within: CallerTransaction | None) -> dict[str, Any]:
    """
    the keywords a store call takes for a caller's transaction: ``conn`` only when there is one.

    no ``conn`` at all, rather than ``conn=None``, when ``within`` is absent: a store written before the
    parameter existed is then called exactly as it always was.

    :param within: the caller's transaction, or ``None``
    :ptype within: CallerTransaction | None
    :return: ``{"conn": within.conn}``, or ``{}``
    :rtype: dict[str, Any]
    """
    return {} if within is None else {"conn": within.conn}


def _with_notice(notice: StoredNotice | None) -> dict[str, Any]:
    """
    the keyword a store call takes for the asker's notice: absent when there is none, as :func:`_joined` is.

    :param notice: what to store with the write, or ``None``
    :ptype notice: StoredNotice | None
    :return: ``{"notice": notice}``, or ``{}``
    :rtype: dict[str, Any]
    """
    return {} if notice is None else {"notice": notice}


def _with_read(read: Delivery | None) -> dict[str, Any]:
    """
    the keyword a store call takes for the copy an answer was given from: absent when there is none, as :func:`_joined` is.

    :param read: the copy marked read, or ``None``
    :ptype read: Delivery | None
    :return: ``{"read": read}``, or ``{}``
    :rtype: dict[str, Any]
    """
    return {} if read is None else {"read": read}


def _as_read(row: Delivery, now: datetime) -> Delivery:
    """
    a copy as its reader's having read it leaves it. its ``version`` stays the one it was read from the store at.

    :param row: the copy
    :ptype row: Delivery
    :param now: when it was read
    :ptype now: datetime
    :return: the changed copy
    :rtype: Delivery
    """
    return replace(
        row,
        status=DeliveryStatus.READ,
        date_sent=row.date_sent or now,
        date_read=row.date_read or now,
        confirm_by=None,
        look_at=None,
        told=None,
    )


def _delivery_rows(request: ConversationRequest, now: datetime, look_at: datetime | None) -> list[Delivery]:
    """
    one pending delivery row for each recipient of a new request.

    :param request: the request
    :ptype request: ConversationRequest
    :param now: when it is recorded
    :ptype now: datetime
    :param look_at: when to look at them if nobody has them by then, or ``None`` for never
    :ptype look_at: datetime | None
    :return: the rows
    :rtype: list[Delivery]
    """
    return [
        Delivery(
            customer_id=request.customer_id,
            request_id=request.request_id,
            recipient=recipient.address,
            status=DeliveryStatus.PENDING,
            claimed_by=None,
            channel=None,
            date_claimed=None,
            date_sent=None,
            date_read=None,
            failure=None,
            version=now,
            conversation_id=request.conversation_id,
            recipient_customer_id=request.customer_id,
            needs_answer=request.kind is not RequestKind.MESSAGE,
            # a plain message may wait as long as it likes; a notice is looked at in case its reader has left
            look_at=look_at if request.kind is not RequestKind.MESSAGE or request.notice is not None else None,
        )
        for recipient in request.recipients
    ]


def _waits(row: Delivery) -> bool:
    """
    whether a copy is still to be read, and not failed.

    :param row: the copy
    :ptype row: Delivery
    :return: whether
    :rtype: bool
    """
    return row.status not in (DeliveryStatus.READ, DeliveryStatus.FAILED)


def _sent_to(request: ConversationRequest, recipient: Address) -> Address:
    """
    the address on a request that named a recipient.

    :param request: the request
    :ptype request: ConversationRequest
    :param recipient: whose copy
    :ptype recipient: Address
    :return: the address; the recipient's own when the request names none
    :rtype: Address
    """
    return next((item.via for item in request.recipients if item.address == recipient), recipient)


def _refused_duplicate(exc: DuplicatePendingError) -> RequestRefused:
    """
    ``duplicate_pending``, naming the pending request that holds the key when the store could read it back.

    :param exc: the store's refusal
    :ptype exc: DuplicatePendingError
    :return: the refusal to raise
    :rtype: RequestRefused
    """
    holder = exc.existing_request_id
    message = (
        f"request {holder} with the same dedupe key is still pending"
        if holder is not None
        else "a request with the same dedupe key was pending, and settled before it could be named; try again"
    )
    return RequestRefused("duplicate_pending", message, existing_request_id=holder)


async def _once_committed(within: CallerTransaction | None, step: Callable[[], Awaitable[None]]) -> None:
    """
    run ``step`` now, or, inside a caller's transaction, once it has committed; never after a rollback.

    :param within: the caller's transaction, or ``None``
    :ptype within: CallerTransaction | None
    :param step: what announces the change
    :ptype step: Callable[[], Awaitable[None]]
    :return: nothing
    :rtype: None
    """
    if within is None:
        await step()
    else:
        within.after_commit(step)


class HeldCallRunner(Protocol):
    """the consumer's side of a held call: is it stale, run it once, post the result.

    the broker calls :meth:`run` at most once per request, after the approval is
    stamped. it never retries: a run that failed may still have had effects.
    """

    async def is_stale(self, request: ConversationRequest) -> bool:
        """
        whether what the call would replace has changed since it was held.

        :param request: the held call; ``made_against`` is what it saw
        :ptype request: ConversationRequest
        :return: ``True`` when stale: it may then only be declined
        :rtype: bool
        """
        ...

    async def run(self, request: ConversationRequest) -> Any:
        """
        run the held call through the consumer's own tool runner.

        :param request: the approved held call; ``payload.action_requests[0]`` is the call
        :ptype request: ConversationRequest
        :return: the call's result, handed to :meth:`post_result`
        :rtype: Any
        """
        ...

    async def post_result(self, request: ConversationRequest, result: Any, failure: BaseException | None) -> None:
        """
        post the run's outcome back to the conversation.

        :param request: the held call
        :ptype request: ConversationRequest
        :param result: what :meth:`run` returned, or ``None`` when it raised
        :ptype result: Any
        :param failure: what :meth:`run` raised, or ``None``
        :ptype failure: BaseException | None
        :return: nothing
        :rtype: None
        """
        ...


@dataclass(frozen=True)
class AnswerResult:
    """what an answer, a withdrawal or an expiry did.

    :ivar request: the request as it now stands
    :ivar settled: whether the request is now decided
    :ivar resume: the value for ``Command(resume=...)`` once settled with a paused turn behind it, else ``None``
    :ivar answer: the answer stored, if one was
    :ivar ambiguous: the typed words read as neither yes nor no; nothing changed
    :ivar ran: a held call ran (or was attempted) because of this answer
    """

    request: ConversationRequest
    settled: bool
    resume: Any = None
    answer: Answer | None = None
    ambiguous: bool = False
    ran: bool = False


def _now() -> datetime:
    """
    the current UTC instant.

    :return: now
    :rtype: datetime
    """
    return datetime.now(UTC)


def resume_value(request: ConversationRequest) -> Any:
    """
    the value a settled request resumes its paused turn with.

    an approval resumes the stock middleware with ``{"decisions": [...]}``; a
    question or message with ``{"request_id", "status", "answers"}``. keyed by
    the interrupt id when the request has one, so ``Command(resume=...)``
    resumes exactly that interrupt. a held call and a pending request resume
    nothing, nor does a reopened request (``revision`` above 0): its paused turn
    resumed when it first settled, and a second resume would replay it.

    :param request: the request
    :ptype request: ConversationRequest
    :return: the resume value, or ``None``
    :rtype: Any
    """
    if request.is_open or request.held or request.outcome is None or request.revision > 0:
        return None
    if request.kind is RequestKind.APPROVAL:
        value: Any = {"decisions": [dict(item) for item in request.outcome.get("decisions") or ()]}
    else:
        value = {
            "request_id": str(request.request_id),
            "status": request.status.value,
            "answers": list(request.outcome.get("answers") or ()),
        }
    return {request.interrupt_id: value} if request.interrupt_id else value


class RequestBroker:
    """records requests and turns answers into settled requests and resume values.

    :param store: where requests live
    :ptype store: RequestStore
    :param resolver: expands groups and checks who fills an address
    :ptype resolver: AddressResolver
    :param verifier: proves who answers
    :ptype verifier: AnswererVerifier
    :param audit: where audit events go, or ``None`` for none
    :ptype audit: AuditSink | None
    :param held_runner: the consumer's held-call runner; held calls are refused without one
    :ptype held_runner: HeldCallRunner | None
    :param legacy_events: also emit the ``security.exploit.approval.*`` names (for one release)
    :ptype legacy_events: bool
    :param clock: the time source
    :ptype clock: Callable[[], datetime]
    :param listeners: who hears what happens to each request (``delivery.RequestEvent``: a
        ``DeliverySender`` sends deliveries and notices); more join with :meth:`add_listener`
    :ptype listeners: Sequence[RequestListener]
    :param stores_notices_for: which askers are told of answers by a stored message, or ``None`` for none
    :ptype stores_notices_for: Callable[[Address], bool] | None
    :param inboxes: what the app says of the inboxes its agents work, or ``None`` when it has none
    :ptype inboxes: Inboxes | None
    :param max_handovers: how many times a copy is handed over without being read before it has failed, or ``None``
        for no such limit
    :ptype max_handovers: int | None
    :param waiting_after: how long a copy waits before :meth:`silent` names it, or ``None`` for never
    :ptype waiting_after: timedelta | None
    :param stuck_after: how long whoever has a question may be silent before :meth:`silent` names it, or ``None`` for never
    :ptype stuck_after: timedelta | None
    """

    def __init__(
        self,
        *,
        store: RequestStore,
        resolver: AddressResolver,
        verifier: AnswererVerifier,
        audit: AuditSink | None = None,
        held_runner: HeldCallRunner | None = None,
        legacy_events: bool = True,
        clock: Callable[[], datetime] = _now,
        listeners: Sequence[RequestListener] = (),
        stores_notices_for: Callable[[Address], bool] | None = None,
        inboxes: Inboxes | None = None,
        max_handovers: int | None = None,
        waiting_after: timedelta | None = None,
        stuck_after: timedelta | None = None,
    ) -> None:
        """
        keep the collaborators.

        :param store: where requests live
        :ptype store: RequestStore
        :param resolver: expands groups and checks who fills an address
        :ptype resolver: AddressResolver
        :param verifier: proves who answers
        :ptype verifier: AnswererVerifier
        :param audit: where audit events go
        :ptype audit: AuditSink | None
        :param held_runner: the consumer's held-call runner
        :ptype held_runner: HeldCallRunner | None
        :param legacy_events: also emit the old approval event names
        :ptype legacy_events: bool
        :param clock: the time source
        :ptype clock: Callable[[], datetime]
        :param listeners: who hears what happens to each request
        :ptype listeners: Sequence[RequestListener]
        :param stores_notices_for: which askers are told of answers by a stored message, or ``None`` for none
        :ptype stores_notices_for: Callable[[Address], bool] | None
        :param inboxes: what the app says of its inboxes
        :ptype inboxes: Inboxes | None
        :param max_handovers: how many times a copy is handed over without being read
        :ptype max_handovers: int | None
        :param waiting_after: how long a copy waits before it is named silent
        :ptype waiting_after: timedelta | None
        :param stuck_after: how long whoever has a question may be silent
        :ptype stuck_after: timedelta | None
        """
        self._max_handovers = max_handovers
        self._waiting_after = waiting_after
        self._stuck_after = stuck_after
        self._store = store
        self._inboxes = inboxes
        self._resolver = resolver
        self._verifier = verifier
        self._audit = audit
        self._held_runner = held_runner
        self._legacy_events = legacy_events
        self._clock = clock
        self._stores_notices_for = stores_notices_for
        # replaced whole: an event fanned out to the listeners never sees one join under it
        self._listeners: tuple[RequestListener, ...] = tuple(listeners)

    def add_listener(self, listener: RequestListener) -> None:
        """
        let one more listener hear what happens to each request.

        :param listener: the listener
        :ptype listener: RequestListener
        :return: nothing
        :rtype: None
        """
        self._listeners = (*self._listeners, listener)

    async def _announce(self, event: RequestEvent) -> None:
        """
        hand one event to every listener; a listener that fails is contained, never the broker's caller's problem.

        :param event: what happened
        :ptype event: RequestEvent
        :return: nothing
        :rtype: None
        """
        for listener in list(self._listeners):
            try:
                await listener.on_event(event)
            except Exception as exc:  # noqa: BLE001 -- the request stands; a listener's failure is recorded
                contain(
                    exc,
                    log=log,
                    what="a request listener failed",
                    extra={"request_id": str(event.request.request_id), "event": event.kind},
                )

    # ------------------------------------------------------------------ record

    async def record(self, new: NewRequest, *, within: CallerTransaction | None = None) -> ConversationRequest:
        """
        record a request and one delivery row per recipient.

        groups are expanded now and the expansion is stored. a message is stored
        already ``sent``: it takes no answer.

        :param new: what to record
        :ptype new: NewRequest
        :param within: a transaction the caller opened, for the request to commit or roll back with; its events
            are announced once it commits. ``None`` writes and announces at once, as always
        :ptype within: CallerTransaction | None
        :return: the stored request
        :rtype: ConversationRequest
        :raises RequestRefused: for a request that could never settle (see the codes in the design note);
            ``duplicate_pending`` when its ``dedupe_key`` is held by a pending request, named in
            ``existing_request_id``; ``not_your_inbox`` when ``asker_inbox`` is not one the asker works
        """
        now = self._clock()
        if new.asker_inbox is not None:
            works = self._works if new.asker.is_agent else self._resolver.fills
            if not self.is_inbox(new.asker_inbox) or not await works(new.customer_id, new.asker_inbox, new.asker):
                raise RequestRefused("not_your_inbox", f"{new.asker} does not work {new.asker_inbox}")
        request = await self._build(new, now)
        deliveries = _delivery_rows(request, now, self._look_at_waiting(now))
        try:
            await self._store.insert(request, deliveries, **_joined(within))
        except DuplicatePendingError as exc:
            raise _refused_duplicate(exc) from exc
        except StaleRequestError as exc:
            raise RequestRefused("request_exists", f"request {request.request_id} is already recorded") from exc

        async def announce() -> None:
            await self._emit(
                request_event(event_type=EVENT_REQUEST_CREATED, request=request, now=now, by=request.asker)
            )
            if request.kind is RequestKind.APPROVAL and self._legacy_events:
                await self._emit(legacy_requested_event(request=request, now=now))
            await self._announce(
                RequestEvent(kind="recorded", request=request, deliveries=tuple(deliveries), by=request.asker)
            )
            log.info(
                "conversation request recorded",
                extra={
                    "request_id": str(request.request_id),
                    "kind": request.kind.value,
                    "status": request.status.value,
                },
            )

        await _once_committed(within, announce)
        return request

    async def record_auto_approved(
        self,
        ledger: YoloLedger,
        *,
        customer_id: UUID,
        asker: Address,
        yolo: YoloSwitch,
        conversation_id: UUID | None = None,
    ) -> list[ConversationRequest]:
        """
        record every call yolo let through this turn, as approvals auto-approved by yolo.

        each skipped call becomes an ``approved`` approval marked ``auto_approved``
        with ``yolo_by`` naming who turned yolo on, audited as created and
        approved. the ledger is emptied.

        :param ledger: the turn's skipped calls
        :ptype ledger: YoloLedger
        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param asker: the agent whose calls they were
        :ptype asker: Address
        :param yolo: the conversation's switch when the calls were skipped
        :ptype yolo: YoloSwitch
        :param conversation_id: the conversation
        :ptype conversation_id: UUID | None
        :return: the stored approvals
        :rtype: list[ConversationRequest]
        :raises RequestRefused: ``yolo_off`` when the switch is off: nothing could have been skipped
        """
        if yolo.by is None:
            raise RequestRefused("yolo_off", "yolo is off, so no call was auto-approved")
        stored: list[ConversationRequest] = []
        for call in ledger.take():
            now = self._clock()
            to = tuple(Address.parse(text) for text in call.rule.to) or (yolo.by,)
            request = ConversationRequest(
                customer_id=customer_id,
                request_id=uuid7(),
                kind=RequestKind.APPROVAL,
                status=RequestStatus.APPROVED,
                asker=asker,
                to=to,
                recipients=(),
                policy=call.rule.policy,
                policy_args=dict(call.rule.policy_args),
                answer_shape=AnswerShape(type=AnswerShapeType.APPROVE_REJECT),
                payload={
                    "action_requests": [{"name": call.name, "args": dict(call.args)}],
                    "review_configs": [
                        {"action_name": call.name, "allowed_decisions": list(call.rule.allowed_decisions)}
                    ],
                    "request": {"kind": RequestKind.APPROVAL.value, "tool_call_id": call.tool_call_id},
                },
                conversation_id=conversation_id,
                interrupt_id=None,
                allow_agent_approvers=call.rule.allow_agent_approvers,
                never_skippable=False,
                details={},
                held=False,
                made_against=None,
                outcome={"decisions": [{"type": "approve"}]},
                auto_approved=True,
                yolo_by=yolo.by,
                expires_at=None,
                on_timeout=OnTimeout.DENY,
                settled_by=str(yolo.by),
                date_settled=now,
                date_created=now,
                version=now,
            )
            await self._store.insert(request, ())
            await self._emit(request_event(event_type=EVENT_REQUEST_CREATED, request=request, now=now, by=asker))
            await self._emit(
                request_event(
                    event_type=EVENT_REQUEST_APPROVED, request=request, now=now, by=yolo.by, decision="approve"
                )
            )
            if self._legacy_events:
                for event in legacy_decided_events(
                    request=request, now=now, by=yolo.by, decisions=[{"type": "approve"}]
                ):
                    await self._emit(event)
            stored.append(request)
        return stored

    async def _build(
        self, new: NewRequest, now: datetime, *, recipients: tuple[Recipient, ...] | None = None
    ) -> ConversationRequest:
        """
        check a new request and build its stored form, groups expanded.

        :param new: what to record
        :ptype new: NewRequest
        :param now: the record instant
        :ptype now: datetime
        :param recipients: who it reaches, when that is known already; ``None`` asks the app's resolver
        :ptype recipients: tuple[Recipient, ...] | None
        :return: the request to store
        :rtype: ConversationRequest
        :raises RequestRefused: when it could never settle
        """
        if not new.to:
            raise RequestRefused("no_addressees", "a request is addressed to someone")
        if new.held and new.kind is not RequestKind.APPROVAL:
            raise RequestRefused("held_needs_approval", "only an approval can hold a call")
        if new.held and self._held_runner is None:
            raise RequestRefused("held_needs_runner", "this broker has no held-call runner")
        if new.held and len(new.payload.get("action_requests") or ()) != 1:
            raise RequestRefused("held_needs_one_call", "a held call stores exactly one action request")
        on_timeout = new.on_timeout or (OnTimeout.DENY if new.kind is RequestKind.APPROVAL else OnTimeout.EXPIRE)
        if on_timeout is OnTimeout.APPROVE and new.kind is RequestKind.APPROVAL:
            raise RequestRefused("timeout_cannot_approve", "an approval needs someone to say yes")
        if new.expires_at is not None and new.expires_at <= now:
            raise RequestRefused("already_expired", "expires_at is not in the future")
        if new.dedupe_key is not None and new.kind is RequestKind.MESSAGE:
            raise RequestRefused("dedupe_needs_answer", "a message is never pending, so a dedupe key holds nothing")
        shape = new.answer_shape or AnswerShape(
            type={
                RequestKind.APPROVAL: AnswerShapeType.APPROVE_REJECT,
                RequestKind.QUESTION: AnswerShapeType.TEXT,
                RequestKind.MESSAGE: AnswerShapeType.NONE,
            }[new.kind]
        )
        _check_shape_fits_kind(new.kind, shape)
        if recipients is None:
            recipients = await self._expand(new)
        if not recipients:
            raise RequestRefused("no_recipients", "the addresses reach nobody")
        request_id = new.request_id or uuid7()
        payload: dict[str, Any] = {
            "action_requests": list(new.payload.get("action_requests") or ()),
            "review_configs": list(new.payload.get("review_configs") or ()),
        }
        payload.update({key: value for key, value in new.payload.items() if key not in payload})
        payload["request"] = {
            "request_id": str(request_id),  # convert at border: the payload is the JSON an interrupt carries
            "kind": new.kind.value,
            "to": [str(address) for address in new.to],
            "text": new.text,
            "answer_shape": shape.to_json(),
            "held": new.held,
            "expires_at": new.expires_at.isoformat() if new.expires_at else None,
        }
        if new.wakes is not None:
            payload["request"]["wakes"] = new.wakes
        is_message = new.kind is RequestKind.MESSAGE
        request = ConversationRequest(
            customer_id=new.customer_id,
            request_id=request_id,
            kind=new.kind,
            status=RequestStatus.SENT if is_message else RequestStatus.PENDING,
            asker=new.asker,
            to=tuple(new.to),
            recipients=recipients,
            policy=new.policy,
            policy_args=dict(new.policy_args),
            answer_shape=shape,
            payload=payload,
            conversation_id=new.conversation_id,
            interrupt_id=new.interrupt_id,
            allow_agent_approvers=new.allow_agent_approvers,
            never_skippable=new.never_skippable,
            details=dict(new.details),
            held=new.held,
            made_against=new.made_against,
            outcome={"answers": []} if is_message else None,
            auto_approved=False,
            yolo_by=None,
            expires_at=new.expires_at,
            on_timeout=on_timeout,
            settled_by=str(new.asker) if is_message else None,
            date_settled=now if is_message else None,
            date_created=now,
            version=now,
            closers=tuple(new.closers),
            dedupe_key=new.dedupe_key,
            asker_inbox=new.asker_inbox,
        )
        policy_for(request.policy, request.policy_args).check_request(request)
        return request

    async def _expand(self, new: NewRequest) -> tuple[Recipient, ...]:
        """
        expand every address into recipients, each recipient once.

        :param new: what to record
        :ptype new: NewRequest
        :return: the recipients, in the order first reached
        :rtype: tuple[Recipient, ...]
        """
        found: dict[Address, Recipient] = {}
        for address in new.to:
            inbox = self.is_inbox(address)
            if new.to_each and inbox and self._inboxes is not None:
                working = await self._inboxes.agents_of(new.customer_id, address)
                reaches: Sequence[Address] = [agent for agent in working if agent != new.asker]
            else:
                reaches = await self._resolver.expand(new.customer_id, address)
            for reached in reaches:
                found.setdefault(reached, Recipient(address=reached, via=address, inbox=inbox))
        return tuple(found.values())

    # ------------------------------------------------------------------ answer

    async def answer(
        self,
        customer_id: UUID,
        request_id: UUID,
        proof: object,
        *,
        decisions: Sequence[Mapping[str, Any]] | None = None,
        value: Any = None,
        text: str | None = None,
        details: Mapping[str, Any] | None = None,
        handover: int | None = None,
        within: CallerTransaction | None = None,
    ) -> AnswerResult:
        """
        take one answer, and settle the request if its policy says so.

        with ``within`` the request is read, answered and settled on the caller's transaction, and the audit and
        listener events wait for its commit. a request found overdue is expired on the caller's transaction too
        (it can be the caller's own uncommitted row), so the expiry stands only if the caller commits; one that
        rolls back leaves it to :meth:`expire_due`. a held call is refused: it runs once, and its effects could not
        roll back with the caller.

        give ``decisions`` (an approval's HITL decisions), ``value`` (a question's
        answer) or ``text`` (typed words, read as the shape needs). words that read
        as neither yes nor no change nothing and come back ``ambiguous``. ``details``
        is the app's own part of the answer, stored whole with it; under a ``details``
        shape it may be the whole answer.

        an agent answers what came to an inbox with the ``handover`` number it came with, and only while it still has
        it: one that went back to the inbox is another agent's to answer. the copy is marked read in the answer's own
        write, so the two stand or fall together: an answer refused, or rolled back with the caller's transaction,
        leaves the copy unread and still the agent's.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param proof: the door's proof of who answers, for the verifier
        :ptype proof: object
        :param decisions: HITL decisions, one per action
        :ptype decisions: Sequence[Mapping[str, Any]] | None
        :param value: a question's answer
        :ptype value: Any
        :param text: typed words
        :ptype text: str | None
        :param details: the app's own part of the answer
        :ptype details: Mapping[str, Any] | None
        :param handover: the hand-over number the answerer was given the request with; needed for one from an inbox
        :ptype handover: int | None
        :param within: a transaction the caller opened, for the answer and the settle to commit or roll back with;
            ``None`` writes and announces at once, as always
        :ptype within: CallerTransaction | None
        :return: what the answer did
        :rtype: AnswerResult
        :raises RequestRefused: ``not_found``, ``not_pending``, ``no_answer_expected``, ``asker_cannot_answer``,
            ``agent_cannot_approve``, ``not_an_addressee``, ``answer_does_not_fit``, ``stale_call``,
            ``already_answered``, ``edit_needs_single_approver``, ``held_in_transaction``, ``handover_needed``,
            ``old_handover``, or the verifier's ``answerer_unproved``
        """
        request = await self._require(customer_id, request_id, within=within)
        if within is not None and request.held:
            raise RequestRefused(
                "held_in_transaction", "a held call runs once and cannot roll back with a caller's transaction"
            )
        answerer = await self._verifier.verify(proof, request)
        now = self._clock()
        if request.is_open and request.expires_at is not None and request.expires_at <= now:
            await self._expire(customer_id, request_id, within=within)
            raise RequestRefused("not_pending", "the request ran out of time")
        if request.kind is RequestKind.MESSAGE:
            raise RequestRefused("no_answer_expected", "a message takes no answer")
        if request.is_closed:
            raise RequestRefused("closed", "the request was closed; reopen it to answer")
        if not request.is_open:
            raise RequestRefused("not_pending", f"the request is {request.status.value}")
        self._check_answerer(request, answerer)
        taken = await self._taken_copy(request, answerer.address, handover)
        fills = taken.recipient if taken is not None else await self._fills(request, answerer.address)
        normalized_decisions: tuple[Mapping[str, Any], ...] | None = None
        stored_value: Any = None
        if request.kind is RequestKind.APPROVAL:
            normalized_decisions = _approval_decisions(request, decisions, value, text)
            if normalized_decisions is None:
                return AnswerResult(request=request, settled=False, ambiguous=True)
            await self._check_held(request, normalized_decisions)
        else:
            stored_value, ambiguous = _answer_to(request, value, text, details)
            if ambiguous:
                return AnswerResult(request=request, settled=False, ambiguous=True)
        policy_for(request.policy, request.policy_args).check_answer(request, normalized_decisions)
        answer = Answer(
            customer_id=customer_id,
            request_id=request_id,
            answer_id=uuid7(),
            answerer=answerer.address,
            fills=fills,
            proved_by=answerer.proved_by,
            decisions=normalized_decisions,
            value=stored_value,
            text=text,
            date_created=now,
            revision=request.revision,
            details=dict(details or {}),
        )
        notice = await self._notice("answered", request, now=now, by=answerer.address, answer=answer)
        await self._keep_answer(answer, notice, taken, within=within)
        first = normalized_decisions[0].get("type") if normalized_decisions else None

        async def announce() -> None:
            await self._emit(
                request_event(
                    event_type=EVENT_REQUEST_ANSWERED,
                    request=request,
                    now=now,
                    by=answerer.address,
                    decision=str(first) if first is not None else None,
                )
            )
            await self._announce(
                RequestEvent(kind="answered", request=request, answer=answer, by=answerer.address, notice=notice)
            )

        await _once_committed(within, announce)
        return await self._settle(customer_id, request_id, answer, within=within)

    async def answer_typed_reply(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        proof: object,
        text: str,
    ) -> AnswerResult | None:
        """
        answer the conversation's oldest open request that typed words can answer.

        the door for a channel where a person simply replies. approvals and
        yes/no questions are answered by :func:`~threetears.conversations.requests.words.read_yes_no`;
        a text question takes the words whole. ``None`` means nothing here was
        waiting for words, and the reply is an ordinary message.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation the words arrived in
        :ptype conversation_id: UUID
        :param proof: the door's proof of who typed
        :ptype proof: object
        :param text: the words
        :ptype text: str
        :return: what the answer did, or ``None`` when nothing was waiting
        :rtype: AnswerResult | None
        """
        typed = (AnswerShapeType.APPROVE_REJECT, AnswerShapeType.YES_NO, AnswerShapeType.TEXT)
        waiting = [
            request
            for request in await self._store.open_requests(customer_id, conversation_id)
            if request.answer_shape.type in typed and not request.held
        ]
        result: AnswerResult | None = None
        if waiting:
            result = await self.answer(customer_id, waiting[0].request_id, proof, text=text)
        return result

    def _check_answerer(self, request: ConversationRequest, answerer: Answerer) -> None:
        """
        refuse the asker, and an agent approving where agents may not.

        :param request: the request
        :ptype request: ConversationRequest
        :param answerer: the proved answerer
        :ptype answerer: Answerer
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``asker_cannot_answer`` or ``agent_cannot_approve``
        """
        if answerer.address == request.asker:
            raise RequestRefused("asker_cannot_answer", "nobody answers their own request")
        if request.kind is RequestKind.APPROVAL and answerer.address.is_agent and not request.allow_agent_approvers:
            raise RequestRefused("agent_cannot_approve", "this approval is for people")

    def is_inbox(self, address: Address) -> bool:
        """
        whether an address is one of the app's inboxes: each message sent to it is taken by one agent working it.

        :param address: any address
        :ptype address: Address
        :return: whether; never, for an app that names none
        :rtype: bool
        """
        return self._inboxes is not None and self._inboxes.names_inbox(address)

    async def _may_work(self, customer_id: UUID, inbox: Address, agent: Address) -> bool:
        """
        whether the app lets an agent take from an inbox and answer for it, asked now.

        :param customer_id: the agent's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param agent: the agent
        :ptype agent: Address
        :return: whether
        :rtype: bool
        """
        return self._inboxes is not None and await self._inboxes.may_work(customer_id, inbox, agent)

    async def _works(self, customer_id: UUID, inbox: Address, agent: Address) -> bool:
        """
        whether an agent is there and may work an inbox: what it has of it is its own only while both hold.

        :param customer_id: the agent's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param agent: the agent
        :ptype agent: Address
        :return: whether
        :rtype: bool
        """
        return (
            self._inboxes is not None
            and not await self._inboxes.is_gone(customer_id, agent)
            and await self._inboxes.may_work(customer_id, inbox, agent)
        )

    async def may_receive(self, request: ConversationRequest, recipient: Address) -> bool:
        """
        whether a recipient may still be handed its copy: an agent sent one as a worker of an inbox must still work it.

        :param request: the request
        :ptype request: ConversationRequest
        :param recipient: whose copy
        :ptype recipient: Address
        :return: whether; always, for a recipient reached any other way
        :rtype: bool
        """
        via = _sent_to(request, recipient)
        if not recipient.is_agent or not self.is_inbox(via):
            return True
        return await self._may_work(request.customer_id, via, recipient)

    async def may_still_send(self, request: ConversationRequest, recipient: Address) -> bool:
        """
        whether who sent a request may still send to the inbox this copy of it waits in, asked of the app now.

        :param request: the request
        :ptype request: ConversationRequest
        :param recipient: whose copy
        :ptype recipient: Address
        :return: whether; always, for a copy sent to no inbox, and for what the broker itself tells an asker
        :rtype: bool
        """
        via = _sent_to(request, recipient)
        if self._inboxes is None or not self.is_inbox(via) or request.notice is not None:
            return True
        return await self._inboxes.may_send(request, via)

    async def held_back(self, request: ConversationRequest, reader: Address) -> str | None:
        """
        why a waiting message is not handed over now, asked of the app.

        :param request: the message
        :ptype request: ConversationRequest
        :param reader: who would be handed it
        :ptype reader: Address
        :return: a word for why, or ``None`` when it may go
        :rtype: str | None
        """
        return None if self._inboxes is None else await self._inboxes.holds_back(request, reader)

    def handed_over_too_often(self, delivery: Delivery) -> bool:
        """
        whether a copy just claimed was handed over as often as it may be, and never read.

        :param delivery: the copy, as claimed
        :ptype delivery: Delivery
        :return: whether
        :rtype: bool
        """
        return self._max_handovers is not None and delivery.attempts > self._max_handovers

    async def _taken_copy(self, request: ConversationRequest, who: Address, handover: int | None) -> Delivery | None:
        """
        the inbox's copy an agent answers from, when it answers from one.

        :param request: the request
        :ptype request: ConversationRequest
        :param who: who answers
        :ptype who: Address
        :param handover: the hand-over number it names
        :ptype handover: int | None
        :return: the copy; ``None`` when it answers under an address of its own
        :rtype: Delivery | None
        :raises RequestRefused: ``handover_needed`` or ``old_handover`` when what it names is not what it has;
            ``not_an_addressee`` when it no longer works the inbox
        """
        if handover is None and (self._inboxes is None or not who.is_agent):
            return None
        rows = await self._store.deliveries(request.customer_id, request.request_id)
        taken = [row for row in rows if row.taken_by == who]
        for row in taken:
            if row.handover == handover:
                if not await self._works(row.read_in, row.recipient, who):
                    raise RequestRefused("not_an_addressee", f"{who} no longer works {row.recipient}")
                return row
        own = next((row for row in rows if row.recipient == who), None)
        if handover is None and taken and own is None:
            raise RequestRefused("handover_needed", "an answer for an inbox names the hand-over number it came with")
        if handover is not None and (own is None or own.handover != handover):
            raise RequestRefused("old_handover", "the request was handed over again since, or is not yours")
        return None

    async def _keep_answer(
        self,
        answer: Answer,
        notice: StoredNotice | None,
        taken: Delivery | None,
        *,
        within: CallerTransaction | None,
    ) -> None:
        """
        store an answer, with its asker's notice and the reading of the inbox's copy it was given from, all or none.

        :param answer: the answer
        :ptype answer: Answer
        :param notice: what its asker is told of it, or ``None``
        :ptype notice: StoredNotice | None
        :param taken: the inbox's copy it was given from, as read; ``None`` for one given under an address of its own
        :ptype taken: Delivery | None
        :param within: the caller's transaction, or ``None`` for the store's own
        :ptype within: CallerTransaction | None
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``already_answered``; ``old_handover`` when the copy went back to the inbox meanwhile
        :raises StaleRequestError: when every attempt lost its race
        """
        held = taken
        for _ in range(_SETTLE_ATTEMPTS):
            # one already read stays the agent's for good: there is nothing to write, and nothing to lose it to
            read = None if held is None or held.status is DeliveryStatus.READ else _as_read(held, self._clock())
            try:
                stored = await self._store.add_answer(
                    answer, **_joined(within), **_with_notice(notice), **_with_read(read)
                )
            except StaleRequestError:
                if taken is None:
                    raise
                # confirmed, read or given back as we wrote: judged from what it is now
                held = await self._delivery(taken.customer_id, taken.request_id, taken.recipient)
                if held is None or (held.taken_by, held.handover) != (taken.taken_by, taken.handover):
                    raise RequestRefused("old_handover", "the request went back to its inbox") from None
                continue
            if not stored:
                raise RequestRefused("already_answered", f"{answer.answerer} has answered this request")
            return
        raise StaleRequestError(f"the copy of request {answer.request_id} kept changing while it was answered")

    async def _fills(self, request: ConversationRequest, answerer: Address) -> Address:
        """
        the address on the request the answerer answers under.

        a recorded recipient is matched by identity (groups were expanded when
        the request was sent); a ``right:`` recipient is checked live. an agent reached through an inbox must
        still work it. working an inbox is not having its message: :meth:`_taken_copy` finds one an agent has.

        :param request: the request
        :ptype request: ConversationRequest
        :param answerer: who answers
        :ptype answerer: Address
        :return: the address it fills
        :rtype: Address
        :raises RequestRefused: ``not_an_addressee`` when it fills none
        """
        for recipient in request.recipients:
            if recipient.address == answerer and await self.may_receive(request, answerer):
                return recipient.via
        for recipient in request.recipients:
            if recipient.address.kind is not AddressKind.RIGHT:
                continue
            if answerer.is_agent and self.is_inbox(recipient.address):
                continue
            if await self._resolver.fills(request.customer_id, recipient.address, answerer):
                return recipient.via
        raise RequestRefused("not_an_addressee", f"{answerer} is not one of the request's addressees")

    async def _check_held(self, request: ConversationRequest, decisions: Sequence[Mapping[str, Any]]) -> None:
        """
        refuse approving a held call that has gone stale.

        :param request: the request
        :ptype request: ConversationRequest
        :param decisions: the answer's decisions
        :ptype decisions: Sequence[Mapping[str, Any]]
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``stale_call`` for an approval of a stale held call; ``held_no_edit`` for an edit
        """
        if not request.held or self._held_runner is None:
            return
        kinds = {item.get("type") for item in decisions}
        if "edit" in kinds:
            raise RequestRefused("held_no_edit", "a held call is approved or declined as it stands")
        if "approve" in kinds and await self._held_runner.is_stale(request):
            raise RequestRefused("stale_call", "what this call would change has changed; it can only be declined")

    async def _settle(
        self, customer_id: UUID, request_id: UUID, answer: Answer, *, within: CallerTransaction | None = None
    ) -> AnswerResult:
        """
        let the policy read every answer, and stamp the request if it is decided.

        a lost compare-and-set re-reads and decides again; a request another
        worker settled first comes back as it stands.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param answer: the answer just stored
        :ptype answer: Answer
        :param within: the caller's transaction the answer joined, read and written on; ``None`` for the store's own
        :ptype within: CallerTransaction | None
        :return: what the answer did
        :rtype: AnswerResult
        :raises StaleRequestError: when every attempt lost its race
        """
        for _ in range(_SETTLE_ATTEMPTS):
            request = await self._require(customer_id, request_id, within=within)
            if not request.is_open:
                return AnswerResult(request=request, settled=True, answer=answer)
            answers = _current(request, await self._store.answers(customer_id, request_id, **_joined(within)))
            verdict = policy_for(request.policy, request.policy_args).decide(request, answers)
            if not verdict.settled or verdict.status is None:
                return AnswerResult(request=request, settled=False, answer=answer)
            now = self._clock()
            outcome: dict[str, Any] = (
                {"decisions": [dict(item) for item in verdict.decisions]}
                if verdict.decisions is not None
                else {"answers": [item.to_json() for item in verdict.answers]}
            )
            changed = replace(
                request,
                status=verdict.status,
                outcome=outcome,
                settled_by=str(answer.answerer),
                date_settled=now,
                version=now,
            )
            notice = await self._notice("settled", changed, now=now, by=answer.answerer, answer=answer)
            try:
                stored = await self._store.replace(
                    changed, expected=request.version, **_joined(within), **_with_notice(notice)
                )
            except StaleRequestError:
                log.info("a request changed while it settled; deciding again", extra={"request_id": str(request_id)})
                continue

            async def announce(
                stored: ConversationRequest = stored, now: datetime = now, notice: StoredNotice | None = notice
            ) -> None:
                await self._after_settled(stored, by=answer.answerer, now=now, answer=answer, notice=notice)

            await _once_committed(within, announce)
            ran = False
            if stored.held and stored.status is RequestStatus.APPROVED:
                await self._run_held(stored)
                ran = True
            return AnswerResult(request=stored, settled=True, resume=resume_value(stored), answer=answer, ran=ran)
        raise StaleRequestError(f"request {request_id} kept changing while it settled")

    async def _notice(
        self,
        event: EventKind,
        request: ConversationRequest,
        *,
        now: datetime,
        by: Address | None,
        answer: Answer | None = None,
        failure: str | None = None,
        text: str | None = None,
        about: Mapping[str, Any] | None = None,
    ) -> StoredNotice | None:
        """
        what the asker is told of its request, as a message to store with the change it tells of.

        a message like any other: it waits for the asker, is delivered in its conversation's order and is confirmed.
        the body a live notice carries is kept in the block of the payload only the broker writes, so no asker can send one.

        :param event: what happened
        :ptype event: EventKind
        :param request: the request as it stands after it
        :ptype request: ConversationRequest
        :param now: when
        :ptype now: datetime
        :param by: who did it, or ``None`` for the system
        :ptype by: Address | None
        :param answer: the answer given, if one was
        :ptype answer: Answer | None
        :param failure: why it could not be delivered, when it could not
        :ptype failure: str | None
        :return: the message and its delivery row; ``None`` when nothing is stored for this asker, or the asker did it
        :rtype: StoredNotice | None
        """
        asker = request.asker
        if self._stores_notices_for is None or by == asker or not self._stores_notices_for(asker):
            return None
        told = await self._told_of(request)
        notice = Notice(
            to=asker, event=event, request=request, answer=answer, by=by, failure=failure, about=about or {}
        )
        fills = answer.fills if answer is not None and self.is_inbox(answer.fills) else None
        return await self._stored(request, notice, told, now=now, text=text, asker_inbox=fills)

    async def _stored(
        self,
        request: ConversationRequest,
        notice: Notice,
        to: Address,
        *,
        now: datetime,
        text: str | None = None,
        asker_inbox: Address | None = None,
    ) -> StoredNotice:
        """
        a notice as the message it is stored as.

        :param request: the request it is about
        :ptype request: ConversationRequest
        :param notice: the notice
        :ptype notice: Notice
        :param to: who it goes to
        :ptype to: Address
        :param now: when
        :ptype now: datetime
        :param text: its words; the answer's, or the event's name, when ``None``
        :ptype text: str | None
        :param asker_inbox: the inbox whoever did it spoke as
        :ptype asker_inbox: Address | None
        :return: the message and its delivery row
        :rtype: StoredNotice
        """
        body = notice_body(notice)
        return await self._stored_body(
            request.customer_id,
            to,
            body,
            now=now,
            by=notice.by or request.asker,
            text=text or str(body["answer"] or body["event"]),
            conversation_id=request.conversation_id,
            asker_inbox=asker_inbox,
        )

    async def _stored_body(
        self,
        customer_id: UUID,
        to: Address,
        body: Mapping[str, Any],
        *,
        now: datetime,
        by: Address,
        text: str,
        conversation_id: UUID | None,
        asker_inbox: Address | None = None,
    ) -> StoredNotice:
        """
        a notice's body as the message it is stored as.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param to: who it goes to
        :ptype to: Address
        :param body: the body a live notice would carry; ``wakes`` is in it
        :ptype body: Mapping[str, Any]
        :param now: when
        :ptype now: datetime
        :param by: who did what it tells
        :ptype by: Address
        :param text: its words
        :ptype text: str
        :param conversation_id: the conversation
        :ptype conversation_id: UUID | None
        :param asker_inbox: the inbox ``by`` spoke as
        :ptype asker_inbox: Address | None
        :return: the message and its delivery row
        :rtype: StoredNotice
        """
        message = await self._build(
            NewRequest(
                customer_id=customer_id,
                kind=RequestKind.MESSAGE,
                asker=by,
                to=[to],
                text=text,
                conversation_id=conversation_id,
                asker_inbox=asker_inbox,
                wakes=bool(body["wakes"]),
            ),
            now,
            # named here, never looked up: an app that no longer knows the asker must not stop its request settling
            recipients=(Recipient(address=to, via=to, inbox=self.is_inbox(to)),),
        )
        block = {**message.payload["request"], "notice": dict(body)}
        message = replace(message, payload={**message.payload, "request": block})
        return StoredNotice(request=message, deliveries=tuple(_delivery_rows(message, now, self._look_at_waiting(now))))

    def _look_at_waiting(self, now: datetime) -> datetime | None:
        """
        when to look at a copy that starts to wait now.

        :param now: now
        :ptype now: datetime
        :return: when, or ``None`` for never
        :rtype: datetime | None
        """
        return None if self._waiting_after is None else now + self._waiting_after

    def _look_at_held(self, row: Delivery, now: datetime) -> datetime | None:
        """
        when to look at a copy whose receiver was last heard of now. one that expects no answer is not looked at.

        :param row: the copy
        :ptype row: Delivery
        :param now: now
        :ptype now: datetime
        :return: when, or ``None`` for never
        :rtype: datetime | None
        """
        return now + self._stuck_after if self._stuck_after is not None and row.asks else None

    async def _told_of(self, request: ConversationRequest) -> Address:
        """
        who is told of a request's answer: the asker, or the inbox it asked from once it no longer works that inbox.

        an app that cannot say leaves it the asker's: an answer already stored must still settle its request.

        :param request: the request
        :ptype request: ConversationRequest
        :return: the address
        :rtype: Address
        """
        inbox = request.asker_inbox
        if inbox is None or not request.asker.is_agent or not self.is_inbox(inbox):  # a person is told in person
            return request.asker
        try:
            works = await self._may_work(request.customer_id, inbox, request.asker)
        except Exception as exc:  # noqa: BLE001 -- recorded; not knowing is not a no
            extra = {"request_id": str(request.request_id)}
            contain(exc, log=log, what="could not ask whether an asker still works its inbox", extra=extra)
            return request.asker
        return request.asker if works else inbox

    async def _after_settled(
        self,
        request: ConversationRequest,
        *,
        by: Address | None,
        now: datetime,
        answer: Answer | None = None,
        notice: StoredNotice | None = None,
    ) -> None:
        """
        audit a settled request, and announce it.

        :param request: the settled request
        :ptype request: ConversationRequest
        :param by: whose answer settled it, or ``None`` for the system
        :ptype by: Address | None
        :param now: when
        :ptype now: datetime
        :param answer: the answer that settled it, when one did
        :ptype answer: Answer | None
        :param notice: what was stored for the asker with it
        :ptype notice: StoredNotice | None
        :return: nothing
        :rtype: None
        """
        kind: EventKind = (
            "expired"
            if request.status is RequestStatus.EXPIRED
            else "withdrawn"
            if request.status is RequestStatus.WITHDRAWN
            else "stopped"
            if request.status is RequestStatus.STOPPED
            else "settled"
        )
        await self._announce(RequestEvent(kind=kind, request=request, answer=answer, by=by, notice=notice))
        denied = request.status in (RequestStatus.DENIED, RequestStatus.EXPIRED, RequestStatus.WITHDRAWN)
        if request.status is RequestStatus.EXPIRED:
            await self._emit(request_event(event_type=EVENT_REQUEST_EXPIRED, request=request, now=now, by=by))
        elif request.status is RequestStatus.WITHDRAWN:
            await self._emit(request_event(event_type=EVENT_REQUEST_WITHDRAWN, request=request, now=now, by=by))
        elif request.status is RequestStatus.STOPPED:
            await self._emit(request_event(event_type=EVENT_REQUEST_STOPPED, request=request, now=now, by=by))
        else:
            await self._emit(
                request_event(
                    event_type=EVENT_REQUEST_DENIED if denied else EVENT_REQUEST_APPROVED,
                    request=request,
                    now=now,
                    by=by,
                    decision="reject" if denied else "approve",
                )
            )
        if request.kind is RequestKind.APPROVAL and self._legacy_events and request.outcome is not None:
            decisions = list(request.outcome.get("decisions") or ())
            for event in legacy_decided_events(request=request, now=now, by=by, decisions=decisions):
                await self._emit(event)

    async def _run_held(self, request: ConversationRequest) -> None:
        """
        run an approved held call once and post what happened.

        the request is already stamped approved, so no second approval reaches
        here. a run that raised is reported, never retried.

        :param request: the approved held call
        :ptype request: ConversationRequest
        :return: nothing
        :rtype: None
        """
        runner = self._held_runner
        if runner is None:
            return
        result: Any = None
        failure: BaseException | None = None
        try:
            result = await runner.run(request)
        except Exception as exc:
            # the call ran once and failed; it may still have had effects, so it is reported
            # to the conversation through post_result and never run again.
            contain(exc, log=log, what="held call failed", extra={"request_id": str(request.request_id)})
            failure = exc
        await runner.post_result(request, result, failure)

    # ---------------------------------------------------------- withdraw, expire

    async def withdraw(self, customer_id: UUID, request_id: UUID, *, by: Address) -> AnswerResult:
        """
        take a pending request back. only its asker may.

        unsent deliveries are closed so no sender sends it. a paused turn behind
        it resumes with a reject (approval) or a ``withdrawn`` status (question).

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param by: who withdraws
        :ptype by: Address
        :return: the withdrawn request and its resume value
        :rtype: AnswerResult
        :raises RequestRefused: ``not_found``, ``not_the_asker`` or ``not_pending``
        """
        request = await self._require(customer_id, request_id)
        if by != request.asker:
            raise RequestRefused("not_the_asker", "only the asker withdraws a request")
        result = await self._close(customer_id, request_id, status=RequestStatus.WITHDRAWN, message=_WITHDRAWN_MESSAGE)
        await self._recall(result.request, "withdrawn")
        await self._tell_holders(result.request, "withdrawn", by=by)
        return result

    async def take_back(self, customer_id: UUID, request_id: UUID, *, by: Address) -> TakenBack:
        """
        take back what one sent, whatever its kind, as far as that can still be done.

        a question or an approval still open is withdrawn, and whoever has it is told. no copy that was not read is handed
        over again. asked twice it says the same twice.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the message, question or approval
        :ptype request_id: UUID
        :param by: who takes it back
        :ptype by: Address
        :return: what came of it
        :rtype: TakenBack
        :raises RequestRefused: ``not_found`` or ``not_the_asker``
        """
        request = await self._require(customer_id, request_id)
        if by != request.asker:
            raise RequestRefused("not_the_asker", "only whoever sent a message takes it back")
        if request.is_open:
            try:
                await self.withdraw(customer_id, request_id, by=by)
            except RequestRefused as refused:
                if refused.code != "not_pending":  # answered as it was withdrawn: then it landed, which its copies say
                    raise
        rows = await self._recall(request, "withdrawn", sent_too=True)
        if any(row.status is DeliveryStatus.READ for row in rows):
            return TakenBack.LANDED
        given = any(row.attempts or row.date_sent is not None or row.date_claimed is not None for row in rows)
        return TakenBack.UNKNOWN if given else TakenBack.TAKEN_BACK

    async def stop(
        self, customer_id: UUID, request_id: UUID, *, by: Address, why: str, tell: bool = True
    ) -> ConversationRequest:
        """
        end a request because somebody in charge says so. who may is the app's rule.

        an open question or approval is settled ``stopped`` and never opened again, and a turn paused on it resumes with a
        reject (approval) or that status (question). whatever its kind, no copy that was not read is handed over again.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param by: who stops it
        :ptype by: Address
        :param why: why, for the asker and whoever has it
        :ptype why: str
        :param tell: whether they are told; not, when the caller tells them once for a whole conversation
        :ptype tell: bool
        :return: the request as it now stands
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_found``
        """
        request = await self._require(customer_id, request_id)
        waited = any(_waits(row) for row in await self._store.deliveries(customer_id, request_id))
        was_open = request.is_open
        if was_open:
            try:
                result = await self._close(
                    customer_id,
                    request_id,
                    status=RequestStatus.STOPPED,
                    message=why,
                    by=by,
                    about={"why": why} if tell else None,
                    tell=tell,
                )
                request = result.request
            except RequestRefused as refused:
                if refused.code != "not_pending":  # answered as it was stopped: the answer stands
                    raise
                return await self._require(customer_id, request_id)
        await self._recall(request, "stopped", sent_too=True)
        if was_open and tell:
            await self._tell_holders(request, "stopped", by=by, about={"why": why})
        elif waited and not was_open:
            if tell:
                await self.tell(request, "stopped", by=by, about={"why": why})
            await self._emit(request_event(event_type=EVENT_REQUEST_STOPPED, request=request, now=self._clock(), by=by))
        return request

    async def _recall(self, request: ConversationRequest, failure: str, *, sent_too: bool = False) -> list[Delivery]:
        """
        see to it that no copy still on its way is handed over again.

        :param request: the request
        :ptype request: ConversationRequest
        :param failure: why, recorded on each
        :ptype failure: str
        :param sent_too: also those that reached a receiver and were not read
        :ptype sent_too: bool
        :return: every copy as it now stands
        :rtype: list[Delivery]
        """
        on_its_way = {DeliveryStatus.PENDING, DeliveryStatus.CLAIMED} | ({DeliveryStatus.SENT} if sent_too else set())
        rows: list[Delivery] = []
        for _ in range(_SETTLE_ATTEMPTS):
            rows = await self._store.deliveries(request.customer_id, request.request_id)
            lost = False
            for index, row in enumerate(rows):
                if row.status not in on_its_way:
                    continue
                now = self._clock()
                failed = replace(
                    row, status=DeliveryStatus.FAILED, failure=failure, confirm_by=None, look_at=None, version=now
                )
                try:
                    rows[index] = await self._store.replace_delivery(failed, expected=row.version)
                except StaleRequestError:
                    lost = True
            if not lost:
                break
            log.info("a copy moved while it was called back", extra={"request_id": str(request.request_id)})
        return rows

    async def _tell_holders(
        self, request: ConversationRequest, event: EventKind, *, by: Address, about: Mapping[str, Any] | None = None
    ) -> None:
        """
        tell each agent that has a request and was to answer it that it is over.

        :param request: the request as it stands
        :ptype request: ConversationRequest
        :param event: how it ended
        :ptype event: EventKind
        :param by: who ended it; not told
        :ptype by: Address
        :param about: more the event says
        :ptype about: Mapping[str, Any] | None
        :return: nothing
        :rtype: None
        """
        if request.kind is RequestKind.MESSAGE or self._stores_notices_for is None:
            return
        for row in await self._store.deliveries(request.customer_id, request.request_id):
            told = row.date_sent is not None and self._stores_notices_for(row.reader)
            if told and row.reader not in (by, request.asker):
                await self.tell(request, event, to=row.reader, by=by, about=about)

    async def tell(
        self,
        request: ConversationRequest,
        event: EventKind,
        *,
        to: Address | None = None,
        by: Address | None = None,
        text: str | None = None,
        about: Mapping[str, Any] | None = None,
    ) -> bool:
        """
        store what somebody is told of a request, and announce it. it changes nothing of the request.

        :param request: the request
        :ptype request: ConversationRequest
        :param event: what happened
        :ptype event: EventKind
        :param to: who is told; the asker when ``None``
        :ptype to: Address | None
        :param by: who did it, or ``None`` for the system; never told of what they did themselves
        :ptype by: Address | None
        :param text: its words; the event's name when ``None``
        :ptype text: str | None
        :param about: more the event says
        :ptype about: Mapping[str, Any] | None
        :return: whether it was stored: not for who did it, nor for an asker notices are not stored for
        :rtype: bool
        """
        now = self._clock()
        if to is None or to == request.asker:
            notice = await self._notice(event, request, now=now, by=by, text=text, about=about)
        elif to == by:
            notice = None
        else:
            told = Notice(to=to, event=event, request=request, by=by, about=about or {})
            notice = await self._stored(request, told, to, now=now, text=text)
        return await self._keep_notice(notice)

    async def tell_of_conversation(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        event: EventKind,
        *,
        to: Address,
        by: Address,
        text: str | None = None,
        about: Mapping[str, Any] | None = None,
        wakes: bool = False,
    ) -> None:
        """
        store what somebody is told of a whole conversation, and announce it.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param event: what happened
        :ptype event: EventKind
        :param to: who is told
        :ptype to: Address
        :param by: who did it
        :ptype by: Address
        :param text: its words; the event's name when ``None``
        :ptype text: str | None
        :param about: more the event says
        :ptype about: Mapping[str, Any] | None
        :param wakes: whether it wakes them
        :ptype wakes: bool
        :return: nothing
        :rtype: None
        """
        body: dict[str, Any] = {
            "type": "notice",
            "event": event,
            "to": str(to),
            "by": str(by),
            "conversation_id": str(conversation_id),  # convert at border: a notice's body is JSON
            "wakes": wakes,
            **(about or {}),
        }
        await self._keep_notice(
            await self._stored_body(
                customer_id, to, body, now=self._clock(), by=by, text=text or event, conversation_id=conversation_id
            )
        )

    async def _keep_notice(self, notice: StoredNotice | None) -> bool:
        """
        store a notice that goes with no other change, and announce it.

        :param notice: the notice, or ``None`` for none
        :ptype notice: StoredNotice | None
        :return: whether there was one
        :rtype: bool
        """
        if notice is None:
            return False
        await self._store.insert(notice.request, list(notice.deliveries))
        await self._announce(RequestEvent(kind="recorded", request=notice.request, deliveries=notice.deliveries))
        return True

    async def expire(self, customer_id: UUID, request_id: UUID) -> AnswerResult:
        """
        apply a due request's ``on_timeout`` through the same settle path an answer takes.

        ``deny`` settles an approval denied (every action rejected); ``expire``
        settles it expired; ``approve`` settles a question answered with what it
        has. a request already settled comes back as it stands.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: what the expiry did
        :rtype: AnswerResult
        :raises RequestRefused: ``not_found``, or ``not_due`` before its time
        """
        return await self._expire(customer_id, request_id, within=None)

    async def _expire(self, customer_id: UUID, request_id: UUID, *, within: CallerTransaction | None) -> AnswerResult:
        """
        :meth:`expire`, read and written on a caller's transaction when there is one.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param within: the caller's transaction, or ``None`` for the store's own
        :ptype within: CallerTransaction | None
        :return: what the expiry did
        :rtype: AnswerResult
        :raises RequestRefused: ``not_found``, or ``not_due`` before its time
        """
        request = await self._require(customer_id, request_id, within=within)
        if not request.is_open:
            return AnswerResult(request=request, settled=True, resume=resume_value(request))
        if request.expires_at is None or request.expires_at > self._clock():
            raise RequestRefused("not_due", "the request has not run out of time")
        status = {
            OnTimeout.DENY: RequestStatus.DENIED,
            OnTimeout.EXPIRE: RequestStatus.EXPIRED,
            OnTimeout.APPROVE: RequestStatus.ANSWERED,
        }[request.on_timeout]
        return await self._close(customer_id, request_id, status=status, message=_TIMEOUT_MESSAGE, within=within)

    async def expire_due(self, *, limit: int = 100) -> list[AnswerResult]:
        """
        expire every request past its time; the sweep for a consumer without scheduled-jobs.

        :param limit: the most to expire in one sweep
        :ptype limit: int
        :return: what each expiry did
        :rtype: list[AnswerResult]
        """
        results: list[AnswerResult] = []
        for request in await self._store.due(self._clock(), limit):
            try:
                results.append(await self.expire(request.customer_id, request.request_id))
            except (RequestRefused, StaleRequestError) as lost:  # somebody settled it as it ran out
                log.info("a due request moved", extra={"request_id": str(request.request_id), "why": str(lost)})
        return results

    async def forget_words(self, older_than: timedelta, *, limit: int = 100, keep: Collection[str] = ()) -> int:
        """
        take away what was written in requests that settled long ago, and in their answers, the oldest first.

        who asked, whom, when and what came of it stay. an open request keeps its words however old it is, and so does a
        message nobody has been given yet. a question whose words are gone is not opened again.

        :param older_than: how long words are kept once a request has settled
        :ptype older_than: timedelta
        :param limit: the most requests to change in one sweep
        :ptype limit: int
        :param keep: the fields of a payload that hold no words, by the app that wrote them
        :ptype keep: Collection[str]
        :return: how many it changed
        :rtype: int
        """
        now = self._clock()
        return len(await self._store.forget_words(now - older_than, limit, now=now, keep=keep))

    async def end_unread(self, older_than: timedelta, *, limit: int = 100) -> int:
        """
        end the messages somebody was never given in all that time: each such copy has failed, and the sender is told.

        a sender is told once no copy may still be read, and not of a topic's message that others did read. a question ends
        by its own deadline instead.

        :param older_than: how long a message may wait
        :ptype older_than: timedelta
        :param limit: the most messages to end in one sweep
        :ptype limit: int
        :return: how many copies it ended
        :rtype: int
        """
        ended = 0
        failure = f"nobody took it in {older_than.days} days"
        for request in await self._store.unread_messages(self._clock() - older_than, limit):
            for row in await self._store.deliveries(request.customer_id, request.request_id):
                if row.status is not DeliveryStatus.PENDING:  # one on its way is read, or comes back
                    continue
                now = self._clock()
                claimed = replace(
                    row,
                    status=DeliveryStatus.CLAIMED,
                    claimed_by=_ENDING,
                    date_claimed=now,
                    confirm_by=now + _ENDING_TAKES,
                    version=now,
                )
                try:
                    held = await self._store.replace_delivery(claimed, expected=row.version)
                    await self.mark_failed(held, failure=failure, tell=request)
                    ended += 1
                except (StaleRequestError, RequestRefused) as taken:
                    log.info("an old message was taken after all", extra={"why": type(taken).__name__})
        return ended

    async def forget_if_unread(
        self, request: ConversationRequest, older_than: timedelta, *, keep: Collection[str] = ()
    ) -> bool:
        """
        take away the words of a question that just ran out of time, when it is old and nobody ever read it.

        words are else kept from the day a request settled, and this one has been kept as long already.

        :param request: the question
        :ptype request: ConversationRequest
        :param older_than: how long words are kept
        :ptype older_than: timedelta
        :param keep: the fields of a payload that hold no words, by the app that wrote them
        :ptype keep: Collection[str]
        :return: whether they went
        :rtype: bool
        """
        now = self._clock()
        if request.is_open or request.date_words_gone is not None or request.date_created > now - older_than:
            return False
        copies = await self._store.deliveries(request.customer_id, request.request_id)
        if any(copy.date_read is not None for copy in copies):
            return False
        return await self._store.forget_words_of(request, now=now, keep=keep) is not None

    async def _close(
        self,
        customer_id: UUID,
        request_id: UUID,
        *,
        status: RequestStatus,
        message: str,
        within: CallerTransaction | None = None,
        by: Address | None = None,
        about: Mapping[str, Any] | None = None,
        tell: bool = True,
    ) -> AnswerResult:
        """
        settle a pending request without an answer: withdrawn, timed out or stopped.

        with ``within`` it is read and written on the caller's transaction, and announced once that commits.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param status: the final status
        :ptype status: RequestStatus
        :param message: the reject message a paused approval resumes with
        :ptype message: str
        :param within: the caller's transaction, or ``None`` for the store's own
        :ptype within: CallerTransaction | None
        :param by: who stopped it; a withdrawal is its asker's, and a timeout nobody's
        :ptype by: Address | None
        :param about: more that its asker is told
        :ptype about: Mapping[str, Any] | None
        :param tell: whether its asker is told
        :ptype tell: bool
        :return: the closed request and its resume value
        :rtype: AnswerResult
        :raises RequestRefused: ``not_pending`` when it was already settled by someone else's write
        :raises StaleRequestError: when every attempt lost its race
        """
        for _ in range(_SETTLE_ATTEMPTS):
            request = await self._require(customer_id, request_id, within=within)
            if not request.is_open:
                raise RequestRefused("not_pending", f"the request is {request.status.value}")
            now = self._clock()
            answers = _current(request, await self._store.answers(customer_id, request_id, **_joined(within)))
            outcome: dict[str, Any]
            if request.kind is RequestKind.APPROVAL:
                outcome = {"decisions": [{"type": "reject", "message": message}] * request.action_count}
            else:
                outcome = {"answers": [item.to_json() for item in answers]}
            closer = request.asker if status is RequestStatus.WITHDRAWN else by
            settled_by = SETTLED_BY_TIMEOUT if closer is None else str(closer)
            changed = replace(
                request, status=status, outcome=outcome, settled_by=settled_by, date_settled=now, version=now
            )
            event: EventKind = "settled"
            if status is RequestStatus.EXPIRED:
                event = "expired"
            elif status is RequestStatus.STOPPED:
                event = "stopped"
            notice = await self._notice(event, changed, now=now, by=closer, about=about) if tell else None
            try:
                stored = await self._store.replace(
                    changed, expected=request.version, **_joined(within), **_with_notice(notice)
                )
            except StaleRequestError:
                log.info("a request changed while it closed; deciding again", extra={"request_id": str(request_id)})
                continue

            async def announce(
                stored: ConversationRequest = stored,
                now: datetime = now,
                by: Address | None = closer,
                notice: StoredNotice | None = notice,
            ) -> None:
                await self._after_settled(stored, by=by, now=now, notice=notice)

            await _once_committed(within, announce)
            return AnswerResult(request=stored, settled=True, resume=resume_value(stored))
        raise StaleRequestError(f"request {request_id} kept changing while it closed")

    # ------------------------------------------------------ after it settles

    async def update_details(
        self,
        customer_id: UUID,
        request_id: UUID,
        changes: Mapping[str, Any],
        *,
        by: Address,
    ) -> ConversationRequest:
        """
        change the app's own fields of a request, whatever its status.

        ``changes`` is merged into ``details``: a key set to ``None`` is removed. who
        may change them is the app's rule (they are its fields); the broker keeps the
        change whole against a concurrent one with the same compare-and-set as every
        other change.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param changes: the keys to set, or to remove with ``None``
        :ptype changes: Mapping[str, Any]
        :param by: who changes them, for the log
        :ptype by: Address
        :return: the request as stored
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_found``
        :raises StaleRequestError: when every attempt lost its race
        """
        for _ in range(_SETTLE_ATTEMPTS):
            request = await self._require(customer_id, request_id)
            details = {**request.details, **changes}
            details = {key: value for key, value in details.items() if value is not None}
            try:
                stored = await self._store.replace(
                    replace(request, details=details, version=self._clock()), expected=request.version
                )
            except StaleRequestError:
                log.info("a request changed while its details did; trying again", extra={"request_id": str(request_id)})
                continue
            log.info(
                "conversation request details changed",
                extra={"request_id": str(request_id), "by": str(by), "keys": sorted(changes)},
            )
            return stored
        raise StaleRequestError(f"request {request_id} kept changing while its details changed")

    async def reopen(
        self, customer_id: UUID, request_id: UUID, proof: object, *, handover: int | None = None
    ) -> AnswerResult:
        """
        open a settled question again, or take back a close; only an addressee may.

        a settled question goes back to ``pending`` under the next ``revision``: every
        addressee answers again (the old answers stay, under their revision), and its
        paused turn is not resumed a second time (:func:`resume_value`). a closed request
        is no longer closed. an approval is never reopened: its decision may already have
        run a tool. a message takes no answer to reopen.

        what came to an inbox is reopened by the agent that has it, naming the ``handover`` number it came with, as it
        is answered: working the inbox is not enough to clear another agent's answer.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param proof: the door's proof of who reopens, for the verifier
        :ptype proof: object
        :param handover: the hand-over number the agent was given the request with; needed for one from an inbox
        :ptype handover: int | None
        :return: the request as it now stands (not settled)
        :rtype: AnswerResult
        :raises RequestRefused: ``not_found``, ``not_reopenable`` (an approval or a message, or its words are gone), ``not_settled``
            (pending and not closed: nothing to reopen), ``duplicate_pending`` (its ``dedupe_key`` is held by a
            request recorded since it settled or closed, named in ``existing_request_id``), ``asker_cannot_answer``,
            ``not_an_addressee``, ``handover_needed``, ``old_handover``, or the verifier's ``answerer_unproved``
        :raises StaleRequestError: when every attempt lost its race
        """
        request = await self._require(customer_id, request_id)
        by = await self._check_reopener(request, proof, handover)
        return await self._reopen(customer_id, request_id, by)

    async def _check_reopener(self, request: ConversationRequest, proof: object, handover: int | None) -> Address:
        """
        who reopens a request, refused unless they may. nothing is written.

        :param request: the request
        :ptype request: ConversationRequest
        :param proof: the door's proof of who reopens, for the verifier
        :ptype proof: object
        :param handover: the hand-over number they name
        :ptype handover: int | None
        :return: their address
        :rtype: Address
        :raises RequestRefused: :meth:`reopen`'s refusals of who asks, and of what kind of request
        """
        answerer = await self._verifier.verify(proof, request)
        if request.kind is not RequestKind.QUESTION:
            raise RequestRefused("not_reopenable", f"a {request.kind.value} is final once settled")
        if request.date_words_gone is not None:
            raise RequestRefused("not_reopenable", "it settled so long ago that its words are gone: ask again")
        self._check_answerer(request, answerer)
        if await self._taken_copy(request, answerer.address, handover) is None:
            await self._fills(request, answerer.address)
        return answerer.address

    async def _reopen(self, customer_id: UUID, request_id: UUID, by: Address) -> AnswerResult:
        """
        open a settled or closed request again, for someone who may.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param by: who reopens it
        :ptype by: Address
        :return: the request as it now stands (not settled)
        :rtype: AnswerResult
        :raises RequestRefused: ``not_settled``, ``stopped`` or ``duplicate_pending``
        :raises StaleRequestError: when every attempt lost its race
        """
        for _ in range(_SETTLE_ATTEMPTS):
            request = await self._require(customer_id, request_id)
            if request.is_open and not request.is_closed:
                raise RequestRefused("not_settled", "the request is pending: answer it")
            if request.status is RequestStatus.STOPPED:
                raise RequestRefused("stopped", "the request was stopped: ask again")
            now = self._clock()
            changed = replace(request, closed_by=None, date_closed=None, close_note=None, version=now)
            if not request.is_open:
                changed = replace(
                    changed,
                    status=RequestStatus.PENDING,
                    outcome=None,
                    settled_by=None,
                    date_settled=None,
                    revision=request.revision + 1,
                )
            try:
                stored = await self._store.replace(changed, expected=request.version)
            except DuplicatePendingError as exc:
                # a DuplicatePendingError is a StaleRequestError, but no re-read frees the key: refuse, never retry
                raise _refused_duplicate(exc) from exc
            except StaleRequestError:
                log.info("a request changed while it reopened; deciding again", extra={"request_id": str(request_id)})
                continue
            await self._emit(request_event(event_type=EVENT_REQUEST_REOPENED, request=stored, now=now, by=by))
            return AnswerResult(request=stored, settled=False)
        raise StaleRequestError(f"request {request_id} kept changing while it reopened")

    async def revise(
        self,
        customer_id: UUID,
        request_id: UUID,
        proof: object,
        *,
        value: Any = None,
        text: str | None = None,
        details: Mapping[str, Any] | None = None,
        handover: int | None = None,
    ) -> AnswerResult:
        """
        an addressee replaces their answer to a question: reopen it if it is settled, then answer.

        the replaced answer is kept under its revision; the new one is the next
        revision's, and settles it under the request's policy as any answer does. who answers, with what number and
        with what is checked before it is reopened: one refused, or ambiguous, leaves the old answer standing.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param proof: the door's proof of who answers
        :ptype proof: object
        :param value: the new answer
        :ptype value: Any
        :param text: typed words
        :ptype text: str | None
        :param details: the app's own part of the answer
        :ptype details: Mapping[str, Any] | None
        :param handover: the hand-over number the answerer was given the request with; needed for one from an inbox
        :ptype handover: int | None
        :return: what the answer did
        :rtype: AnswerResult
        :raises RequestRefused: :meth:`reopen`'s and :meth:`answer`'s refusals
        """
        request = await self._require(customer_id, request_id)
        if not request.is_open or request.is_closed:
            by = await self._check_reopener(request, proof, handover)
            if request.expires_at is not None and request.expires_at <= self._clock():
                raise RequestRefused("not_pending", "the request's time is over; its answer stands")
            _, ambiguous = _answer_to(request, value, text, details)
            if ambiguous:
                return AnswerResult(request=request, settled=not request.is_open, ambiguous=True)
            await self._reopen(customer_id, request_id, by)
        return await self.answer(
            customer_id, request_id, proof, value=value, text=text, details=details, handover=handover
        )

    async def close(
        self, customer_id: UUID, request_id: UUID, proof: object, *, note: str, handover: int | None = None
    ) -> ConversationRequest:
        """
        mark a request done, with what was done about it. closing again replaces the note.

        closing is apart from settling: a settled request keeps its status and outcome,
        and is also closed. a pending request may be closed when no paused turn waits on
        it (nothing to resume): it then takes no answer, never expires and holds no
        ``dedupe_key``, until it is reopened (a reopen takes the key back, or is refused
        ``duplicate_pending`` when a newer request holds it). a party closes it: the asker,
        an addressee, or one its ``closers`` name. what came to an inbox is closed by the agent that has it, naming the
        ``handover`` number it came with, as it is answered: working the inbox is not enough to end another agent's
        question.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param proof: the door's proof of who closes, for the verifier
        :ptype proof: object
        :param note: what was done about it
        :ptype note: str
        :param handover: the hand-over number the agent was given the request with; needed for one from an inbox
        :ptype handover: int | None
        :return: the closed request
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_found``, ``no_note``, ``not_a_party``, ``handover_needed``, ``old_handover``,
            ``paused_turn_waits``, or the verifier's ``answerer_unproved``
        :raises StaleRequestError: when every attempt lost its race
        """
        words = note.strip()
        if not words:
            raise RequestRefused("no_note", "a close says what was done")
        request = await self._require(customer_id, request_id)
        closer = await self._verifier.verify(proof, request)
        if not await self._is_party(request, closer.address, handover):
            raise RequestRefused("not_a_party", f"{closer.address} is not the asker, an addressee or a closer")
        for _ in range(_SETTLE_ATTEMPTS):
            request = await self._require(customer_id, request_id)
            if request.is_open and request.interrupt_id and not request.held:
                raise RequestRefused("paused_turn_waits", "a paused turn waits on this request: answer or withdraw it")
            now = self._clock()
            changed = replace(request, closed_by=closer.address, date_closed=now, close_note=words, version=now)
            first = request.is_open and not request.is_closed
            about = {"note": words}
            notice = (
                await self._notice("closed", changed, now=now, by=closer.address, text=words, about=about)
                if first
                else None
            )
            try:
                stored = await self._store.replace(changed, expected=request.version, **_with_notice(notice))
            except StaleRequestError:
                log.info("a request changed while it closed; deciding again", extra={"request_id": str(request_id)})
                continue
            await self._emit(request_event(event_type=EVENT_REQUEST_CLOSED, request=stored, now=now, by=closer.address))
            if notice is not None:
                await self._announce(RequestEvent(kind="closed", request=stored, by=closer.address, notice=notice))
            if first and closer.address == stored.asker:
                await self._tell_holders(stored, "closed", by=stored.asker, about=about)
            return stored
        raise StaleRequestError(f"request {request_id} kept changing while it closed")

    async def _is_party(self, request: ConversationRequest, who: Address, handover: int | None) -> bool:
        """
        whether ``who`` is the asker, an addressee, or fills one of the request's closers.

        :param request: the request
        :ptype request: ConversationRequest
        :param who: the would-be closer
        :ptype who: Address
        :param handover: the hand-over number it names
        :ptype handover: int | None
        :return: ``True`` for a party to the request
        :rtype: bool
        :raises RequestRefused: ``handover_needed`` or ``old_handover`` when what it names is not what it has
        """
        if who == request.asker:
            return True
        for address in request.closers:
            if await self._resolver.fills(request.customer_id, address, who):
                return True
        try:
            if await self._taken_copy(request, who, handover) is None:
                await self._fills(request, who)
        except RequestRefused as refused:
            if refused.code != "not_an_addressee":
                raise
            return False
        return True

    # ---------------------------------------------------------------- delivery

    async def claim_delivery(
        self,
        customer_id: UUID,
        request_id: UUID,
        recipient: Address,
        *,
        worker: str,
        confirm_within: timedelta | None = None,
        taken_by: Address | None = None,
    ) -> Delivery | None:
        """
        take one recipient's copy to send. of any number of callers, one wins.

        with ``confirm_within`` the copy stays claimed until :meth:`confirm_delivery` says the receiver has it. a
        claim not confirmed in that time may be taken over by the next caller that passes one, and each such claim
        raises the copy's hand-over number. an inbox's copy claimed again for the agent that had it keeps its number:
        the agent may have the message already, drops the repeat, and must still be able to read and answer it.

        an inbox's copy is taken by one agent, named in ``taken_by``, which the app is asked about here: with no agent,
        or one that may not work the inbox, nothing is taken.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param recipient: whose copy
        :ptype recipient: Address
        :param worker: the sender's id, so a sweep can reopen its claims if it dies
        :ptype worker: str
        :param confirm_within: how long the receiver has to confirm, or ``None`` for a channel that does not
        :ptype confirm_within: timedelta | None
        :param taken_by: the agent an inbox's copy is for; ``None`` for a copy whose recipient reads it itself
        :ptype taken_by: Address | None
        :return: the claimed row, or ``None`` when someone else holds it or it already went
        :rtype: Delivery | None
        """
        row = await self._delivery(customer_id, request_id, recipient)
        result: Delivery | None = None
        now = self._clock()
        free = row is not None and (
            row.status is DeliveryStatus.PENDING if confirm_within is None else may_be_claimed(row, now)
        )
        if row is not None and free and (taken_by is not None or self.is_inbox(recipient)):
            free = (
                taken_by is not None
                and self.is_inbox(recipient)
                and await self._works(row.read_in, recipient, taken_by)
            )
        if row is not None and free:
            again = taken_by is not None and row.status is DeliveryStatus.CLAIMED and row.taken_by == taken_by
            try:
                result = await self._store.replace_delivery(
                    replace(
                        row,
                        status=DeliveryStatus.CLAIMED,
                        claimed_by=worker,
                        date_claimed=now,
                        version=now,
                        handover=row.handover if confirm_within is None or again else row.handover + 1,
                        confirm_by=None if confirm_within is None else now + confirm_within,
                        taken_by=taken_by,
                        attempts=row.attempts + (confirm_within is not None),
                    ),
                    expected=row.version,
                )
            except StaleRequestError:
                result = None
        if result is not None and taken_by is not None and (taken := await self._audited(result)) is not None:
            await self._emit(
                request_event(event_type=EVENT_REQUEST_TAKEN, request=taken, now=self._clock(), by=taken_by)
            )
        if row is not None and result is not None and row.status is DeliveryStatus.CLAIMED:
            log.warning(
                "a delivery was not confirmed in time; it is handed over again",
                extra={
                    "request_id": str(request_id),
                    "recipient": str(recipient),
                    "handover": result.handover,
                    "held_by": row.claimed_by,
                },
            )
        return result

    async def mark_sent(self, delivery: Delivery, *, channel: str | None = None) -> Delivery:
        """
        record that a claimed copy went.

        :param delivery: the row :meth:`claim_delivery` returned
        :ptype delivery: Delivery
        :param channel: where it went
        :ptype channel: str | None
        :return: the row as stored
        :rtype: Delivery
        :raises RequestRefused: ``not_claimed`` when the row is not this claim's any more
        """
        now = self._clock()
        return await self._move(
            delivery,
            from_status=DeliveryStatus.CLAIMED,
            to_status=DeliveryStatus.SENT,
            channel=channel,
            date_sent=now,
            confirm_by=None,
            look_at=self._look_at_held(delivery, now),
        )

    async def confirm_delivery(
        self,
        customer_id: UUID,
        request_id: UUID,
        recipient: Address,
        *,
        handover: int,
        channel: str,
        by: Address | None = None,
    ) -> Delivery | None:
        """
        record that the receiver has a claimed copy, whichever process handed it over.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param recipient: whose copy
        :ptype recipient: Address
        :param handover: the hand-over number the receiver was given with it
        :ptype handover: int
        :param channel: where it went
        :ptype channel: str
        :param by: the agent that says so, when ``recipient`` is an inbox
        :ptype by: Address | None
        :return: the row as stored, the same again when it was confirmed already; ``None`` when there is no such
            copy, or it was handed over again since (that one is confirmed by its own number)
        :rtype: Delivery | None
        """
        row = await self._delivery(customer_id, request_id, recipient)
        if row is not None and row.taken_by != by:
            return None
        if row is not None and row.handover == handover and row.status is DeliveryStatus.CLAIMED:
            try:
                row = await self.mark_sent(row, channel=channel)
            except RequestRefused:  # it moved as we read it: answered from what it is now
                row = await self._delivery(customer_id, request_id, recipient)
        confirmed = (
            row is not None
            and row.taken_by == by
            and row.handover == handover
            and row.status in (DeliveryStatus.SENT, DeliveryStatus.READ)
        )
        return row if confirmed else None

    async def release_delivery(self, delivery: Delivery) -> Delivery:
        """
        give back a claimed copy that did not go, so it is sent again.

        :param delivery: the row :meth:`claim_delivery` returned
        :ptype delivery: Delivery
        :return: the row as stored
        :rtype: Delivery
        :raises RequestRefused: ``not_claimed`` when the row is not this claim's any more
        """
        return await self._move(
            delivery,
            from_status=DeliveryStatus.CLAIMED,
            to_status=DeliveryStatus.PENDING,
            claimed_by=None,
            date_claimed=None,
            confirm_by=None,
            taken_by=None,
            attempts=delivery.attempts - (delivery.confirm_by is not None),
        )

    async def mark_failed(
        self, delivery: Delivery, *, failure: str, tell: ConversationRequest | None = None
    ) -> Delivery:
        """
        record that a claimed copy can never go, and tell its asker when asked to, in the same write.

        the asker hears it once none of the copies may still be read, and is not told of a notice, which it did not send.

        :param delivery: the row :meth:`claim_delivery` returned
        :ptype delivery: Delivery
        :param failure: why
        :ptype failure: str
        :param tell: its request, for the asker to be told; ``None`` to tell nobody
        :ptype tell: ConversationRequest | None
        :return: the row as stored
        :rtype: Delivery
        :raises RequestRefused: ``not_claimed`` when the row is not this claim's any more
        """
        notice = None
        if tell is not None and tell.notice is None and len(tell.recipients) > 1:
            rows = await self._store.deliveries(delivery.customer_id, delivery.request_id)
            others = [row for row in rows if row.recipient != delivery.recipient]
            lost = all(row.status is DeliveryStatus.FAILED for row in others)
        else:
            lost = tell is not None and tell.notice is None
        if tell is not None and lost:
            notice = await self._notice("failed", tell, now=self._clock(), by=None, failure=failure)
        failed = await self._move(
            delivery,
            from_status=DeliveryStatus.CLAIMED,
            to_status=DeliveryStatus.FAILED,
            notice=notice,
            failure=failure,
            confirm_by=None,
            look_at=None,
        )
        if tell is not None:
            await self._emit(request_event(event_type=EVENT_REQUEST_FAILED, request=tell, now=self._clock()))
        if tell is not None and lost:
            await self._announce(RequestEvent(kind="failed", request=tell, notice=notice, failure=failure))
        return failed

    async def _audited(self, delivery: Delivery) -> ConversationRequest | None:
        """
        the request of a copy, when what becomes of the copy is audited.

        :param delivery: the copy
        :ptype delivery: Delivery
        :return: the request, or ``None`` when nothing is audited
        :rtype: ConversationRequest | None
        """
        return None if self._audit is None else await self._store.get(delivery.customer_id, delivery.request_id)

    async def mark_read(
        self,
        customer_id: UUID,
        request_id: UUID,
        recipient: Address,
        *,
        by: Address | None = None,
        handover: int | None = None,
    ) -> Delivery | None:
        """
        record that the recipient read their copy, where a channel can tell.

        whoever asked and was told that it waits, or that its reader is silent, is told that it landed after all.

        an inbox's copy is read by the agent that has it, which names itself and the number it came with.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param recipient: whose copy
        :ptype recipient: Address
        :param by: the agent that read it, when ``recipient`` is an inbox
        :ptype by: Address | None
        :param handover: the hand-over number it came with; needed for an inbox's copy
        :ptype handover: int | None
        :return: the row as stored; ``None`` when there is no row, it had not gone, or it is not the reader's (any more)
        :rtype: Delivery | None
        """
        row = await self._delivery(customer_id, request_id, recipient)
        if row is not None and (row.taken_by != by or handover not in (None, row.handover)):
            return None
        if (
            row is not None
            and by is not None
            and (handover is None or not await self._works(row.read_in, recipient, by))
        ):
            return None
        result: Delivery | None = row if row is not None and row.status is DeliveryStatus.READ else None
        # one read before is read again when its question is shown again: after a turn that failed, or a long silence
        again = row is not None and row.status is DeliveryStatus.READ and row.told is not None
        if row is not None and (row.status is DeliveryStatus.SENT or again):
            now = self._clock()
            request, notice = None, None
            if row.told is not None and row.told.split(":", 1)[0] in _SILENCES:
                request = await self._store.get(customer_id, request_id)
                if request is not None and not (request.is_open and not request.is_closed):
                    request = None
                if request is not None:
                    notice = await self._notice("landed", request, now=now, by=row.reader)
            read = replace(_as_read(row, now), look_at=self._look_at_held(row, now), version=now)
            try:
                result = await self._store.replace_delivery(read, expected=row.version, **_with_notice(notice))
                if request is not None:
                    await self._announce(RequestEvent(kind="landed", request=request, by=row.reader, notice=notice))
            except StaleRequestError:
                result = await self._delivery(customer_id, request_id, recipient)
                if result is not None and (result.taken_by != by or result.handover != row.handover):
                    result = None  # it went back to its inbox as we read it
        return result

    async def report(
        self,
        customer_id: UUID,
        request_id: UUID,
        by: Address,
        event: EventKind,
        *,
        handover: int | None = None,
        text: str | None = None,
        about: Mapping[str, Any] | None = None,
    ) -> bool:
        """
        what an agent that has a question, or its connector, says of it short of an answer: how far it is, or how the turn
        that had it ended.

        the question is read by it and stays open. a note of progress starts the time anew after which the agent counts as
        silent; the end of a turn stops it, for its asker knows. the same end said twice is told once.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the question
        :ptype request_id: UUID
        :param by: who has it
        :ptype by: Address
        :param event: ``progress``, ``turn_stopped``, ``turn_failed`` or ``turn_ended``
        :ptype event: EventKind
        :param handover: the hand-over number it came with; needed for one from an inbox
        :ptype handover: int | None
        :param text: its words
        :ptype text: str | None
        :param about: more the event says: how a turn failed, and until when
        :ptype about: Mapping[str, Any] | None
        :return: whether its asker is told; not when it takes no answer, is settled or closed, or was told already
        :rtype: bool
        :raises RequestRefused: ``not_found``, ``handover_needed``, ``old_handover`` or ``not_an_addressee``
        :raises StaleRequestError: when every attempt lost its race
        """
        said = ":".join([event, *(f"{key}={value}" for key, value in sorted((about or {}).items()))])
        for _ in range(_SETTLE_ATTEMPTS):
            request = await self._require(customer_id, request_id)
            row = await self._taken_copy(request, by, handover)
            if row is None:
                await self._fills(request, by)
                row = await self._delivery(customer_id, request_id, by)
            if row is None:
                raise RequestRefused("not_an_addressee", f"{by} was not given the request")
            now = self._clock()
            live = request.is_open and not request.is_closed
            tells = live and row.told != said
            silent_at = self._look_at_held(row, now) if event == "progress" and live else None
            changed = replace(
                _as_read(row, now), look_at=silent_at, told=said if live and event != "progress" else None, version=now
            )
            notice = None
            if tells:
                notice = await self._notice(event, request, now=now, by=by, text=text, about=about)
            try:
                await self._store.replace_delivery(changed, expected=row.version, **_with_notice(notice))
            except StaleRequestError:
                log.info("a copy moved while it was reported on", extra={"request_id": str(request_id)})
                continue
            if notice is not None:
                await self._announce(RequestEvent(kind=event, request=request, by=by, notice=notice))
            return notice is not None
        raise StaleRequestError(f"the copy of request {request_id} kept changing while it was reported on")

    async def look_at_silent(
        self, why: Callable[[ConversationRequest, Delivery], Awaitable[str]], *, limit: int = 100
    ) -> list[tuple[ConversationRequest, Delivery]]:
        """
        look at what nothing was heard of for its time, and tell whoever asked. to be called every so often.

        - a question nobody was given yet: its asker is told that it waits, and why, once for each reason;
        - a question whose reader is silent: its asker is told once that it is stuck. it stays open, with who has it;
        - a notice whose reader no longer works the inbox it asked from: another agent that works the inbox gets it.

        :param why: the app's word for why a copy waits
        :ptype why: Callable[[ConversationRequest, Delivery], Awaitable[str]]
        :param limit: the most to look at
        :ptype limit: int
        :return: what became stuck, for the app to tell who is in charge; each with its copy
        :rtype: list[tuple[ConversationRequest, Delivery]]
        """
        stuck: list[tuple[ConversationRequest, Delivery]] = []
        rows = await self._store.silent_deliveries(self._clock(), limit)
        found = [(await self._store.get(row.customer_id, row.request_id), row) for row in rows]
        # in the order they were recorded: one that is sent anew is recorded anew
        for request, row in sorted(found, key=lambda pair: pair[0].date_created if pair[0] else pair[1].version):
            try:
                if await self._look_at(row, request, why) and request is not None:
                    stuck.append((request, row))
            except StaleRequestError:
                log.info("a silent copy moved as it was looked at", extra={"request_id": str(row.request_id)})
            except Exception as exc:  # noqa: BLE001 -- the others are still looked at; this one again next time
                extra = {"request_id": str(row.request_id)}
                contain(exc, log=log, what="a silent copy could not be looked at", extra=extra)
        return stuck

    async def _look_at(
        self,
        row: Delivery,
        request: ConversationRequest | None,
        why: Callable[[ConversationRequest, Delivery], Awaitable[str]],
    ) -> bool:
        """
        look at one silent copy.

        :param row: the copy
        :ptype row: Delivery
        :param request: its request
        :ptype request: ConversationRequest | None
        :param why: the app's word for why a copy waits
        :ptype why: Callable[[ConversationRequest, Delivery], Awaitable[str]]
        :return: whether its reader is stuck
        :rtype: bool
        :raises StaleRequestError: when it moved meanwhile
        """
        now = self._clock()
        waits = may_be_claimed(row, now)
        # each look waits as long again as it has waited, so what waits for weeks costs little
        later = now + max(self._waiting_after or timedelta(), now - request.date_created) if request else None
        changed = replace(row, look_at=None, version=now)
        event: EventKind | None = None
        about: dict[str, Any] = {}
        notice: StoredNotice | None = None
        if request is None or (request.notice is None and (not request.is_open or request.is_closed)):
            pass
        elif row.status is DeliveryStatus.CLAIMED and not waits:
            changed = replace(changed, look_at=row.confirm_by or later)
        elif request.notice is not None:
            if waits:
                moved_to = await self._reader_of(request, row)
                if moved_to == row.recipient:
                    changed = replace(changed, look_at=None if self.is_inbox(row.recipient) else later)
                else:
                    notice = await self._stored_body(
                        request.customer_id,
                        moved_to,
                        {**request.notice, "to": str(moved_to)},
                        now=now,
                        by=request.asker,
                        text=str((request.payload.get("request") or {}).get("text") or request.notice["event"]),
                        conversation_id=request.conversation_id,
                        asker_inbox=request.asker_inbox,
                    )
                    failure = f"its reader no longer works the inbox; {moved_to} has it"
                    changed = replace(changed, status=DeliveryStatus.FAILED, failure=failure, confirm_by=None)
        elif waits:
            about = {"why": await why(request, row)}
            event = "waiting"
            changed = replace(changed, look_at=later, told=f"waiting:{about['why']}")
        elif row.status in (DeliveryStatus.SENT, DeliveryStatus.READ):
            event = "stuck"
            about = {"reader": str(row.reader), "since": (row.date_read or row.date_sent or now).isoformat()}
            changed = replace(changed, told="stuck")
        if event is not None and request is not None and changed.told != row.told:
            notice = await self._notice(event, request, now=now, by=None, about=about)
        else:
            event = None
        await self._store.replace_delivery(changed, expected=row.version, **_with_notice(notice))
        if event is not None and request is not None:
            await self._announce(RequestEvent(kind=event, request=request, notice=notice, about=about))
        elif notice is not None:
            await self._announce(RequestEvent(kind="recorded", request=notice.request, deliveries=notice.deliveries))
        return event == "stuck"

    async def _reader_of(self, notice: ConversationRequest, row: Delivery) -> Address:
        """
        who is to read a notice that waits: the inbox its request was asked from, once the asker no longer works that.

        :param notice: the notice's message
        :ptype notice: ConversationRequest
        :param row: its copy
        :ptype row: Delivery
        :return: the address
        :rtype: Address
        """
        about = (notice.notice or {}).get("request_id")
        asked = await self._store.get(notice.customer_id, UUID(str(about))) if about else None
        return await self._told_of(asked) if asked is not None and asked.asker == row.recipient else row.recipient

    async def hand_on(
        self, customer_id: UUID, request_id: UUID, *, inbox: Address, to: Address, by: Address
    ) -> Delivery:
        """
        give what one agent took from an inbox to another that works it. who may is the app's rule.

        it is handed over under a new number, so what the one that had it still says of it is refused; that one is told. the
        rest of the conversation follows it.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param inbox: the inbox it was sent to
        :ptype inbox: Address
        :param to: the agent that is to have it
        :ptype to: Address
        :param by: who hands it on
        :ptype by: Address
        :return: its copy, to be handed over at the agent's next look
        :rtype: Delivery
        :raises RequestRefused: ``not_found``, ``not_pending``, ``not_taken`` when no agent has it,
            ``not_an_addressee`` when ``to`` does not work the inbox, ``asker_cannot_answer``
        :raises StaleRequestError: when it moved meanwhile
        """
        request = await self._require(customer_id, request_id)
        row = await self._delivery(customer_id, request_id, inbox)
        if not request.is_open or request.is_closed:
            raise RequestRefused("not_pending", "the request is over")
        if row is None or row.taken_by is None or row.status in (DeliveryStatus.PENDING, DeliveryStatus.FAILED):
            raise RequestRefused("not_taken", "no agent has the request: whoever works the inbox next takes it")
        if to == request.asker:
            raise RequestRefused("asker_cannot_answer", "nobody answers their own request")
        if not await self._works(row.read_in, inbox, to):
            raise RequestRefused("not_an_addressee", f"{to} does not work {inbox}")
        now = self._clock()
        handed = await self._store.replace_delivery(
            replace(
                row,
                # as a claim that lapsed: it is the agent's, and waits for it to come and take it
                status=DeliveryStatus.CLAIMED,
                taken_by=to,
                handover=row.handover + 1,
                confirm_by=now,
                date_claimed=now,
                date_sent=now,  # whoever a conversation's last message was sent to has the rest of it
                date_read=None,
                attempts=1,
                look_at=self._look_at_waiting(now),
                told=None,
                version=now,
            ),
            expected=row.version,
        )
        await self._emit(request_event(event_type=EVENT_REQUEST_TAKEN, request=request, now=now, by=to))
        await self.tell(request, "handed_on", to=row.reader, by=by, about={"to_agent": str(to)})
        return handed

    async def nudge(self, customer_id: UUID, recipient: Address) -> None:
        """
        have whoever waits for a recipient's messages look now, in every process: something no longer holds them back.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param recipient: an inbox, or a reader
        :ptype recipient: Address
        :return: nothing
        :rtype: None
        """
        rows = await self._store.ready_deliveries(recipient, now=self._clock(), limit=1, customer_id=customer_id)
        for row in rows:
            try:
                await self._store.replace_delivery(replace(row, version=self._clock()), expected=row.version)
            except StaleRequestError:
                pass  # NOSILENT: it moved, which every process hears of just the same

    async def unread(
        self, customer_id: UUID, recipient: Address, *, limit: int = 100
    ) -> list[tuple[ConversationRequest, Delivery]]:
        """
        what went to a recipient and is not read yet, oldest first, each with its request: its own, and what it took
        from the inboxes it works.

        a channel that holds messages for its recipient to take later (a chat agent reading other agents' notes
        at the start of its next turn) reads them here and calls :meth:`mark_read` on each it hands over.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param recipient: whose copies
        :ptype recipient: Address
        :param limit: the most to return
        :ptype limit: int
        :return: ``(request, delivery)`` pairs
        :rtype: list[tuple[ConversationRequest, Delivery]]
        """
        found: list[tuple[ConversationRequest, Delivery]] = []
        rows = await self._store.unread_deliveries(customer_id, recipient, limit=limit)
        for inbox in await self.inboxes_of(customer_id, recipient):
            rows += [
                row
                for row in await self._store.taken_deliveries(customer_id, inbox)
                if row.taken_by == recipient and row.status is DeliveryStatus.SENT
            ]
        rows.sort(key=lambda row: (row.date_sent or row.version, row.version))
        for row in rows[:limit]:
            request = await self._store.get(customer_id, row.request_id)
            if request is not None:
                found.append((request, row))
        return found

    async def ready(
        self, recipient: Address, *, limit: int = 100, customer_id: UUID | None = None
    ) -> list[tuple[ConversationRequest, Delivery]]:
        """
        what may be handed to a recipient that confirms now, in the order it was recorded, each with its request.

        at most one of a conversation: the next waits until the one before it went or failed, or is no longer held back.

        :param recipient: whose copies
        :ptype recipient: Address
        :param limit: the most to return
        :ptype limit: int
        :param customer_id: only this tenant's copies, or ``None`` for every tenant's
        :ptype customer_id: UUID | None
        :return: ``(request, delivery)`` pairs
        :rtype: list[tuple[ConversationRequest, Delivery]]
        """
        page = limit
        while True:
            found: list[tuple[ConversationRequest, Delivery]] = []
            rows = await self._store.ready_deliveries(recipient, now=self._clock(), limit=page, customer_id=customer_id)
            for row in rows:
                request = await self._store.get(row.customer_id, row.request_id)
                if request is not None and await self.held_back(request, recipient) is None:
                    found.append((request, row))
            # what is held back may fill the page, and must not hide what stands behind it
            if len(found) >= limit or len(rows) < page:
                return found[:limit]
            page *= 4

    async def inboxes_of(self, customer_id: UUID, agent: Address) -> tuple[Address, ...]:
        """
        the inboxes an agent works, asked of the app now.

        :param customer_id: the agent's tenant
        :ptype customer_id: UUID
        :param agent: the agent
        :ptype agent: Address
        :return: their addresses; none for a person, or for an app that names none
        :rtype: tuple[Address, ...]
        """
        if self._inboxes is None or not agent.is_agent:
            return ()
        return tuple(await self._inboxes.worked_by(customer_id, agent))

    async def ready_from(
        self, customer_id: UUID, inbox: Address, agent: Address, *, asking: bool | None = None, page: int = 20
    ) -> AsyncGenerator[tuple[ConversationRequest, Delivery]]:
        """
        what an agent may take from an inbox now, in the order it was recorded, each with its request.

        as :meth:`ready`, and besides: nothing the agent sent itself, and nothing of a conversation another agent was
        last given a message of, while that one still works the inbox. nothing that is held back either.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param agent: the agent
        :ptype agent: Address
        :param asking: only the conversations in which a question waits, or only the others; ``None`` for all
        :ptype asking: bool | None
        :param page: the rows read first; more are read only while every one of them is for others
        :ptype page: int
        :return: ``(request, delivery)`` pairs
        :rtype: AsyncGenerator[tuple[ConversationRequest, Delivery]]
        """
        if not await self._works(customer_id, inbox, agent):
            return
        seen: set[tuple[UUID, UUID]] = set()
        working: dict[Address, bool] = {}
        while True:
            rows = await self._store.ready_deliveries(
                inbox, now=self._clock(), limit=page, customer_id=customer_id, asking=asking
            )
            fresh = [row for row in rows if (row.customer_id, row.request_id) not in seen]
            seen.update((row.customer_id, row.request_id) for row in fresh)
            # asked after the rows were read: a conversation's next message is ready only once the one before it was
            # given to someone, so whoever that is is seen here
            takers = await self._store.takers(
                customer_id, inbox, {row.conversation_id for row in fresh if row.conversation_id is not None}
            )
            for other in set(takers.values()) - working.keys() - {agent}:
                working[other] = await self._works(customer_id, inbox, other)
            for row in fresh:
                request = await self._store.get(row.customer_id, row.request_id)
                if request is None or request.asker == agent:
                    continue
                kept_by = takers.get(row.conversation_id) if row.conversation_id is not None else None
                # whoever asked never takes its own question, so it does not keep it from the others
                if kept_by is not None and working.get(kept_by, False) and kept_by != request.asker:
                    continue
                if await self.held_back(request, agent) is None:
                    yield request, row
            if len(rows) < page:
                return
            page *= 4

    async def give_back(self, customer_id: UUID, inbox: Address) -> list[Delivery]:
        """
        return to an inbox what agents that are gone, or work it no more, took from it and had not read.

        an agent that is only slow keeps what it has: given to another, the work could be done twice. each stream
        working the inbox calls this as it looks; an app calls it to have it done at once.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :return: what its agents still have and have not read; a claim nobody confirmed in time is not among them
        :rtype: list[Delivery]
        """
        working: dict[Address, bool] = {}
        held: list[Delivery] = []
        for row in await self._store.taken_deliveries(
            customer_id, inbox
        ):  # oldest first, so a conversation's order holds
            now = self._clock()
            agent = row.reader
            if agent not in working:
                working[agent] = await self._works(customer_id, inbox, agent)
            if working[agent]:
                if not may_be_claimed(row, now):
                    held.append(row)
                continue
            try:
                await self._store.replace_delivery(
                    replace(
                        row,
                        status=DeliveryStatus.PENDING,
                        claimed_by=None,
                        channel=None,
                        date_claimed=None,
                        date_sent=None,
                        confirm_by=None,
                        taken_by=None,
                        look_at=self._look_at_waiting(now) if row.asks else None,
                        version=now,
                    ),
                    expected=row.version,
                )
            except StaleRequestError:
                log.info("a message moved while it went back to its inbox", extra={"request_id": str(row.request_id)})
                continue
            log.info(
                "a message went back to its inbox: the agent that had it is gone or works it no more",
                extra={"request_id": str(row.request_id), "inbox": str(inbox), "taken_by": str(agent)},
            )
        return held

    async def reopen_claims_of(self, workers: Iterable[str]) -> list[Delivery]:
        """
        return dead senders' unsent claims to ``pending`` so a live sender sends them.

        :param workers: the ids of senders known to be gone
        :ptype workers: Iterable[str]
        :return: the rows reopened
        :rtype: list[Delivery]
        """
        reopened: list[Delivery] = []
        for row in await self._store.claims_of(workers):
            try:
                reopened.append(
                    await self._store.replace_delivery(
                        replace(
                            row,
                            status=DeliveryStatus.PENDING,
                            claimed_by=None,
                            date_claimed=None,
                            confirm_by=None,
                            taken_by=None,
                            version=self._clock(),
                        ),
                        expected=row.version,
                    )
                )
            except StaleRequestError:
                log.info("a claim moved while it was reopened", extra={"request_id": str(row.request_id)})
        return reopened

    async def _move(
        self,
        delivery: Delivery,
        *,
        from_status: DeliveryStatus,
        to_status: DeliveryStatus,
        notice: StoredNotice | None = None,
        **changes: Any,
    ) -> Delivery:
        """
        compare-and-set one delivery row from one status to another.

        :param delivery: the row as the caller holds it
        :ptype delivery: Delivery
        :param from_status: the status it must still have
        :ptype from_status: DeliveryStatus
        :param to_status: the status it moves to
        :ptype to_status: DeliveryStatus
        :param notice: what its asker is told of it, stored with it; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :param changes: other fields to set
        :ptype changes: Any
        :return: the row as stored
        :rtype: Delivery
        :raises RequestRefused: ``not_claimed`` when the row moved on
        """
        if delivery.status is not from_status:
            raise RequestRefused("not_claimed", f"the delivery is {delivery.status.value}")
        try:
            return await self._store.replace_delivery(
                replace(delivery, status=to_status, version=self._clock(), **changes),
                expected=delivery.version,
                **_with_notice(notice),
            )
        except StaleRequestError as exc:
            raise RequestRefused("not_claimed", "the delivery changed since it was claimed") from exc

    async def _delivery(self, customer_id: UUID, request_id: UUID, recipient: Address) -> Delivery | None:
        """
        one recipient's row.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param recipient: whose copy
        :ptype recipient: Address
        :return: the row, or ``None``
        :rtype: Delivery | None
        """
        rows = await self._store.deliveries(customer_id, request_id)
        return next((row for row in rows if row.recipient == recipient), None)

    # ------------------------------------------------------------------- reads

    async def get(self, customer_id: UUID, request_id: UUID) -> ConversationRequest | None:
        """
        read one request.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: the request, or ``None``
        :rtype: ConversationRequest | None
        """
        return await self._store.get(customer_id, request_id)

    async def addressed_to(
        self,
        customer_id: UUID,
        address: Address | None,
        statuses: Sequence[RequestStatus] = tuple(RequestStatus),
    ) -> list[ConversationRequest]:
        """
        the tenant's requests in these statuses sent to ``address``, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param address: the recipient (a person reached through a group finds it), or ``None`` for every request
        :ptype address: Address | None
        :param statuses: the statuses wanted; every status by default
        :ptype statuses: Sequence[RequestStatus]
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        return await self._store.addressed_to(customer_id, address, statuses)

    async def deliveries(self, customer_id: UUID, request_id: UUID) -> list[Delivery]:
        """
        a request's copies, as they stand.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: one for each recipient
        :rtype: list[Delivery]
        """
        return await self._store.deliveries(customer_id, request_id)

    async def asked_by(self, customer_id: UUID, asker: Address) -> list[ConversationRequest]:
        """
        what somebody asked that is still open, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param asker: who asked
        :ptype asker: Address
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        return await self._store.asked_by(customer_id, asker)

    async def open_requests(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        *,
        statuses: Collection[RequestStatus] = (RequestStatus.PENDING,),
    ) -> list[ConversationRequest]:
        """
        a conversation's requests in these statuses, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param statuses: the statuses wanted; only pending by default
        :ptype statuses: Collection[RequestStatus]
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        return await self._store.open_requests(customer_id, conversation_id, statuses=statuses)

    async def undelivered(self, customer_id: UUID, recipient: Address, *, limit: int = 100) -> list[Delivery]:
        """
        a recipient's copies that were not read and may still be, those an agent took from an inbox included.

        :param customer_id: the recipient's tenant
        :ptype customer_id: UUID
        :param recipient: an inbox, or a reader
        :ptype recipient: Address
        :param limit: the most to return of those nobody has
        :ptype limit: int
        :return: the copies
        :rtype: list[Delivery]
        """
        waiting = await self._store.pending_deliveries(limit=limit, recipient=recipient)
        taken = await self._store.taken_deliveries(customer_id, recipient)
        return [row for row in waiting if row.read_in == customer_id] + list(taken)

    async def taker_of(self, customer_id: UUID, inbox: Address, conversation_id: UUID) -> Address | None:
        """
        the agent a conversation of an inbox is with: whoever was last given a message of it.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :return: the agent, or ``None``
        :rtype: Address | None
        """
        return (await self._store.takers(customer_id, inbox, {conversation_id})).get(conversation_id)

    async def _require(
        self, customer_id: UUID, request_id: UUID, *, within: CallerTransaction | None = None
    ) -> ConversationRequest:
        """
        read one request or refuse.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param within: a caller's transaction to read it in, its own uncommitted writes included; ``None`` for the
            store's own read
        :ptype within: CallerTransaction | None
        :return: the request
        :rtype: ConversationRequest
        :raises RequestRefused: ``not_found``
        """
        request = await self._store.get(customer_id, request_id, **_joined(within))
        if request is None:
            raise RequestRefused("not_found", f"no request {request_id}")
        return request

    async def _emit(self, event: Any) -> None:
        """
        hand one audit event to the sink, if there is one.

        :param event: the event
        :ptype event: Any
        :return: nothing
        :rtype: None
        """
        if self._audit is not None:
            await self._audit.emit(event)


def _current(request: ConversationRequest, answers: Sequence[Answer]) -> list[Answer]:
    """
    the answers to the request's current revision: a reopen starts the count again.

    :param request: the request
    :ptype request: ConversationRequest
    :param answers: every answer it has, oldest first
    :ptype answers: Sequence[Answer]
    :return: this revision's answers, oldest first
    :rtype: list[Answer]
    """
    return [answer for answer in answers if answer.revision == request.revision]


def _check_shape_fits_kind(kind: RequestKind, shape: AnswerShape) -> None:
    """
    refuse an answer shape its kind cannot take.

    :param kind: the request's kind
    :ptype kind: RequestKind
    :param shape: its answer shape
    :ptype shape: AnswerShape
    :return: nothing
    :rtype: None
    :raises RequestRefused: ``bad_answer_shape``
    """
    fits = {
        RequestKind.APPROVAL: shape.type in (AnswerShapeType.APPROVE_REJECT, AnswerShapeType.YES_NO),
        RequestKind.QUESTION: shape.type not in (AnswerShapeType.APPROVE_REJECT, AnswerShapeType.NONE),
        RequestKind.MESSAGE: shape.type is AnswerShapeType.NONE,
    }[kind]
    if not fits:
        raise RequestRefused("bad_answer_shape", f"a {kind.value} cannot take a {shape.type.value} answer")


def _allowed_for(request: ConversationRequest, index: int) -> frozenset[str]:
    """
    the decisions action ``index`` allows: its review config's, else the shape's.

    :param request: the approval
    :ptype request: ConversationRequest
    :param index: the action's position
    :ptype index: int
    :return: the allowed decision types
    :rtype: frozenset[str]
    """
    configs = request.payload.get("review_configs")
    names = request.tool_names
    allowed = frozenset(request.answer_shape.allowed_decisions)
    if isinstance(configs, list) and index < len(names):
        for config in configs:
            if isinstance(config, dict) and config.get("action_name") == names[index]:
                allowed = frozenset(str(item) for item in config.get("allowed_decisions") or ())
                break
    return allowed


def _approval_decisions(
    request: ConversationRequest,
    decisions: Sequence[Mapping[str, Any]] | None,
    value: Any,
    text: str | None,
) -> tuple[Mapping[str, Any], ...] | None:
    """
    an approval answer as HITL decisions, one per action.

    :param request: the approval
    :ptype request: ConversationRequest
    :param decisions: decisions as given
    :ptype decisions: Sequence[Mapping[str, Any]] | None
    :param value: a yes/no as a boolean
    :ptype value: Any
    :param text: typed words
    :ptype text: str | None
    :return: the decisions, or ``None`` when typed words were ambiguous
    :rtype: tuple[Mapping[str, Any], ...] | None
    :raises RequestRefused: ``answer_does_not_fit`` for decisions of the wrong count, type or shape
    """
    count = request.action_count
    if decisions is None:
        verdict = value if isinstance(value, bool) else (read_yes_no(text) if text is not None else None)
        if verdict is None and text is None:
            raise RequestRefused("answer_does_not_fit", "an approval is answered with decisions, yes/no or words")
        if verdict is None:
            return None
        decisions = [{"type": "approve" if verdict else "reject"}] * count
    if len(decisions) != count:
        raise RequestRefused("answer_does_not_fit", f"{count} decisions are needed, one per action")
    checked: list[Mapping[str, Any]] = []
    for index, decision in enumerate(decisions):
        kind = decision.get("type")
        if kind not in _DECISION_TYPES or kind not in _allowed_for(request, index):
            raise RequestRefused("answer_does_not_fit", f"decision {kind!r} is not allowed for action {index}")
        if kind == "edit" and not isinstance(decision.get("edited_action"), dict):
            raise RequestRefused("answer_does_not_fit", "an edit carries edited_action")
        if kind == "respond" and not isinstance(decision.get("message"), str):
            raise RequestRefused("answer_does_not_fit", "a respond decision carries a message")
        checked.append(dict(decision))
    return tuple(checked)


def _answer_to(
    request: ConversationRequest, value: Any, text: str | None, details: Mapping[str, Any] | None
) -> tuple[Any, bool]:
    """
    what an answer to a question stores as its value, and whether its words were too ambiguous to take.

    :param request: the question
    :ptype request: ConversationRequest
    :param value: the value as given
    :ptype value: Any
    :param text: typed words
    :ptype text: str | None
    :param details: the app's own part of the answer
    :ptype details: Mapping[str, Any] | None
    :return: the value (a ``details`` shape may have none), and whether the words were ambiguous
    :rtype: tuple[Any, bool]
    :raises RequestRefused: ``answer_does_not_fit`` when it does not fit the question's shape
    """
    if request.answer_shape.type is AnswerShapeType.DETAILS:
        if value is None and not text and not details:
            raise RequestRefused("answer_does_not_fit", "an answer carries details, a value or words")
        return value, False
    read = _question_value(request.answer_shape, value, text)
    return read, read is None


def _question_value(shape: AnswerShape, value: Any, text: str | None) -> Any:
    """
    a question's answer as its shape stores it; typed words read when no value was given.

    :param shape: the question's answer shape
    :ptype shape: AnswerShape
    :param value: the value as given
    :ptype value: Any
    :param text: typed words
    :ptype text: str | None
    :return: the value to store, or ``None`` when typed words were ambiguous
    :rtype: Any
    :raises RequestRefused: ``answer_does_not_fit`` when the value does not fit
    """
    if value is None and text is not None:
        if shape.type is AnswerShapeType.YES_NO:
            value = read_yes_no(text)
        elif shape.type is AnswerShapeType.CHOOSE_ONE:
            wanted = text.strip().lower()
            value = next((choice for choice in shape.choices if choice.lower() == wanted), None)
        else:
            value = text
        if value is None:
            return None
    if value is None:
        raise RequestRefused("answer_does_not_fit", "an answer carries a value or words")
    return shape.check_value(value)
