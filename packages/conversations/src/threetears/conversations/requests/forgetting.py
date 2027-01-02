"""
a request and its answers without what anybody wrote: what is kept once its words have been kept long enough.

who asked, whom, when, what came of it and who settled it stay. the text, a held call and its arguments, the choices, an
answer's value, a note and the app's own fields go.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any, Final

from threetears.conversations.requests.model import Answer, ConversationRequest

__all__ = ["answer_without_words", "request_without_words"]

#: what stays of the block of the payload that only the broker writes: what kind of message it is, and nothing of it
_BLOCK_STAYS: Final[frozenset[str]] = frozenset({"request_id", "wakes"})

#: what stays of a notice: what it tells of
_NOTICE_STAYS: Final[frozenset[str]] = frozenset(
    {"type", "event", "to", "by", "request_id", "conversation_id", "kind", "status", "wakes"}
)

#: what stays of an answer in the outcome: whose it is
_ANSWER_STAYS: Final[frozenset[str]] = frozenset({"answer_id", "answerer"})


def _only(said: Mapping[str, Any], stays: Collection[str]) -> dict[str, Any]:
    """
    some fields of a JSON object.

    :param said: the object
    :ptype said: Mapping[str, Any]
    :param stays: the fields
    :ptype stays: Collection[str]
    :return: those it has
    :rtype: dict[str, Any]
    """
    return {name: value for name, value in said.items() if name in stays}


def _verdicts(decisions: Collection[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """
    an approval's decisions without what was said with them.

    :param decisions: the decisions
    :ptype decisions: Collection[Mapping[str, Any]]
    :return: each one's type alone
    :rtype: list[dict[str, Any]]
    """
    return [_only(decision, {"type"}) for decision in decisions]


def request_without_words(
    request: ConversationRequest, *, now: datetime, keep: Collection[str] = ()
) -> ConversationRequest:
    """
    a settled request without its words.

    :param request: the request
    :ptype request: ConversationRequest
    :param now: when they go
    :ptype now: datetime
    :param keep: the fields of its payload that hold no words, by the app that wrote them
    :ptype keep: Collection[str]
    :return: what is kept
    :rtype: ConversationRequest
    """
    block = request.payload.get("request")
    said = block if isinstance(block, Mapping) else {}
    rest = _only(said, _BLOCK_STAYS)
    if request.notice is not None:
        rest["notice"] = _only(request.notice, _NOTICE_STAYS)
    outcome: dict[str, Any] | None = None
    if request.outcome is not None:
        outcome = {}
        if "decisions" in request.outcome:
            outcome["decisions"] = _verdicts(request.outcome["decisions"] or ())
        if "answers" in request.outcome:
            outcome["answers"] = [_only(answer, _ANSWER_STAYS) for answer in request.outcome["answers"] or ()]
    shape = request.answer_shape
    return replace(
        request,
        payload={**_only(request.payload, set(keep) - {"request"}), "request": rest},
        # as many choices as there were, each by its number: a shape of none is no shape
        answer_shape=replace(shape, choices=tuple(f"{at}" for at in range(1, len(shape.choices) + 1)), details={}),
        details={},
        made_against=None,
        outcome=outcome,
        close_note=None,
        date_words_gone=now,
        version=now,
    )


def answer_without_words(answer: Answer) -> Answer:
    """
    an answer without its words: who gave it, for whom, when, and a decision's yes or no.

    :param answer: the answer
    :ptype answer: Answer
    :return: what is kept
    :rtype: Answer
    """
    decisions = None if answer.decisions is None else tuple(_verdicts(answer.decisions))
    return replace(answer, decisions=decisions, value=None, text=None, details={})
