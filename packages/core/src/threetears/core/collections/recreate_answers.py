"""the writer's answer to a request for a delta file or a full, typed: one vocabulary (:class:`RecreateOutcome`), one
reader of the answer's text (:func:`recreate_answer`).

The writer answers over NATS with one word, perhaps followed by its progress
(:mod:`~threetears.core.collections.delta_recreate`); the requester reads that reply into a word it knows and hands it
on as text, ``<word>`` or ``<word>: <progress>`` (:data:`ANSWER_SEPARATOR`), which is what the copy's and the moved
keys' ask protocols answer (``copy_follower.FileRecreate``, ``moved_keys.FileAsk``: a product may stand its own
requester in). Every reader of such an answer reads it here, once, into :class:`RecreateAnswer`; none splits the text
itself, and a metric labelled by the outcome takes :class:`RecreateOutcome` alone, so its label set is the enum's.

A word this version does not know (a newer writer's, or a requester's own) is :attr:`RecreateOutcome.UNRECOGNISED`,
never another word's: its text is kept whole in :attr:`RecreateAnswer.detail`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = ["ANSWER_SEPARATOR", "RecreateAnswer", "RecreateOutcome", "recreate_answer"]

#: between an answer's outcome word and its detail (the writer's progress) in the text an ask protocol answers
ANSWER_SEPARATOR: Final = ": "


class RecreateOutcome(StrEnum):
    """the writer's answer to a request for a delta file or a full: the word it sends (the reply's first line), and
    the requester's own for a request no writer answered. The values are the wire's words and never change."""

    #: the file was written again under its name, from L3
    RECREATED = "recreated"
    #: the file reads whole: nothing written
    PRESENT = "present"
    #: a commit too big to list: the table is handed to decision 28's recovery, whose full the copy waits for
    RECOVERING = "recovering"
    #: no lease holder answered (requester side only): asked again
    NO_WRITER = "no_writer"
    #: the writer's recreation raised, or the request was refused (requester side only): asked again
    FAILED = "failed"
    #: a load's intent record whose loading writer may still be loading: nothing written, asked again
    PENDING = "pending"
    #: a load's intent record a later record of the table names the same file in: that record alone applies it
    SUPERSEDED = "superseded"
    #: the file is gone and the current full covers it by its name (decisions 53 and 54: a fold that deletes took it
    #: once every copy known was past it): never written again from L3; the copy takes that change from the full
    COVERED = "covered"
    #: a state's part a copy asked to be cut by run (decision 57) is cut in run-range pieces in the current full
    RANGED = "ranged"
    #: the writer's next fold round rewrites that part cut by run: the copy looks again after a wait
    RANGING = "ranging"
    #: the writer cannot cut that part by run: the copy loads it whole
    UNRANGED = "unranged"
    #: a reader's ask for a named file whose epoch's record the log no longer holds (past its retention, or lost):
    #: nothing written, and no recovery of the table started for it
    RECORD_NOT_IN_LOG = "record_not_in_log"
    #: a reader's ask for a named file whose commit lists no keys (a commit too big to list, or a failed load's
    #: request whose file is gone and whose record names no prefix): its keys were only in the file, so it cannot be
    #: rebuilt by key; nothing written, and no recovery of the table started for it (a copy's ask starts decision 28's)
    KEYS_NOT_LISTED = "keys_not_listed"
    #: a reader's named ask for a file whose record has left the log, whose list entry names no bracket to read its
    #: rows back by: nothing written, and no recovery of the table started
    NO_BRACKET = "no_bracket"
    #: (reader side only, never sent) an answer whose word this version does not know: its text is
    #: :attr:`RecreateAnswer.detail`, whole
    UNRECOGNISED = "unrecognised"


@dataclass(frozen=True, slots=True)
class RecreateAnswer:
    """an ask's answer, read once (:func:`recreate_answer`).

    :ivar outcome: the writer's word; :attr:`RecreateOutcome.UNRECOGNISED` for one this version does not know
    :ivar detail: what followed the word (the writer's progress, ``rebuilding from L3: n of m tables read``); for an
        unrecognised answer, its whole text; empty for none
    """

    outcome: RecreateOutcome
    detail: str = ""


def recreate_answer(answer: str) -> RecreateAnswer:
    """an ask's answer text (``<word>`` or ``<word>: <detail>``, as ``DeltaRecreateRequester`` hands it on) read into
    its outcome and detail: the one reader of that text.

    :param answer: the answer as an ask protocol returned it
    :ptype answer: str
    :return: its outcome, and what followed the word
    :rtype: RecreateAnswer
    """
    word, separated, detail = answer.partition(ANSWER_SEPARATOR)
    try:
        outcome = RecreateOutcome(word)
    except ValueError:
        # NOSILENT: an answer this version does not know is its own outcome, its text kept whole for the log
        return RecreateAnswer(RecreateOutcome.UNRECOGNISED, answer)
    if outcome is RecreateOutcome.UNRECOGNISED:
        return RecreateAnswer(outcome, answer)
    return RecreateAnswer(outcome, detail if separated else "")
