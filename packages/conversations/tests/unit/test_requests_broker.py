"""
the request broker on the in-memory tier.

what is pinned: who may answer (an agent never approves its own request; agents approve only
where allowed; only addressees answer), typed words, exactly-once delivery, a held call running at
most once, messages, withdraw, timeouts, yolo auto-approvals, and the audit trail each leaves.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from threetears.agent.audit import AuditEvent
from threetears.conversations.requests import (
    Address,
    Answerer,
    AnswerShape,
    AskMode,
    AnswerShapeType,
    ConfirmationRule,
    ConversationRequest,
    DeliveryStatus,
    MemoryRequestStore,
    NewRequest,
    OnTimeout,
    RequestBroker,
    RequestKind,
    RequestRefused,
    RequestStatus,
    SessionVerifier,
    SkippedCall,
    YoloLedger,
    YoloSwitch,
)
from .static_resolver import StaticAddressResolver

_CUSTOMER = UUID("01930000-0000-7000-8002-000000000001")
_CONVERSATION = UUID("01930000-0000-7000-8002-000000000002")
_AGENT = Address.agent(UUID("01930000-0000-7000-8002-000000000003"))
_HELPER_AGENT = Address.agent(UUID("01930000-0000-7000-8002-000000000004"))
_ALICE = Address.user(UUID("01930000-0000-7000-8002-000000000005"))
_BOB = Address.user(UUID("01930000-0000-7000-8002-000000000006"))
_CAROL = Address.user(UUID("01930000-0000-7000-8002-000000000007"))
_GROUP = UUID("01930000-0000-7000-8002-000000000008")
_APPROVERS = Address.right("tool.approve", "tools.mail.1")


class _Clock:
    """a clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class _Sink:
    """an audit sink that keeps what it is handed."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def emit(self, event: AuditEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.event_type for event in self.events]


class _Runner:
    """a held-call runner that counts its runs."""

    def __init__(self, *, stale: bool = False, fail: bool = False) -> None:
        self.stale = stale
        self.fail = fail
        self.runs = 0
        self.posted: list[tuple[Any, BaseException | None]] = []

    async def is_stale(self, request: ConversationRequest) -> bool:
        return self.stale

    async def run(self, request: ConversationRequest) -> Any:
        self.runs += 1
        await asyncio.sleep(0)
        if self.fail:
            raise RuntimeError("the mail server refused it")
        return {"sent": request.payload["action_requests"][0]["args"]}

    async def post_result(self, request: ConversationRequest, result: Any, failure: BaseException | None) -> None:
        self.posted.append((result, failure))


def _broker(**kwargs: Any) -> tuple[RequestBroker, _Sink, _Clock]:
    sink = _Sink()
    clock = _Clock()
    resolver = StaticAddressResolver(
        groups={_GROUP: [_ALICE, _BOB, _HELPER_AGENT]},
        rights={_APPROVERS.value: [_ALICE, _BOB, _HELPER_AGENT]},
    )
    broker = RequestBroker(
        store=MemoryRequestStore(),
        resolver=resolver,
        verifier=SessionVerifier(),
        audit=sink,
        clock=clock,
        **kwargs,
    )
    return broker, sink, clock


def _person(address: Address) -> Answerer:
    return Answerer(address=address, proved_by="session")


def _approval(**overrides: Any) -> NewRequest:
    fields: dict[str, Any] = {
        "customer_id": _CUSTOMER,
        "kind": RequestKind.APPROVAL,
        "asker": _AGENT,
        "to": [_APPROVERS],
        "payload": {
            "action_requests": [{"name": "send_mail", "args": {"to": "x@example.com"}}],
            "review_configs": [{"action_name": "send_mail", "allowed_decisions": ["approve", "edit", "reject"]}],
        },
        "conversation_id": _CONVERSATION,
        "interrupt_id": "interrupt-1",
    }
    fields.update(overrides)
    return NewRequest(**fields)


class TestApproval:
    """an approval settles through the policy and resumes the stock middleware by interrupt id."""

    @pytest.mark.asyncio
    async def test_an_approval_resumes_with_stock_decisions(self) -> None:
        broker, sink, _ = _broker()
        request = await broker.record(_approval())
        assert request.status is RequestStatus.PENDING
        assert request.payload["request"]["kind"] == "approval"
        result = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[{"type": "approve"}])
        assert result.settled
        assert result.request.status is RequestStatus.APPROVED
        assert result.resume == {"interrupt-1": {"decisions": [{"type": "approve"}]}}
        assert result.request.settled_by == str(_ALICE)
        assert sink.types() == [
            "security.request.created",
            "security.exploit.approval.requested",
            "security.request.answered",
            "security.request.approved",
            "security.exploit.approval.approved",
        ]
        approved = sink.events[3]
        assert approved.details["kind"] == "approval"
        assert approved.details["auto_approved"] is False
        assert approved.actor_user_id == _ALICE.id

    @pytest.mark.asyncio
    async def test_typed_words_read_strictly(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval())
        unclear = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), text="yes but no")
        assert unclear.ambiguous and not unclear.settled
        result = await broker.answer_typed_reply(_CUSTOMER, _CONVERSATION, _person(_BOB), "No, stop.")
        assert result is not None and result.request.status is RequestStatus.DENIED
        assert result.resume == {"interrupt-1": {"decisions": [{"type": "reject"}]}}
        assert await broker.answer_typed_reply(_CUSTOMER, _CONVERSATION, _person(_BOB), "yes") is None

    @pytest.mark.asyncio
    async def test_the_asking_agent_never_approves_its_own_request(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval(to=[_AGENT, _ALICE], allow_agent_approvers=True))
        with pytest.raises(RequestRefused, match="asker_cannot_answer"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_AGENT), decisions=[{"type": "approve"}])
        assert (await broker.get(_CUSTOMER, request.request_id)).status is RequestStatus.PENDING  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_agents_approve_only_where_allowed(self) -> None:
        broker, _, _ = _broker()
        closed = await broker.record(_approval())
        with pytest.raises(RequestRefused, match="agent_cannot_approve"):
            await broker.answer(_CUSTOMER, closed.request_id, _person(_HELPER_AGENT), decisions=[{"type": "approve"}])
        opened = await broker.record(_approval(allow_agent_approvers=True))
        result = await broker.answer(
            _CUSTOMER, opened.request_id, _person(_HELPER_AGENT), decisions=[{"type": "approve"}]
        )
        assert result.request.status is RequestStatus.APPROVED

    @pytest.mark.asyncio
    async def test_only_an_addressee_answers(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval())
        with pytest.raises(RequestRefused, match="not_an_addressee"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_CAROL), decisions=[{"type": "approve"}])

    @pytest.mark.asyncio
    async def test_an_in_person_verifier_refuses_agents_whatever_the_request_allows(self) -> None:
        broker = RequestBroker(
            store=MemoryRequestStore(),
            resolver=StaticAddressResolver(),
            verifier=SessionVerifier(refuse_agents=True),
        )
        request = await broker.record(_approval(to=[_HELPER_AGENT, _ALICE], allow_agent_approvers=True))
        with pytest.raises(RequestRefused, match="answerer_unproved"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_HELPER_AGENT), decisions=[{"type": "approve"}])

    @pytest.mark.asyncio
    async def test_a_group_is_expanded_when_sent_and_quorum_counts_its_members(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval(to=[Address.group(_GROUP)], policy="n_of", policy_args={"n": 2}))
        assert [str(r.address) for r in request.recipients] == [str(_ALICE), str(_BOB), str(_HELPER_AGENT)]
        assert {str(r.via) for r in request.recipients} == {str(Address.group(_GROUP))}
        first = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[{"type": "approve"}])
        assert not first.settled
        with pytest.raises(RequestRefused, match="already_answered"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[{"type": "approve"}])
        second = await broker.answer(_CUSTOMER, request.request_id, _person(_BOB), decisions=[{"type": "approve"}])
        assert second.request.status is RequestStatus.APPROVED

    @pytest.mark.asyncio
    async def test_decisions_are_checked_against_the_review_config(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval())
        with pytest.raises(RequestRefused, match="answer_does_not_fit"):
            await broker.answer(
                _CUSTOMER, request.request_id, _person(_ALICE), decisions=[{"type": "respond", "message": "x"}]
            )
        with pytest.raises(RequestRefused, match="answer_does_not_fit"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[])
        edited = {"type": "edit", "edited_action": {"name": "send_mail", "args": {"to": "y@example.com"}}}
        result = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[edited])
        assert result.resume == {"interrupt-1": {"decisions": [edited]}}

    @pytest.mark.asyncio
    async def test_a_settled_request_takes_no_more_answers(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval())
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[{"type": "reject"}])
        with pytest.raises(RequestRefused, match="not_pending"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_BOB), decisions=[{"type": "approve"}])

    @pytest.mark.asyncio
    async def test_concurrent_answers_settle_once(self) -> None:
        broker, sink, _ = _broker()
        request = await broker.record(_approval())
        results = await asyncio.gather(
            *(
                broker.answer(_CUSTOMER, request.request_id, _person(p), decisions=[{"type": "approve"}])
                for p in (_ALICE, _BOB)
            ),
            return_exceptions=True,
        )
        settled = [r for r in results if not isinstance(r, BaseException) and r.resume is not None]
        assert len(settled) == 1
        assert sink.types().count("security.request.approved") == 1


class TestQuestionsAndMessages:
    """a question takes a value of its shape; a message takes nothing."""

    @pytest.mark.asyncio
    async def test_a_choice_question_reads_typed_words(self) -> None:
        broker, _, _ = _broker()
        shape = AnswerShape(type=AnswerShapeType.CHOOSE_ONE, choices=("Sheet A", "Sheet B"))
        request = await broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=RequestKind.QUESTION,
                asker=_AGENT,
                to=[_ALICE, _HELPER_AGENT],
                text="Which sheet next?",
                answer_shape=shape,
                conversation_id=_CONVERSATION,
                interrupt_id="q-1",
            )
        )
        unclear = await broker.answer(_CUSTOMER, request.request_id, _person(_HELPER_AGENT), text="the third one")
        assert unclear.ambiguous
        result = await broker.answer(_CUSTOMER, request.request_id, _person(_HELPER_AGENT), text="sheet b")
        assert result.request.status is RequestStatus.ANSWERED
        resume = result.resume["q-1"]
        assert resume["status"] == "answered"
        assert [a["value"] for a in resume["answers"]] == ["Sheet B"]

    @pytest.mark.asyncio
    async def test_all_collects_every_answer(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=RequestKind.QUESTION,
                asker=_AGENT,
                to=[_ALICE, _BOB],
                answer_shape=AnswerShape(type=AnswerShapeType.YES_NO),
                policy="all",
            )
        )
        assert not (await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value=True)).settled
        result = await broker.answer(_CUSTOMER, request.request_id, _person(_BOB), text="nope, no")
        assert [a["value"] for a in result.resume["answers"]] == [True, False]

    @pytest.mark.asyncio
    async def test_a_message_takes_no_answer_and_records_reading(self) -> None:
        broker, _, _ = _broker()
        message = await broker.record(
            NewRequest(customer_id=_CUSTOMER, kind=RequestKind.MESSAGE, asker=_AGENT, to=[_ALICE], text="Done.")
        )
        assert message.status is RequestStatus.SENT
        with pytest.raises(RequestRefused, match="no_answer_expected"):
            await broker.answer(_CUSTOMER, message.request_id, _person(_ALICE), text="thanks")
        claim = await broker.claim_delivery(_CUSTOMER, message.request_id, _ALICE, worker="w1")
        assert claim is not None
        sent = await broker.mark_sent(claim, channel="web")
        assert sent.status is DeliveryStatus.SENT
        read = await broker.mark_read(_CUSTOMER, message.request_id, _ALICE)
        assert read is not None and read.status is DeliveryStatus.READ and read.date_read is not None

    @pytest.mark.asyncio
    async def test_unread_is_what_went_and_was_not_read_yet(self) -> None:
        """a recipient's inbox: sent rows only, oldest first, each with its request; reading takes one out."""
        broker, _, _ = _broker()
        first, second, waiting = [
            await broker.record(
                NewRequest(customer_id=_CUSTOMER, kind=RequestKind.MESSAGE, asker=_AGENT, to=[_ALICE], text=t)
            )
            for t in ("one", "two", "not sent")
        ]
        for request in (first, second):
            claim = await broker.claim_delivery(_CUSTOMER, request.request_id, _ALICE, worker="w1")
            assert claim is not None
            await broker.mark_sent(claim, channel="web")
        unread = await broker.unread(_CUSTOMER, _ALICE)
        assert [request.request_id for request, _ in unread] == [first.request_id, second.request_id]
        assert all(row.status is DeliveryStatus.SENT for _, row in unread)
        assert waiting.request_id not in {request.request_id for request, _ in unread}
        assert await broker.unread(_CUSTOMER, _BOB) == []
        await broker.mark_read(_CUSTOMER, first.request_id, _ALICE)
        assert [request.request_id for request, _ in await broker.unread(_CUSTOMER, _ALICE)] == [second.request_id]


class TestDelivery:
    """each recipient's copy is claimed by one sender, released when it did not go, reopened when its sender died."""

    @pytest.mark.asyncio
    async def test_exactly_one_claim_wins(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval(to=[_ALICE]))
        claims = await asyncio.gather(
            *(broker.claim_delivery(_CUSTOMER, request.request_id, _ALICE, worker=f"w{i}") for i in range(10))
        )
        won = [claim for claim in claims if claim is not None]
        assert len(won) == 1
        assert won[0].status is DeliveryStatus.CLAIMED

    @pytest.mark.asyncio
    async def test_release_and_reopen(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_approval(to=[_ALICE, _BOB]))
        alice = await broker.claim_delivery(_CUSTOMER, request.request_id, _ALICE, worker="w1")
        assert alice is not None
        released = await broker.release_delivery(alice)
        assert released.status is DeliveryStatus.PENDING
        with pytest.raises(RequestRefused, match="not_claimed"):
            await broker.mark_sent(alice)
        bob = await broker.claim_delivery(_CUSTOMER, request.request_id, _BOB, worker="dead-worker")
        assert bob is not None
        reopened = await broker.reopen_claims_of(["dead-worker"])
        assert [row.recipient for row in reopened] == [_BOB]
        again = await broker.claim_delivery(_CUSTOMER, request.request_id, _BOB, worker="w2")
        assert again is not None and again.claimed_by == "w2"


class TestHeldCalls:
    """a held call is stored whole and runs at most once on approval; stale, it can only be declined."""

    def _held(self) -> NewRequest:
        return _approval(held=True, interrupt_id=None, made_against={"subject": "old"})

    @pytest.mark.asyncio
    async def test_runs_once_however_many_approve_at_once(self) -> None:
        runner = _Runner()
        broker, _, _ = _broker(held_runner=runner)
        request = await broker.record(self._held())
        results = await asyncio.gather(
            *(
                broker.answer(_CUSTOMER, request.request_id, _person(p), decisions=[{"type": "approve"}])
                for p in (_ALICE, _BOB)
            ),
            return_exceptions=True,
        )
        assert runner.runs == 1
        assert sum(1 for r in results if not isinstance(r, BaseException) and r.ran) == 1
        assert all(isinstance(r, BaseException) or r.resume is None for r in results)
        assert runner.posted[0][1] is None

    @pytest.mark.asyncio
    async def test_a_failed_run_is_reported_not_retried(self) -> None:
        runner = _Runner(fail=True)
        broker, _, _ = _broker(held_runner=runner)
        request = await broker.record(self._held())
        result = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[{"type": "approve"}])
        assert result.ran and runner.runs == 1
        assert isinstance(runner.posted[0][1], RuntimeError)
        assert result.request.status is RequestStatus.APPROVED

    @pytest.mark.asyncio
    async def test_stale_can_only_be_declined(self) -> None:
        runner = _Runner(stale=True)
        broker, _, _ = _broker(held_runner=runner)
        request = await broker.record(self._held())
        with pytest.raises(RequestRefused, match="stale_call"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), decisions=[{"type": "approve"}])
        result = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), text="no")
        assert result.request.status is RequestStatus.DENIED and runner.runs == 0

    @pytest.mark.asyncio
    async def test_needs_a_runner(self) -> None:
        broker, _, _ = _broker()
        with pytest.raises(RequestRefused, match="held_needs_runner"):
            await broker.record(self._held())


class TestWithdrawAndTimeout:
    """the asker withdraws; a timeout settles through the same path an answer takes."""

    @pytest.mark.asyncio
    async def test_withdraw_rejects_the_paused_call_and_closes_deliveries(self) -> None:
        broker, sink, _ = _broker()
        request = await broker.record(_approval(to=[_ALICE]))
        with pytest.raises(RequestRefused, match="not_the_asker"):
            await broker.withdraw(_CUSTOMER, request.request_id, by=_ALICE)
        result = await broker.withdraw(_CUSTOMER, request.request_id, by=_AGENT)
        assert result.request.status is RequestStatus.WITHDRAWN
        assert result.resume["interrupt-1"]["decisions"][0]["type"] == "reject"
        assert await broker.claim_delivery(_CUSTOMER, request.request_id, _ALICE, worker="w") is None
        assert "security.request.withdrawn" in sink.types()

    @pytest.mark.asyncio
    async def test_an_approval_times_out_denied(self) -> None:
        broker, sink, clock = _broker()
        request = await broker.record(_approval(expires_at=clock.now + timedelta(minutes=5)))
        with pytest.raises(RequestRefused, match="not_due"):
            await broker.expire(_CUSTOMER, request.request_id)
        clock.now += timedelta(minutes=6)
        results = await broker.expire_due()
        assert [r.request.status for r in results] == [RequestStatus.DENIED]
        assert results[0].request.settled_by == "system:timeout"
        assert results[0].resume["interrupt-1"]["decisions"][0]["type"] == "reject"
        assert "security.exploit.approval.denied" in sink.types()

    @pytest.mark.asyncio
    async def test_an_answer_after_the_deadline_is_refused_and_expires_it(self) -> None:
        broker, _, clock = _broker()
        request = await broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=RequestKind.QUESTION,
                asker=_AGENT,
                to=[_ALICE],
                expires_at=clock.now + timedelta(minutes=1),
            )
        )
        clock.now += timedelta(minutes=2)
        with pytest.raises(RequestRefused, match="not_pending"):
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), text="late")
        stored = await broker.get(_CUSTOMER, request.request_id)
        assert stored is not None and stored.status is RequestStatus.EXPIRED

    @pytest.mark.asyncio
    async def test_an_approval_cannot_time_out_approved(self) -> None:
        broker, _, clock = _broker()
        with pytest.raises(RequestRefused, match="timeout_cannot_approve"):
            await broker.record(_approval(expires_at=clock.now + timedelta(minutes=1), on_timeout=OnTimeout.APPROVE))


class TestYolo:
    """a call yolo let through is still recorded and audited, naming who turned yolo on."""

    @pytest.mark.asyncio
    async def test_skipped_calls_are_recorded_as_auto_approved(self) -> None:
        broker, sink, _ = _broker()
        ledger = YoloLedger()
        rule = ConfirmationRule(ask=AskMode.UNLESS_YOLO)
        ledger.note(SkippedCall(name="send_mail", args={"to": "x"}, tool_call_id="c1", rule=rule))
        yolo = YoloSwitch(by=_ALICE, since=datetime(2026, 11, 24, tzinfo=UTC))
        stored = await broker.record_auto_approved(
            ledger, customer_id=_CUSTOMER, asker=_AGENT, yolo=yolo, conversation_id=_CONVERSATION
        )
        assert len(ledger) == 0
        assert len(stored) == 1
        request = stored[0]
        assert request.status is RequestStatus.APPROVED and request.auto_approved
        assert request.yolo_by == _ALICE
        approved = [e for e in sink.events if e.event_type == "security.request.approved"]
        assert approved[0].details["auto_approved"] is True
        assert approved[0].details["yolo_by"] == str(_ALICE)

    @pytest.mark.asyncio
    async def test_nothing_is_auto_approved_with_yolo_off(self) -> None:
        broker, _, _ = _broker()
        with pytest.raises(RequestRefused, match="yolo_off"):
            await broker.record_auto_approved(YoloLedger(), customer_id=_CUSTOMER, asker=_AGENT, yolo=YoloSwitch())

    def test_rules(self) -> None:
        on = YoloSwitch(by=_ALICE)
        off = YoloSwitch()
        assert ConfirmationRule().asks(yolo_on=on.on)
        assert ConfirmationRule(ask="unless_yolo").ask is AskMode.UNLESS_YOLO  # type: ignore[arg-type]
        assert not ConfirmationRule(ask=AskMode.NEVER).asks(yolo_on=off.on)
        assert not ConfirmationRule(ask=AskMode.UNLESS_YOLO).asks(yolo_on=on.on)
        assert ConfirmationRule(ask=AskMode.UNLESS_YOLO, never_skippable=True).asks(yolo_on=on.on)
        assert ConfirmationRule(ask=AskMode.UNLESS_YOLO).asks(yolo_on=off.on)


class TestRecordRefusals:
    """a request that could never settle is refused when recorded."""

    @pytest.mark.asyncio
    async def test_refusals(self) -> None:
        broker, _, clock = _broker()
        with pytest.raises(RequestRefused, match="no_addressees"):
            await broker.record(_approval(to=[]))
        with pytest.raises(RequestRefused, match="no_recipients"):
            await broker.record(_approval(to=[Address.group(UUID(int=7))]))
        with pytest.raises(RequestRefused, match="all_needs_countable_recipients"):
            await broker.record(_approval(policy="all"))
        with pytest.raises(RequestRefused, match="bad_answer_shape"):
            await broker.record(
                NewRequest(
                    customer_id=_CUSTOMER,
                    kind=RequestKind.MESSAGE,
                    asker=_AGENT,
                    to=[_ALICE],
                    answer_shape=AnswerShape(type=AnswerShapeType.TEXT),
                )
            )
        with pytest.raises(RequestRefused, match="already_expired"):
            await broker.record(_approval(expires_at=clock.now))
        with pytest.raises(RequestRefused, match="bad_address"):
            Address.parse("someone")
        request = await broker.record(_approval())
        with pytest.raises(RequestRefused, match="request_exists"):
            await broker.record(_approval(request_id=request.request_id))
