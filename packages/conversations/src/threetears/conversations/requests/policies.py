"""
pluggable policies: when is a request settled, and how.

a policy reads a request and the answers it has so far and returns a
:class:`Verdict`: still open, or settled with a final status and the outcome
the consumer resumes with. three are built in -- ``any`` (the default), ``all``
and ``n_of`` -- and a new paradigm is a subclass registered with
:func:`register_policy`.

the rules every policy keeps, because :meth:`RequestPolicy.decide` keeps them
and a subclass changes only how many approvals settle an action:

- **an approval is decided per action.** one LangChain HITL interrupt can gate
  several tool calls; each answer carries one decision per action, in order.
- **one "no" vetoes.** a ``reject`` for an action settles that action rejected
  under every policy, whatever the approvals before it.
- **``edit`` needs a single approver.** under a policy that counts more than one
  approval, the last approver's edit would run arguments the others never saw;
  :meth:`RequestPolicy.check_answer` refuses it.
- **a question under ``any`` takes the first answer; under ``all`` and ``n_of``
  every answer is returned.**
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from threetears.core.frozen_state import frozen, with_entry
from threetears.conversations.requests.model import (
    AddressKind,
    Answer,
    ConversationRequest,
    RequestKind,
    RequestRefused,
    RequestStatus,
)

__all__ = [
    "RequestPolicy",
    "Verdict",
    "policy_for",
    "register_policy",
    "registered_policies",
]

#: decision types that count toward approving an action.
_APPROVING: Final[frozenset[str]] = frozenset({"approve", "edit", "respond"})


@dataclass(frozen=True)
class Verdict:
    """what a policy says about a request and its answers so far.

    :ivar settled: whether the request is decided
    :ivar status: its final status when settled, else ``None``
    :ivar decisions: an approval's HITL decisions, one per action, when settled
    :ivar answers: the question answers the outcome carries, when settled
    """

    settled: bool
    status: RequestStatus | None = None
    decisions: tuple[Mapping[str, Any], ...] | None = None
    answers: tuple[Answer, ...] = ()


class RequestPolicy:
    """the base every policy derives from: per-action approvals, veto, and question settling.

    a subclass sets :attr:`name` and overrides :meth:`quorum` (how many approvals
    settle an action, or answers settle a question). one that needs a different
    rule altogether overrides :meth:`decide`; one with arguments overrides
    :meth:`__init__` and :meth:`check_request`.

    :cvar name: the registered name a request stores
    """

    name: ClassVar[str] = ""

    def __init__(self, **args: Any) -> None:
        """
        take the request's ``policy_args``; the base takes none.

        :param args: the policy's arguments
        :ptype args: Any
        :raises RequestRefused: ``bad_policy_args`` when arguments are given that it does not take
        """
        if args:
            raise RequestRefused("bad_policy_args", f"policy {self.name!r} takes no arguments: {sorted(args)}")

    def quorum(self, request: ConversationRequest) -> int:
        """
        how many approvals settle one action, or answers settle a question.

        :param request: the request
        :ptype request: ConversationRequest
        :return: the count; at least one
        :rtype: int
        """
        return 1

    def check_request(self, request: ConversationRequest) -> None:
        """
        refuse a request this policy cannot settle; called when it is recorded.

        :param request: the request about to be stored
        :ptype request: ConversationRequest
        :return: nothing
        :rtype: None
        :raises RequestRefused: when the policy cannot settle it
        """
        return None

    def check_answer(self, request: ConversationRequest, decisions: Sequence[Mapping[str, Any]] | None) -> None:
        """
        refuse an answer this policy cannot count; called before it is stored.

        :param request: the request answered
        :ptype request: ConversationRequest
        :param decisions: the answer's HITL decisions, for an approval
        :ptype decisions: Sequence[Mapping[str, Any]] | None
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``edit_needs_single_approver`` for an edit counted with others
        """
        if decisions and self.quorum(request) > 1 and any(item.get("type") == "edit" for item in decisions):
            raise RequestRefused(
                "edit_needs_single_approver",
                f"policy {self.name!r} needs {self.quorum(request)} approvals; an edit would run arguments "
                "the others did not see",
            )

    def decide(self, request: ConversationRequest, answers: Sequence[Answer]) -> Verdict:
        """
        read the answers so far and say whether the request is settled.

        :param request: the request
        :ptype request: ConversationRequest
        :param answers: its answers, oldest first
        :ptype answers: Sequence[Answer]
        :return: the verdict
        :rtype: Verdict
        """
        if request.kind is RequestKind.APPROVAL:
            result = self._decide_approval(request, answers)
        elif request.kind is RequestKind.QUESTION:
            result = self._decide_question(request, answers)
        else:
            result = Verdict(settled=True, status=RequestStatus.SENT)
        return result

    def _decide_question(self, request: ConversationRequest, answers: Sequence[Answer]) -> Verdict:
        """
        settle a question once the quorum has answered.

        :param request: the question
        :ptype request: ConversationRequest
        :param answers: its answers, oldest first
        :ptype answers: Sequence[Answer]
        :return: the verdict; ``any`` keeps the first answer, the others every answer
        :rtype: Verdict
        """
        quorum = self.quorum(request)
        result = Verdict(settled=False)
        if len(answers) >= quorum:
            kept = tuple(answers[:1]) if quorum == 1 else tuple(answers)
            result = Verdict(settled=True, status=RequestStatus.ANSWERED, answers=kept)
        return result

    def _decide_approval(self, request: ConversationRequest, answers: Sequence[Answer]) -> Verdict:
        """
        settle each action on its own: a reject vetoes it, the quorum of approvals approves it.

        :param request: the approval
        :ptype request: ConversationRequest
        :param answers: its answers, oldest first
        :ptype answers: Sequence[Answer]
        :return: settled once every action is
        :rtype: Verdict
        """
        quorum = self.quorum(request)
        settled: list[Mapping[str, Any] | None] = []
        for index in range(request.action_count):
            votes = [
                answer.decisions[index] for answer in answers if answer.decisions and index < len(answer.decisions)
            ]
            veto = next((vote for vote in votes if vote.get("type") == "reject"), None)
            approving = [vote for vote in votes if vote.get("type") in _APPROVING]
            if veto is not None:
                settled.append(veto)
            elif len(approving) >= quorum:
                settled.append(approving[-1])
            else:
                settled.append(None)
        result = Verdict(settled=False)
        if all(item is not None for item in settled):
            decisions = tuple(item for item in settled if item is not None)
            kinds = {item.get("type") == "reject" for item in decisions}
            if kinds == {True}:
                status = RequestStatus.DENIED
            elif kinds == {False}:
                status = RequestStatus.APPROVED
            else:
                status = RequestStatus.PARTIAL
            result = Verdict(settled=True, status=status, decisions=decisions)
        return result


class AnyPolicy(RequestPolicy):
    """the default: one approval settles an action, the first answer settles a question."""

    name: ClassVar[str] = "any"


class AllPolicy(RequestPolicy):
    """every recipient must approve, or answer.

    a ``right:`` address has no list of holders to count, so a request under
    ``all`` that names one is refused when it is recorded.
    """

    name: ClassVar[str] = "all"

    def quorum(self, request: ConversationRequest) -> int:
        """
        every recipient.

        :param request: the request
        :ptype request: ConversationRequest
        :return: the number of recipients, at least one
        :rtype: int
        """
        return max(len(request.recipients), 1)

    def check_request(self, request: ConversationRequest) -> None:
        """
        refuse a request whose recipients cannot be counted.

        :param request: the request about to be stored
        :ptype request: ConversationRequest
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``all_needs_countable_recipients`` when it names a ``right:`` address
        """
        if any(address.kind is AddressKind.RIGHT for address in request.to):
            raise RequestRefused(
                "all_needs_countable_recipients",
                "policy 'all' cannot count the holders of a right; use n_of",
            )


class NOfPolicy(RequestPolicy):
    """``n`` approvals settle an action; ``n`` answers settle a question.

    :param n: how many, at least one
    :ptype n: int
    """

    name: ClassVar[str] = "n_of"

    def __init__(self, **args: Any) -> None:
        """
        take ``n``.

        :param args: ``{"n": <int>}`` and nothing else
        :ptype args: Any
        :raises RequestRefused: ``bad_policy_args`` when ``n`` is missing, not a positive int, or joined by others
        """
        n = args.pop("n", None)
        if args or not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise RequestRefused("bad_policy_args", "policy 'n_of' takes exactly n, a positive integer")
        self.n = n

    def quorum(self, request: ConversationRequest) -> int:
        """
        ``n``.

        :param request: the request
        :ptype request: ConversationRequest
        :return: ``n``
        :rtype: int
        """
        return self.n

    def check_request(self, request: ConversationRequest) -> None:
        """
        refuse more approvals than there are recipients to give them, when they can be counted.

        :param request: the request about to be stored
        :ptype request: ConversationRequest
        :return: nothing
        :rtype: None
        :raises RequestRefused: ``n_exceeds_recipients`` when ``n`` is larger than the countable recipients
        """
        countable = not any(address.kind is AddressKind.RIGHT for address in request.to)
        if countable and self.n > len(request.recipients):
            raise RequestRefused(
                "n_exceeds_recipients",
                f"n_of needs {self.n} but the request has {len(request.recipients)} recipients",
            )


_REGISTRY: Mapping[str, type[RequestPolicy]] = frozen()


def register_policy(policy: type[RequestPolicy]) -> type[RequestPolicy]:
    """
    make a policy class available by its name; usable as a class decorator.

    :param policy: the class; its :attr:`RequestPolicy.name` is the key
    :ptype policy: type[RequestPolicy]
    :return: the class, unchanged
    :rtype: type[RequestPolicy]
    :raises ValueError: when the name is empty, or taken by another class
    """
    global _REGISTRY
    if not policy.name:
        raise ValueError(f"{policy.__name__} has no name")
    existing = _REGISTRY.get(policy.name)
    if existing is not None and existing is not policy:
        raise ValueError(f"policy {policy.name!r} is already {existing.__name__}")
    _REGISTRY = with_entry(_REGISTRY, policy.name, policy)
    return policy


def registered_policies() -> tuple[str, ...]:
    """
    the names a request may use.

    :return: every registered name, sorted
    :rtype: tuple[str, ...]
    """
    return tuple(sorted(_REGISTRY))


def policy_for(name: str, args: Mapping[str, Any] | None = None) -> RequestPolicy:
    """
    build the policy a request names.

    :param name: the registered name
    :ptype name: str
    :param args: the request's ``policy_args``
    :ptype args: Mapping[str, Any] | None
    :return: the policy
    :rtype: RequestPolicy
    :raises RequestRefused: ``unknown_policy`` for an unregistered name; ``bad_policy_args`` from the class
    """
    policy = _REGISTRY.get(name)
    if policy is None:
        raise RequestRefused("unknown_policy", f"{name!r} is not one of {registered_policies()}")
    return policy(**dict(args or {}))


register_policy(AnyPolicy)
register_policy(AllPolicy)
register_policy(NOfPolicy)
