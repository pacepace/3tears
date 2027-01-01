"""
a request's life after it is recorded, on the in-memory tier.

what is pinned: the app's details change under the compare-and-set and nothing else moves; an
addressee reopens a settled question under a new revision (the old answers kept, the paused turn
never resumed twice) and replaces their answer; approvals and messages are never reopened; a party
closes a request with a note, apart from its status, and a closed pending request takes no answer
and never expires; ``addressed_to`` finds a request by its recorded recipients.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

import pytest

from threetears.agent.audit import AuditEvent
from threetears.conversations.requests import (
    EVENT_REQUEST_CLOSED,
    EVENT_REQUEST_REOPENED,
    Address,
    Answerer,
    AnswerShape,
    AnswerShapeType,
    MemoryRequestStore,
    NewRequest,
    RequestBroker,
    RequestKind,
    RequestRefused,
    RequestStatus,
    SessionVerifier,
)
from .static_resolver import StaticAddressResolver

_CUSTOMER = UUID("01930000-0000-7000-8004-000000000001")
_OTHER_CUSTOMER = UUID("01930000-0000-7000-8004-000000000002")
_CONVERSATION = UUID("01930000-0000-7000-8004-000000000003")
_AGENT = Address.agent(UUID("01930000-0000-7000-8004-000000000004"))
_HELPER_AGENT = Address.agent(UUID("01930000-0000-7000-8004-000000000005"))
_ALICE = Address.user(UUID("01930000-0000-7000-8004-000000000006"))
_BOB = Address.user(UUID("01930000-0000-7000-8004-000000000007"))
_CAROL = Address.user(UUID("01930000-0000-7000-8004-000000000008"))
_GROUP = UUID("01930000-0000-7000-8004-000000000009")
_TIDIERS = Address.right("request.close", "reviews")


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


def _broker(store: MemoryRequestStore | None = None) -> tuple[RequestBroker, _Sink, _Clock]:
    sink = _Sink()
    clock = _Clock()
    resolver = StaticAddressResolver(groups={_GROUP: [_ALICE, _BOB]}, rights={_TIDIERS.value: [_CAROL]})
    broker = RequestBroker(
        store=store or MemoryRequestStore(), resolver=resolver, verifier=SessionVerifier(), audit=sink, clock=clock
    )
    return broker, sink, clock


def _person(address: Address) -> Answerer:
    return Answerer(address=address, proved_by="session")


def _question(**overrides: Any) -> NewRequest:
    fields: dict[str, Any] = {
        "customer_id": _CUSTOMER,
        "kind": RequestKind.QUESTION,
        "asker": _AGENT,
        "to": [_ALICE],
        "text": "Which tiles keep?",
        "answer_shape": AnswerShape(type=AnswerShapeType.TEXT),
        "conversation_id": _CONVERSATION,
        "details": {"sheet": "card-7", "order": 3},
    }
    fields.update(overrides)
    return NewRequest(**fields)


class TestDetails:
    """the app's own fields change after recording; the request's own do not."""

    async def test_merge_and_remove(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        changed = await broker.update_details(_CUSTOMER, request.request_id, {"order": 9, "sheet": None}, by=_ALICE)
        assert changed.details == {"order": 9}
        assert (await broker.get(_CUSTOMER, request.request_id)) == changed
        assert changed.status is RequestStatus.PENDING and changed.version > request.version

    async def test_details_change_on_a_settled_request(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        changed = await broker.update_details(_CUSTOMER, request.request_id, {"pinned": True}, by=_ALICE)
        assert changed.status is RequestStatus.ANSWERED and changed.details["pinned"] is True

    async def test_unknown_request_is_refused(self) -> None:
        broker, _, _ = _broker()
        with pytest.raises(RequestRefused) as caught:
            await broker.update_details(_CUSTOMER, uuid7(), {"a": 1}, by=_ALICE)
        assert caught.value.code == "not_found"


class TestReopen:
    """a settled question opens again under a new revision; its old answers stay."""

    async def test_reopen_then_answer_again(self) -> None:
        broker, sink, _ = _broker()
        request = await broker.record(_question(interrupt_id="interrupt-1"))
        first = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        assert first.settled and first.resume is not None

        reopened = await broker.reopen(_CUSTOMER, request.request_id, _person(_ALICE))
        assert reopened.request.status is RequestStatus.PENDING
        assert reopened.request.revision == 1 and reopened.request.outcome is None
        assert EVENT_REQUEST_REOPENED in sink.types()

        second = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="only 7")
        assert second.settled and second.request.revision == 1
        assert second.request.outcome is not None
        assert [item["value"] for item in second.request.outcome["answers"]] == ["only 7"]
        # its paused turn resumed when it first settled: a second resume would replay it
        assert second.resume is None

    async def test_revise_replaces_an_answer_and_keeps_the_old_one(self) -> None:
        store = MemoryRequestStore()
        broker, _, _ = _broker(store)
        request = await broker.record(_question())
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        revised = await broker.revise(_CUSTOMER, request.request_id, _person(_ALICE), value="only 7")
        assert revised.settled and revised.request.revision == 1
        kept = await store.answers(_CUSTOMER, request.request_id)
        assert [(item.revision, item.value) for item in kept] == [(0, "3 and 7"), (1, "only 7")]

    async def test_a_revision_that_cannot_be_taken_leaves_the_answer(self) -> None:
        """words that read as neither yes nor no, and a value that does not fit: the old answer stands."""
        store = MemoryRequestStore()
        broker, _, _ = _broker(store)
        request = await broker.record(_question(answer_shape=AnswerShape(type=AnswerShapeType.YES_NO)))
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value=True)
        settled = await store.get(_CUSTOMER, request.request_id)
        unsure = await broker.revise(_CUSTOMER, request.request_id, _person(_ALICE), text="hmm")
        assert unsure.ambiguous and unsure.settled
        with pytest.raises(RequestRefused) as caught:
            await broker.revise(_CUSTOMER, request.request_id, _person(_ALICE), value="maybe")
        assert caught.value.code == "answer_does_not_fit"
        assert await store.get(_CUSTOMER, request.request_id) == settled

    async def test_a_revision_after_the_deadline_leaves_the_answer(self) -> None:
        """answered in time: a late revision is refused, and the question is not reopened only to expire."""
        store = MemoryRequestStore()
        broker, _, clock = _broker(store)
        request = await broker.record(_question(expires_at=clock.now + timedelta(minutes=1)))
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        settled = await store.get(_CUSTOMER, request.request_id)
        clock.now += timedelta(minutes=2)
        with pytest.raises(RequestRefused) as caught:
            await broker.revise(_CUSTOMER, request.request_id, _person(_ALICE), value="only 7")
        assert caught.value.code == "not_pending"
        assert await store.get(_CUSTOMER, request.request_id) == settled

    async def test_an_answer_to_a_settled_question_is_refused_without_a_reopen(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        with pytest.raises(RequestRefused) as caught:
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="only 7")
        assert caught.value.code == "not_pending"

    async def test_only_an_addressee_reopens(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        with pytest.raises(RequestRefused) as caught:
            await broker.reopen(_CUSTOMER, request.request_id, _person(_BOB))
        assert caught.value.code == "not_an_addressee"
        with pytest.raises(RequestRefused) as asker:
            await broker.reopen(_CUSTOMER, request.request_id, _person(_AGENT))
        assert asker.value.code == "asker_cannot_answer"

    async def test_a_pending_question_has_nothing_to_reopen(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        with pytest.raises(RequestRefused) as caught:
            await broker.reopen(_CUSTOMER, request.request_id, _person(_ALICE))
        assert caught.value.code == "not_settled"

    async def test_approvals_and_messages_are_final(self) -> None:
        broker, _, _ = _broker()
        approval = await broker.record(
            NewRequest(
                customer_id=_CUSTOMER,
                kind=RequestKind.APPROVAL,
                asker=_AGENT,
                to=[_ALICE],
                payload={"action_requests": [{"name": "send_mail", "args": {}}]},
            )
        )
        await broker.answer(_CUSTOMER, approval.request_id, _person(_ALICE), value=True)
        message = await broker.record(
            NewRequest(customer_id=_CUSTOMER, kind=RequestKind.MESSAGE, asker=_AGENT, to=[_ALICE], text="done")
        )
        for request_id in (approval.request_id, message.request_id):
            with pytest.raises(RequestRefused) as caught:
                await broker.reopen(_CUSTOMER, request_id, _person(_ALICE))
            assert caught.value.code == "not_reopenable"

    async def test_under_all_every_addressee_answers_the_new_revision(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question(to=[Address.group(_GROUP)], policy="all"))
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="a")
        await broker.answer(_CUSTOMER, request.request_id, _person(_BOB), value="b")
        await broker.reopen(_CUSTOMER, request.request_id, _person(_BOB))
        half = await broker.answer(_CUSTOMER, request.request_id, _person(_BOB), value="b2")
        assert not half.settled
        whole = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="a2")
        assert whole.settled
        assert whole.request.outcome is not None
        assert sorted(item["value"] for item in whole.request.outcome["answers"]) == ["a2", "b2"]


class TestClose:
    """a party marks a request done, apart from its status; a reopen takes the close back."""

    async def test_close_a_settled_question(self) -> None:
        broker, sink, _ = _broker()
        request = await broker.record(_question())
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        closed = await broker.close(_CUSTOMER, request.request_id, _person(_AGENT), note="banked 3 and 7")
        assert closed.is_closed and closed.closed_by == _AGENT and closed.close_note == "banked 3 and 7"
        assert closed.status is RequestStatus.ANSWERED and closed.outcome is not None
        assert EVENT_REQUEST_CLOSED in sink.types()
        again = await broker.close(_CUSTOMER, request.request_id, _person(_ALICE), note="banked 7 only")
        assert again.closed_by == _ALICE and again.close_note == "banked 7 only"

    async def test_reopen_takes_a_close_back(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="3 and 7")
        await broker.close(_CUSTOMER, request.request_id, _person(_AGENT), note="banked")
        reopened = await broker.reopen(_CUSTOMER, request.request_id, _person(_ALICE))
        assert not reopened.request.is_closed and reopened.request.status is RequestStatus.PENDING

    async def test_a_closed_pending_request_takes_no_answer_and_never_expires(self) -> None:
        broker, _, clock = _broker()
        request = await broker.record(_question(expires_at=clock.now + timedelta(minutes=5)))
        await broker.close(_CUSTOMER, request.request_id, _person(_AGENT), note="the spell ended")
        with pytest.raises(RequestRefused) as caught:
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="late")
        assert caught.value.code == "closed"
        clock.now += timedelta(hours=1)
        assert await broker.expire_due() == []
        # a reopen of a closed pending request only takes the close back
        reopened = await broker.reopen(_CUSTOMER, request.request_id, _person(_ALICE))
        assert reopened.request.revision == 0 and not reopened.request.is_closed

    async def test_a_paused_turn_is_answered_or_withdrawn_not_closed(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question(interrupt_id="interrupt-1"))
        with pytest.raises(RequestRefused) as caught:
            await broker.close(_CUSTOMER, request.request_id, _person(_AGENT), note="never mind")
        assert caught.value.code == "paused_turn_waits"

    async def test_only_a_party_closes(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        with pytest.raises(RequestRefused) as caught:
            await broker.close(_CUSTOMER, request.request_id, _person(_CAROL), note="tidied")
        assert caught.value.code == "not_a_party"
        with_closers = await broker.record(_question(closers=[_TIDIERS]))
        closed = await broker.close(_CUSTOMER, with_closers.request_id, _person(_CAROL), note="tidied")
        assert closed.closed_by == _CAROL

    async def test_a_close_says_what_was_done(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question())
        with pytest.raises(RequestRefused) as caught:
            await broker.close(_CUSTOMER, request.request_id, _person(_AGENT), note="  ")
        assert caught.value.code == "no_note"


class TestAddressedTo:
    """requests by recipient and status, within one tenant."""

    async def test_by_recipient_through_a_group(self) -> None:
        broker, _, _ = _broker()
        to_alice = await broker.record(_question())
        to_group = await broker.record(_question(to=[Address.group(_GROUP)]))
        to_agent = await broker.record(_question(to=[_HELPER_AGENT]))
        await broker.record(_question(customer_id=_OTHER_CUSTOMER))
        await broker.answer(_CUSTOMER, to_alice.request_id, _person(_ALICE), value="ok")

        pending = await broker.addressed_to(_CUSTOMER, _ALICE, [RequestStatus.PENDING])
        assert [item.request_id for item in pending] == [to_group.request_id]
        every = await broker.addressed_to(_CUSTOMER, _ALICE)
        assert [item.request_id for item in every] == [to_alice.request_id, to_group.request_id]
        agents = await broker.addressed_to(_CUSTOMER, _HELPER_AGENT, [RequestStatus.PENDING])
        assert [item.request_id for item in agents] == [to_agent.request_id]
        tenant = await broker.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING, RequestStatus.ANSWERED])
        assert len(tenant) == 3


class TestAnswerDetails:
    """an answer carries the app's own parts whole; under a details shape they may be the whole answer."""

    async def test_a_details_shape_takes_the_apps_answer(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(
            _question(answer_shape=AnswerShape(type=AnswerShapeType.DETAILS, details={"tiles": 12}))
        )
        tapped = {"picks": [{"tile": 3, "note": "hand looks off"}], "marks": []}
        result = await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), details=tapped)
        assert result.settled
        assert result.request.outcome is not None
        (answer,) = result.request.outcome["answers"]
        assert answer["details"] == tapped and answer["value"] is None and answer["text"] is None

    async def test_a_details_answer_carries_something(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question(answer_shape=AnswerShape(type=AnswerShapeType.DETAILS)))
        with pytest.raises(RequestRefused) as caught:
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE))
        assert caught.value.code == "answer_does_not_fit"

    async def test_a_typed_shape_keeps_its_check_and_the_details_ride_along(self) -> None:
        broker, _, _ = _broker()
        request = await broker.record(_question(answer_shape=AnswerShape(type=AnswerShapeType.YES_NO)))
        with pytest.raises(RequestRefused):
            await broker.answer(_CUSTOMER, request.request_id, _person(_ALICE), value="maybe", details={"a": 1})
        result = await broker.answer(
            _CUSTOMER, request.request_id, _person(_ALICE), value=True, text="yes, and 7", details={"marks": [1]}
        )
        assert result.request.outcome is not None
        (answer,) = result.request.outcome["answers"]
        assert (answer["value"], answer["text"], answer["details"]) == (True, "yes, and 7", {"marks": [1]})
