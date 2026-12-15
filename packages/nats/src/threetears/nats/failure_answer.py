"""the answer a request gets when its handler fails before answering, and how a caller reads it.

A request carries a return address. When the handler on the other side raised before anything was sent to that
address, the caller used to hear nothing and wait out its whole timeout, learning only "no answer". Now the
responder's client sends ONE failure answer to the address instead (owner-agreed 2026-12-03, design
``design-failed-request-answer.md`` in the reports repo), and every request path of the caller's client raises
:class:`~threetears.nats.errors.RequestFailedError` the moment it arrives.

**Only a request that says it expects an answer gets one.** A return address alone proves nothing: a JetStream
publish carries its acknowledgement inbox as the return address, and a failure answer sent there would break that
publish; a raw nats-py requester could not decode one. So every request this client sends carries
:data:`_EXPECTS_ANSWER_HEADER` (:func:`request_headers`), and a responder answers a failure only for a message that
carries it and a return address. Anything else is handled exactly as before.

**The wire shape.** Two headers and an empty body: :data:`_FAILED_HEADER` names the kind
(:class:`~threetears.nats.errors.RequestFailureKind`, ``busy`` or ``broke``) and :data:`_REFERENCE_HEADER` a short
code generated per failure, which the responder also writes on its own log line, so one search finds it. Never the
error's text, type or traceback: the caller is often a pod, and error text can carry table names or pieces of a
statement. Headers rather than a body, so no decoder of a real payload can take it for one, and an answer whose
size never varies (about 90 bytes of headers). Named as the family's other header is
(``Threetears-Original-Subject``); not a NATS ``Status`` line, which is the server's own and which nats-py reads.

**"Already answered" is known per message.** The dispatch opens a :class:`AnswerLatch` for each request that
expects an answer, for the duration of its handler (:func:`answering`), and every publish the client makes marks it
(:func:`note_published`) when it is the answer (its subject is the return address) or hands the request on (its
reply subject is the return address: a relay forwarding the request, whose final responder then owes the answer; the
forward carries the expectation with it, :func:`forwarded_headers`). The latch lives in a context variable, so each
handler sees its own and nothing outlives the message: no map of reply subjects that grows. A handler that answered,
or handed the request on, and then failed sends nothing more.

**Busy is declared, never guessed.** Only a failure that IS a :class:`~threetears.observe.failures.ResourceBusyError`
answers ``busy``: the responder ran out of a resource it waits for (a used-up connection pool is the first), so the
step that needed it did not run. Earlier steps of the same handler may have; whether sending again is safe is the
caller's to know. Anything else answers ``broke``.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from threetears.observe.failures import ResourceBusyError
from threetears.observe.metrics import counter

from threetears.nats.errors import RequestBusyError, RequestFailedError, RequestFailureKind

__all__ = [
    "FAILURE_ANSWERS_SENT",
    "AnswerLatch",
    "answering",
    "failure_answer_error",
    "failure_answer_headers",
    "failure_kind",
    "forwarded_headers",
    "new_reference",
    "note_published",
    "request_headers",
]

#: the header every request this client sends carries: the sender waits for an answer and reads a failure answer
_EXPECTS_ANSWER_HEADER: Final[str] = "Threetears-Expects-Answer"

#: the header that marks a reply as a failure answer and names its kind (``busy`` or ``broke``)
_FAILED_HEADER: Final[str] = "Threetears-Request-Failed"

#: the header carrying the failure's reference code, the one on the responder's log line
_REFERENCE_HEADER: Final[str] = "Threetears-Failure-Reference"

#: random bytes in a reference: 8 hex characters, unique enough to find one line in a day's logs
_REFERENCE_BYTES: Final[int] = 4

#: the headers of every request this client sends; read-only, shared by every send
_REQUEST_HEADERS: Final[Mapping[str, str]] = MappingProxyType({_EXPECTS_ANSWER_HEADER: "1"})

#: failure answers a responder sent, by kind (``busy``, ``broke``); a rise in ``broke`` is handlers failing
#: unplanned, in ``busy`` a responder short of a resource it waits for
FAILURE_ANSWERS_SENT = counter(
    "threetears_nats_failure_answers_sent",
    description="failure answers sent to requests whose handler failed before answering, by kind (busy, broke)",
    label_names=("kind",),
)


@dataclass(slots=True)
class AnswerLatch:
    """whether the handler of one request has answered it, or handed it on, yet.

    :ivar reply_subject: the request's return address
    :ivar answered: set once a publish to that address, or one handing the request on with it, left this client
    """

    reply_subject: str
    answered: bool = False


#: the latch of the request whose handler runs in this context; ``None`` outside a handler, or for a message that
#: expects no answer. a context variable, so concurrent handlers each see their own
_ANSWERING: ContextVar[AnswerLatch | None] = ContextVar("threetears_nats_answering", default=None)


def request_headers() -> dict[str, str]:
    """the headers a request this client sends carries: it expects an answer, a failure answer included.

    :return: the headers, a new dict the send takes
    :rtype: dict[str, str]
    """
    return dict(_REQUEST_HEADERS)


@contextmanager
def answering(reply_subject: str | None, headers: Mapping[str, str] | None) -> Iterator[AnswerLatch | None]:
    """hold a latch for one message's handler when the message is a request that expects an answer.

    :param reply_subject: the message's return address, ``None`` (or empty) for a message that carries none
    :ptype reply_subject: str | None
    :param headers: the message's headers, ``None`` for none
    :ptype headers: Mapping[str, str] | None
    :return: the latch, ``None`` for a message that expects no answer (no return address, or not a request this
        family's client sent: a JetStream publish's acknowledgement inbox, a raw nats-py request)
    :rtype: Iterator[AnswerLatch | None]
    """
    expects = headers is not None and _EXPECTS_ANSWER_HEADER in headers
    latch = AnswerLatch(reply_subject) if expects and reply_subject else None
    token = _ANSWERING.set(latch)
    try:
        yield latch
    finally:
        _ANSWERING.reset(token)


def forwarded_headers(reply_to: str | None) -> dict[str, str] | None:
    """the headers a publish carries when it hands the running handler's request on with its return address.

    :param reply_to: the publish's reply subject, ``None`` for none
    :ptype reply_to: str | None
    :return: the request headers when ``reply_to`` is the running request's return address, else ``None``
    :rtype: dict[str, str] | None
    """
    latch = _ANSWERING.get()
    hands_on = latch is not None and reply_to is not None and latch.reply_subject == reply_to
    return request_headers() if hands_on else None


def note_published(subject: str, *, reply_to: str | None = None) -> None:
    """mark the running handler's request answered when a publish answered it or handed it on.

    Called by every publish of the client after it left. A publish to the return address is the answer; one that
    carries the return address as its own reply subject hands the request on, and whoever it reaches owes the answer.
    Any other publish, or one outside a handler, changes nothing.

    :param subject: the subject just published to
    :ptype subject: str
    :param reply_to: the publish's reply subject, ``None`` for none
    :ptype reply_to: str | None
    :return: nothing
    :rtype: None
    """
    latch = _ANSWERING.get()
    if latch is not None and latch.reply_subject in (subject, reply_to):
        latch.answered = True


def failure_kind(failure: BaseException) -> RequestFailureKind:
    """what a handler's failure tells its caller: ``busy`` only when the failure declares a resource ran out.

    :param failure: what the handler raised
    :ptype failure: BaseException
    :return: the kind
    :rtype: RequestFailureKind
    """
    return RequestFailureKind.BUSY if isinstance(failure, ResourceBusyError) else RequestFailureKind.BROKE


def new_reference() -> str:
    """a fresh reference code for one failure.

    :return: 8 hex characters
    :rtype: str
    """
    return secrets.token_hex(_REFERENCE_BYTES)


def failure_answer_headers(kind: RequestFailureKind, reference: str) -> dict[str, str]:
    """the headers of a failure answer; its body is empty.

    :param kind: what the failure tells the caller
    :ptype kind: RequestFailureKind
    :param reference: the code on the responder's log line
    :ptype reference: str
    :return: the headers, a new dict the publish takes
    :rtype: dict[str, str]
    """
    return {_FAILED_HEADER: kind.value, _REFERENCE_HEADER: reference}


def failure_answer_error(*, subject: str, headers: Mapping[str, str] | None) -> RequestFailedError | None:
    """the error a reply raises when it is a failure answer, ``None`` for any other reply.

    A kind this release does not name reads as ``broke``: nothing is promised about the work.

    :param subject: the subject the request was sent on
    :ptype subject: str
    :param headers: the reply's headers, ``None`` for none
    :ptype headers: Mapping[str, str] | None
    :return: the error to raise, or ``None``
    :rtype: RequestFailedError | None
    """
    error: RequestFailedError | None = None
    if headers is not None and _FAILED_HEADER in headers:
        reference = headers.get(_REFERENCE_HEADER, "")
        if headers[_FAILED_HEADER] == RequestFailureKind.BUSY.value:
            error = RequestBusyError(subject=subject, reference=reference)
        else:
            error = RequestFailedError(subject=subject, kind=RequestFailureKind.BROKE, reference=reference)
    return error
