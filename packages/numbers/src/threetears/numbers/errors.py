"""The named errors of the number service client, one for each answer that is not a success.

Every error takes its facts in ``__init__`` and builds its message from them, so each mixes in
:class:`~threetears.interfaces.errors.PicklesWhole` and crosses a process boundary as itself, with its type, text and
attributes.

No error ever holds or shows the caller token. A token reference (``env://NAME``, ``file:///path``) may appear; a
reference that is not one of those shapes is never shown, in case it is the token itself.

For an append, the errors split three ways:

- **not committed**, for certain: :class:`HeadMovedError`, :class:`NotWriterError`, :class:`FloorNotSetError`,
  :class:`EntryTooLargeError`, :class:`BadRequestError`, :class:`UnauthorizedError` and
  :class:`NumbersUnavailableError` (no attempt reached a copy);
- **not known**: :class:`AppendOutcomeUnknownError`. Sending the same append again, with the same request id, is safe;
- anything else is :class:`UnexpectedAnswerError`, an answer this client does not understand.
"""

from __future__ import annotations

from threetears.interfaces.errors import PicklesWhole

__all__ = [
    "AppendOutcomeUnknownError",
    "BadRequestError",
    "EntryTooLargeError",
    "FloorNotSetError",
    "HeadMovedError",
    "NotReadyError",
    "NotWriterError",
    "NumbersError",
    "NumbersUnavailableError",
    "OutcomeUnknownError",
    "TokenReferenceError",
    "UnauthorizedError",
    "UnexpectedAnswerError",
    "WriterHeldError",
]


class NumbersError(Exception):
    """Every error the number service client raises."""


class TokenReferenceError(PicklesWhole, NumbersError):
    """The caller token reference is not ``env://NAME`` or ``file:///path``, or it does not give a usable token.

    :ivar reference: the reference, or ``""`` when it was not a reference at all (it is then never shown)
    :ivar why: what is wrong with it
    """

    def __init__(self, reference: str, why: str) -> None:
        """Build the error.

        :param reference: the reference, or ``""`` when it must not be shown
        :ptype reference: str
        :param why: what is wrong with it
        :ptype why: str
        """
        self.reference = reference
        self.why = why
        shown = reference or "(not shown: it is not env://NAME or file:///path, so it may be the token itself)"
        super().__init__(f"caller token reference {shown}: {why}")


class NumbersUnavailableError(PicklesWhole, NumbersError):
    """No copy of the service took the call: each attempt failed to connect, or the copy refused it before acting.

    Nothing was done, so an append that raises this was not committed.

    :ivar call: the call (``claim``, ``append``, ...)
    :ivar reasons: one line per failed attempt
    """

    def __init__(self, call: str, reasons: tuple[str, ...]) -> None:
        """Build the error.

        :param call: the call
        :ptype call: str
        :param reasons: one line per failed attempt
        :ptype reasons: tuple[str, ...]
        """
        self.call = call
        self.reasons = reasons
        super().__init__(
            f"{call}: no copy of the number service took the call, so nothing was done: {'; '.join(reasons)}"
        )


class NotReadyError(NumbersUnavailableError):
    """Every copy tried answered ``not_ready``: it has not yet compared its data with a peer, or an alarm closed it.

    Nothing was done. ``/readyz`` on each copy says why.
    """


class UnauthorizedError(PicklesWhole, NumbersError):
    """A copy refused the caller token (401).

    :ivar call: the call
    :ivar endpoint: the copy that refused it
    :ivar reference: where the token was read from
    """

    def __init__(self, call: str, endpoint: str, reference: str) -> None:
        """Build the error.

        :param call: the call
        :ptype call: str
        :param endpoint: the copy that refused it
        :ptype endpoint: str
        :param reference: where the token was read from
        :ptype reference: str
        """
        self.call = call
        self.endpoint = endpoint
        self.reference = reference
        super().__init__(
            f"{call}: the copy at {endpoint} refused the caller token read from {reference}; "
            "check that the reference gives the service's caller token"
        )


class BadRequestError(PicklesWhole, NumbersError):
    """The service refused the request as malformed (400): a bad log name, request id, table or file name.

    Nothing was written.

    :ivar call: the call
    :ivar detail: the service's own words
    """

    def __init__(self, call: str, detail: str) -> None:
        """Build the error.

        :param call: the call
        :ptype call: str
        :param detail: the service's own words
        :ptype detail: str
        """
        self.call = call
        self.detail = detail
        super().__init__(f"{call}: the number service refused the request: {detail}")


class EntryTooLargeError(PicklesWhole, NumbersError):
    """The entry is over the service's limit once stored. An entry points to a file: put data in the file.

    :ivar size: the stored size in bytes, when known
    :ivar limit: the limit in bytes
    :ivar detail: how the size was found
    """

    def __init__(self, size: int | None, limit: int, detail: str) -> None:
        """Build the error.

        :param size: the stored size in bytes, or ``None`` when the service did not say
        :ptype size: int | None
        :param limit: the limit in bytes
        :ptype limit: int
        :param detail: how the size was found
        :ptype detail: str
        """
        self.size = size
        self.limit = limit
        self.detail = detail
        super().__init__(
            f"entry too large: {detail}; the limit is {limit} bytes. An entry points to a file; put data in the file"
        )


class WriterHeldError(PicklesWhole, NumbersError):
    """Another writer holds the log's pass (``writer_held``). Wait for it to be released or to run out.

    :ivar log: the log
    :ivar head: the log's head when the claim was refused
    """

    def __init__(self, log: str, head: int) -> None:
        """Build the error.

        :param log: the log
        :ptype log: str
        :param head: the log's head
        :ptype head: int
        """
        self.log = log
        self.head = head
        super().__init__(f"log {log}: another writer holds the pass (head {head})")


class NotWriterError(PicklesWhole, NumbersError):
    """The token no longer holds the log's pass (``not_writer``). Never repeated: the writer stops and claims again.

    :ivar log: the log
    :ivar head: the log's head, when the answer gave it
    """

    def __init__(self, log: str, head: int | None) -> None:
        """Build the error.

        :param log: the log
        :ptype log: str
        :param head: the log's head, or ``None`` when the answer did not give it
        :ptype head: int | None
        """
        self.log = log
        self.head = head
        at = "" if head is None else f" (head {head})"
        super().__init__(f"log {log}: this token no longer holds the writer's pass{at}")


class HeadMovedError(PicklesWhole, NumbersError):
    """The log's head is not the one the append expected (``head_moved``), or entry ``expect_head + 1`` holds another
    request. The append was not committed. Never repeated: the writer re-plans from the head.

    :ivar log: the log
    :ivar expect_head: the head the append expected
    :ivar head: the head the service saw
    """

    def __init__(self, log: str, expect_head: int, head: int) -> None:
        """Build the error.

        :param log: the log
        :ptype log: str
        :param expect_head: the head the append expected
        :ptype expect_head: int
        :param head: the head the service saw
        :ptype head: int
        """
        self.log = log
        self.expect_head = expect_head
        self.head = head
        super().__init__(f"log {log}: the append expected head {expect_head} and the head is {head}; not committed")


class FloorNotSetError(PicklesWhole, NumbersError):
    """The service was restored from a snapshot and its floors are not set yet (``floor_not_set``): appends are
    refused until ``scripts/numbers/restore-floor.sh`` runs. Not committed.

    :ivar log: the log
    :ivar head: the log's head
    """

    def __init__(self, log: str, head: int) -> None:
        """Build the error.

        :param log: the log
        :ptype log: str
        :param head: the log's head
        :ptype head: int
        """
        self.log = log
        self.head = head
        super().__init__(
            f"log {log}: the number service was restored and refuses appends until scripts/numbers/restore-floor.sh "
            f"sets every log's floor (head {head}); not committed"
        )


class OutcomeUnknownError(PicklesWhole, NumbersError):
    """A call that changes something reached a copy, and no answer says whether it took effect.

    For a claim: the pass may be held under a token nobody knows; it runs out after its TTL. For a renew: the pass
    may not have been renewed. For a release: the pass may still be held until its TTL.

    :ivar call: the call
    :ivar log: the log
    :ivar reasons: one line per attempt that ended without a known answer
    """

    def __init__(self, call: str, log: str, reasons: tuple[str, ...]) -> None:
        """Build the error.

        :param call: the call
        :ptype call: str
        :param log: the log
        :ptype log: str
        :param reasons: one line per attempt that ended without a known answer
        :ptype reasons: tuple[str, ...]
        """
        self.call = call
        self.log = log
        self.reasons = reasons
        super().__init__(f"{call} on log {log}: the outcome is not known: {'; '.join(reasons)}")


class AppendOutcomeUnknownError(PicklesWhole, NumbersError):
    """An append may or may not be committed, and repeating it and reading it back did not settle which.

    Never assume it failed. Sending the same append again, with the same request id, expected head and token, is
    safe: a committed one answers committed again.

    :ivar log: the log
    :ivar expect_head: the head the append expected
    :ivar request_id: the append's request id
    :ivar reasons: one line per attempt, and what the read-back found
    """

    def __init__(self, log: str, expect_head: int, request_id: str, reasons: tuple[str, ...]) -> None:
        """Build the error.

        :param log: the log
        :ptype log: str
        :param expect_head: the head the append expected
        :ptype expect_head: int
        :param request_id: the append's request id
        :ptype request_id: str
        :param reasons: one line per attempt, and what the read-back found
        :ptype reasons: tuple[str, ...]
        """
        self.log = log
        self.expect_head = expect_head
        self.request_id = request_id
        self.reasons = reasons
        super().__init__(
            f"append {request_id} to log {log} at {expect_head + 1}: not known whether it is committed; "
            f"send the same request again: {'; '.join(reasons)}"
        )


class UnexpectedAnswerError(PicklesWhole, NumbersError):
    """The service answered something this client does not understand.

    :ivar call: the call
    :ivar status: the HTTP status
    :ivar detail: what was wrong with the answer
    """

    def __init__(self, call: str, status: int, detail: str) -> None:
        """Build the error.

        :param call: the call
        :ptype call: str
        :param status: the HTTP status
        :ptype status: int
        :param detail: what was wrong with the answer
        :ptype detail: str
        """
        self.call = call
        self.status = status
        self.detail = detail
        super().__init__(f"{call}: unexpected answer from the number service (HTTP {status}): {detail}")
