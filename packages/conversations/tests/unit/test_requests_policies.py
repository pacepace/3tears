"""
the request policies: per-action veto, quorum, question settling, and a registered custom policy.

each test builds a request and answers directly, then asks the policy what it says, so the
rules are pinned apart from the broker that applies them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar
from uuid import uuid7

import pytest

from threetears.conversations.requests import (
    Address,
    Answer,
    AnswerShape,
    AnswerShapeType,
    ConversationRequest,
    OnTimeout,
    Recipient,
    RequestKind,
    RequestPolicy,
    RequestRefused,
    RequestStatus,
    policy_for,
    register_policy,
    registered_policies,
)

_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
_CUSTOMER = uuid7()
_ASKER = Address.agent(uuid7())
_PEOPLE = [Address.user(uuid7()) for _ in range(3)]


def _request(
    kind: RequestKind = RequestKind.APPROVAL,
    *,
    actions: int = 1,
    to: list[Address] | None = None,
    policy: str = "any",
    policy_args: dict[str, Any] | None = None,
) -> ConversationRequest:
    addresses = tuple(to if to is not None else _PEOPLE)
    shape = AnswerShape(type=AnswerShapeType.APPROVE_REJECT if kind is RequestKind.APPROVAL else AnswerShapeType.TEXT)
    return ConversationRequest(
        customer_id=_CUSTOMER,
        request_id=uuid7(),
        kind=kind,
        status=RequestStatus.PENDING,
        asker=_ASKER,
        to=addresses,
        recipients=tuple(Recipient(address=a, via=a) for a in addresses),
        policy=policy,
        policy_args=policy_args or {},
        answer_shape=shape,
        payload={"action_requests": [{"name": f"tool{i}", "args": {}} for i in range(actions)]},
        conversation_id=uuid7(),
        interrupt_id="i-1",
        allow_agent_approvers=False,
        never_skippable=False,
        details={},
        held=False,
        made_against=None,
        outcome=None,
        auto_approved=False,
        yolo_by=None,
        expires_at=None,
        on_timeout=OnTimeout.DENY,
        settled_by=None,
        date_settled=None,
        date_created=_NOW,
        version=_NOW,
    )


def _answer(request: ConversationRequest, who: Address, *types: str, value: Any = None) -> Answer:
    decisions = tuple({"type": t} for t in types) if types else None
    return Answer(
        customer_id=request.customer_id,
        request_id=request.request_id,
        answer_id=uuid7(),
        answerer=who,
        fills=who,
        proved_by="session",
        decisions=decisions,
        value=value,
        text=None,
        date_created=_NOW,
    )


class TestVeto:
    """one reject settles its action rejected under every built-in policy."""

    @pytest.mark.parametrize(("name", "args"), [("any", {}), ("all", {}), ("n_of", {"n": 2})])
    def test_a_reject_after_an_approval_vetoes(self, name: str, args: dict[str, Any]) -> None:
        request = _request(policy=name, policy_args=args)
        policy = policy_for(name, args)
        answers = [_answer(request, _PEOPLE[0], "approve"), _answer(request, _PEOPLE[1], "reject")]
        if name == "any":
            # under any the first approval already settled it; the veto shows on a fresh order
            answers = list(reversed(answers))
        verdict = policy.decide(request, answers)
        assert verdict.settled
        assert verdict.status is RequestStatus.DENIED
        assert verdict.decisions is not None and verdict.decisions[0]["type"] == "reject"

    def test_actions_are_decided_one_by_one(self) -> None:
        request = _request(actions=2)
        verdict = policy_for("any").decide(request, [_answer(request, _PEOPLE[0], "approve", "reject")])
        assert verdict.status is RequestStatus.PARTIAL
        assert [d["type"] for d in verdict.decisions or ()] == ["approve", "reject"]


class TestQuorum:
    """``all`` and ``n_of`` wait for enough approvals; ``any`` takes one."""

    def test_all_waits_for_every_recipient(self) -> None:
        request = _request(policy="all")
        policy = policy_for("all")
        two = [_answer(request, p, "approve") for p in _PEOPLE[:2]]
        assert not policy.decide(request, two).settled
        three = [_answer(request, p, "approve") for p in _PEOPLE]
        verdict = policy.decide(request, three)
        assert verdict.settled and verdict.status is RequestStatus.APPROVED

    def test_n_of_settles_at_n(self) -> None:
        request = _request(policy="n_of", policy_args={"n": 2})
        policy = policy_for("n_of", {"n": 2})
        assert not policy.decide(request, [_answer(request, _PEOPLE[0], "approve")]).settled
        assert policy.decide(request, [_answer(request, p, "approve") for p in _PEOPLE[:2]]).settled

    def test_all_refuses_a_right_it_cannot_count(self) -> None:
        request = _request(policy="all", to=[Address.right("tool.approve", "tools.mail.1")])
        with pytest.raises(RequestRefused, match="all_needs_countable_recipients"):
            policy_for("all").check_request(request)

    def test_n_of_refuses_more_than_the_recipients(self) -> None:
        request = _request(policy="n_of", policy_args={"n": 4})
        with pytest.raises(RequestRefused, match="n_exceeds_recipients"):
            policy_for("n_of", {"n": 4}).check_request(request)

    def test_an_edit_counted_with_others_is_refused(self) -> None:
        request = _request(policy="all")
        with pytest.raises(RequestRefused, match="edit_needs_single_approver"):
            policy_for("all").check_answer(request, [{"type": "edit", "edited_action": {}}])
        policy_for("any").check_answer(request, [{"type": "edit", "edited_action": {}}])

    def test_bad_arguments_are_refused(self) -> None:
        for args in ({}, {"n": 0}, {"n": True}, {"n": 1, "m": 2}):
            with pytest.raises(RequestRefused, match="bad_policy_args"):
                policy_for("n_of", args)
        with pytest.raises(RequestRefused, match="unknown_policy"):
            policy_for("nobody_registered_this")


class TestQuestions:
    """``any`` keeps the first answer; ``all`` / ``n_of`` return every answer."""

    def test_any_keeps_the_first(self) -> None:
        request = _request(RequestKind.QUESTION)
        answers = [_answer(request, p, value=f"v{i}") for i, p in enumerate(_PEOPLE[:2])]
        verdict = policy_for("any").decide(request, answers)
        assert verdict.status is RequestStatus.ANSWERED
        assert [a.value for a in verdict.answers] == ["v0"]

    def test_all_returns_every_answer(self) -> None:
        request = _request(RequestKind.QUESTION, policy="all")
        answers = [_answer(request, p, value=f"v{i}") for i, p in enumerate(_PEOPLE)]
        verdict = policy_for("all").decide(request, answers)
        assert [a.value for a in verdict.answers] == ["v0", "v1", "v2"]


class _MajorityPolicy(RequestPolicy):
    """a custom paradigm: more than half the recipients."""

    name: ClassVar[str] = "test_majority"

    def quorum(self, request: ConversationRequest) -> int:
        return len(request.recipients) // 2 + 1


class TestCustomPolicy:
    """a new paradigm is a registered class, and keeps the veto it inherits."""

    def test_registered_and_used_by_name(self) -> None:
        register_policy(_MajorityPolicy)
        assert "test_majority" in registered_policies()
        request = _request(policy="test_majority")
        policy = policy_for("test_majority")
        assert not policy.decide(request, [_answer(request, _PEOPLE[0], "approve")]).settled
        verdict = policy.decide(request, [_answer(request, p, "approve") for p in _PEOPLE[:2]])
        assert verdict.status is RequestStatus.APPROVED
        vetoed = policy.decide(request, [_answer(request, _PEOPLE[0], "reject")])
        assert vetoed.status is RequestStatus.DENIED

    def test_a_name_cannot_be_taken_twice(self) -> None:
        class _Other(RequestPolicy):
            name: ClassVar[str] = "any"

        with pytest.raises(ValueError, match="already"):
            register_policy(_Other)
