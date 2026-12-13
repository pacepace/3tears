"""The number service client: claim, renew and release a log's writer pass, append an entry, read entries.

**The repeat rule for an append.** A timeout, a dropped connection or a 503 (``unknown``, or ``not_ready``) means the
outcome is unknown, never that the append failed. The client sends the SAME request (same request id, expected head
and token) again, to the next copy, with a growing pause, a bounded number of times. The service answers a repeat of
a committed append ``committed`` again. If no attempt gives a definite answer, or a repeat is refused, the client reads
entry ``expect_head + 1`` back and compares its request id and token. It answers committed or not committed only when
it knows: when the entry is there, or when the log can no longer take this append (its head has passed the number,
or the token has lost the pass). Otherwise it raises :class:`~threetears.numbers.errors.AppendOutcomeUnknownError`.
It never sends an append again under a new request id.

**The other calls.** Any call goes to the next copy when the connection fails or a copy is not ready. A read and a
renew are also repeated after an unknown answer, since repeating them changes nothing. A release is too: if the pass
is gone when the repeat arrives, it is released either way. A claim is never repeated after an unknown answer,
because the first may have taken the pass under a token nobody heard.

**The caller token** is given by reference (``env://NAME`` or ``file:///path``) and read at each attempt. It is never
logged and never part of an error, a log line or this object's ``repr``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import TracebackType
from typing import Any, Final, Self

import httpx
from threetears.numbers._token import check_token_reference, resolve_caller_token
from threetears.numbers._transport import Answer, NoAnswerError, NotSentError, Transport
from threetears.numbers.entries import (
    MAX_ENTRY_BYTES,
    Committed,
    Entry,
    EntryContent,
    KeyRange,
    ReadPage,
    WriterPass,
    stored_entry_json,
)
from threetears.numbers.errors import (
    AppendOutcomeUnknownError,
    BadRequestError,
    EntryTooLargeError,
    FloorNotSetError,
    HeadMovedError,
    NotReadyError,
    NotWriterError,
    NumbersError,
    NumbersUnavailableError,
    OutcomeUnknownError,
    UnauthorizedError,
    UnexpectedAnswerError,
    WriterHeldError,
)
from threetears.observe import get_logger, retry_bounded

__all__ = ["NumbersClient"]

logger = get_logger(__name__)

#: the service's limits (services/numbers/store.go)
_MAX_READ_LIMIT: Final = 1000
_MAX_READ_WAIT_SECONDS: Final = 60.0
_MIN_TTL_SECONDS: Final = 2
_MAX_TTL_SECONDS: Final = 60

#: a copy's base URL: scheme, host and port, nothing after
_ENDPOINT: Final = re.compile(r"^https?://[^/?#\s]+$")


class _Unsent(Exception):
    """An attempt that reached no copy, or that a copy refused before acting (``not_ready``)."""


class _Unknown(Exception):
    """An attempt that may have reached a copy, with no definite answer."""


@dataclass
class _Trail:
    """What the attempts of one call met, for the error that ends it.

    :ivar unsent: one line per attempt that reached no copy or that a copy refused before acting
    :ivar unknown: one line per attempt whose outcome is not known
    :ivar not_ready: how many attempts a copy answered ``not_ready``
    """

    unsent: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    not_ready: int = 0


class NumbersClient:
    """An async client for the number service's three copies.

    Use one per process, as an async context manager or closed with :meth:`aclose`.
    """

    def __init__(
        self,
        endpoints: Sequence[str],
        *,
        caller_token_ref: str,
        timeout_seconds: float = 10.0,
        attempts: int = 6,
        first_pause_seconds: float = 0.2,
        max_pause_seconds: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Make the client. Nothing is sent and the token is not read until the first call.

        :param endpoints: each copy's base URL (``http://numbers-0.numbers:8080``); a call starts at the copy that
            last answered and moves to the next when one fails
        :ptype endpoints: Sequence[str]
        :param caller_token_ref: where the caller token is read from, at each call: ``env://NAME`` or ``file:///path``
        :ptype caller_token_ref: str
        :param timeout_seconds: how long one attempt may take, before a read's wait (the service bounds its own
            store calls at 5 s)
        :ptype timeout_seconds: float
        :param attempts: how many attempts a call may make, across the copies, before it gives up
        :ptype attempts: int
        :param first_pause_seconds: the pause after the first failed attempt; it doubles after each one
        :ptype first_pause_seconds: float
        :param max_pause_seconds: the longest pause
        :ptype max_pause_seconds: float
        :param transport: the HTTP transport; ``None`` is httpx's own
        :ptype transport: httpx.AsyncBaseTransport | None
        :raises ValueError: when there is no endpoint, an endpoint is not a base URL, or a bound is out of range
        :raises TokenReferenceError: when the reference is not ``env://NAME`` or ``file:///path``
        """
        if not endpoints:
            raise ValueError("the number service client needs at least one endpoint")
        for endpoint in endpoints:
            if _ENDPOINT.match(endpoint.rstrip("/")) is None:
                raise ValueError(f"endpoint {endpoint!r} is not a base URL (http://host:port, nothing after)")
        if attempts < 1 or timeout_seconds <= 0 or not 0 < first_pause_seconds <= max_pause_seconds:
            raise ValueError("attempts must be at least 1, the timeout above 0, and 0 < first pause <= max pause")
        check_token_reference(caller_token_ref)
        self._endpoints = tuple(endpoint.rstrip("/") for endpoint in endpoints)
        self._token_ref = caller_token_ref
        self._attempts = attempts
        self._first_pause = first_pause_seconds
        self._max_pause = max_pause_seconds
        self._next = 0
        self._http = Transport(timeout_seconds=timeout_seconds, transport=transport)

    def __repr__(self) -> str:
        """The endpoints and the token's reference; never the token.

        :return: the text
        :rtype: str
        """
        return f"NumbersClient(endpoints={list(self._endpoints)!r}, caller_token_ref={self._token_ref!r})"

    async def __aenter__(self) -> Self:
        """Use the client.

        :return: the client
        :rtype: Self
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the client.

        :param exc_type: the type of an error leaving the block, if any
        :ptype exc_type: type[BaseException] | None
        :param exc: the error, if any
        :ptype exc: BaseException | None
        :param tb: its traceback, if any
        :ptype tb: TracebackType | None
        """
        await self.aclose()

    async def aclose(self) -> None:
        """Close the client's connections."""
        await self._http.aclose()

    async def claim(self, log: str, writer_id: str, ttl_seconds: int) -> WriterPass:
        """Take the log's writer pass, if nobody holds it.

        :param log: the log (``[A-Za-z_][A-Za-z0-9_]{0,63}``)
        :ptype log: str
        :param writer_id: who is taking it (``[A-Za-z0-9_.:-]{1,128}``)
        :ptype writer_id: str
        :param ttl_seconds: how long the pass lasts unless renewed, 2 to 60
        :ptype ttl_seconds: int
        :return: the pass, with its token
        :rtype: WriterPass
        :raises WriterHeldError: when another writer holds it
        :raises OutcomeUnknownError: when a copy may have taken the claim and did not answer; the pass may be held
            under a token nobody knows until its TTL runs out
        :raises NumbersUnavailableError: when no copy took the call
        """
        if not _MIN_TTL_SECONDS <= ttl_seconds <= _MAX_TTL_SECONDS:
            raise ValueError(f"ttl_seconds must be {_MIN_TTL_SECONDS} to {_MAX_TTL_SECONDS}, not {ttl_seconds}")
        body = {"log": log, "writer_id": writer_id, "ttl_seconds": ttl_seconds}
        trail = _Trail()
        try:
            answer = await self._exchange("claim", "/v1/claim", body, trail, repeat_unknown=False)
        except _Unsent, _Unknown:
            raise self._no_answer("claim", log, trail) from None
        if answer.status == 200 and answer.result == "claimed":
            return WriterPass(
                log=log,
                writer_id=writer_id,
                token=_int_field("claim", answer, "token"),
                head=_int_field("claim", answer, "head"),
            )
        if answer.status == 409 and answer.result == "writer_held":
            raise WriterHeldError(log, _int_field("claim", answer, "head"))
        raise self._refusal("claim", answer)

    async def renew(self, log: str, token: int) -> None:
        """Keep the writer's pass alive for another TTL.

        :param log: the log
        :ptype log: str
        :param token: the pass's token
        :ptype token: int
        :raises NotWriterError: when the token no longer holds the pass
        :raises OutcomeUnknownError: when no attempt said whether the pass was renewed
        :raises NumbersUnavailableError: when no copy took the call
        """
        trail = _Trail()
        try:
            answer = await self._exchange("renew", "/v1/renew", {"log": log, "token": token}, trail)
        except _Unsent, _Unknown:
            raise self._no_answer("renew", log, trail) from None
        if answer.status == 200 and answer.result == "renewed":
            return
        if answer.status == 409 and answer.result == "not_writer":
            raise NotWriterError(log, None)
        raise self._refusal("renew", answer)

    async def release(self, log: str, token: int) -> None:
        """Give the writer's pass up, so the next writer need not wait out the TTL.

        If an attempt's outcome was unknown and a repeat finds the token no longer holds the pass, the pass is
        released either way and this returns.

        :param log: the log
        :ptype log: str
        :param token: the pass's token
        :ptype token: int
        :raises NotWriterError: when the token did not hold the pass
        :raises OutcomeUnknownError: when no attempt said whether the pass was released
        :raises NumbersUnavailableError: when no copy took the call
        """
        trail = _Trail()
        try:
            answer = await self._exchange("release", "/v1/release", {"log": log, "token": token}, trail)
        except _Unsent, _Unknown:
            raise self._no_answer("release", log, trail) from None
        if answer.status == 200 and answer.result == "released":
            return
        if answer.status == 409 and answer.result == "not_writer":
            if trail.unknown:
                return
            raise NotWriterError(log, None)
        raise self._refusal("release", answer)

    async def read(self, log: str, after: int, limit: int = _MAX_READ_LIMIT, wait_seconds: float = 0.0) -> ReadPage:
        """The first entries after ``after``, in order, and the log's head.

        :param log: the log
        :ptype log: str
        :param after: the number to read after (0 for the start)
        :ptype after: int
        :param limit: the most entries to return, 1 to 1000
        :ptype limit: int
        :param wait_seconds: with nothing to return, how long the service holds the call open for an entry, 0 to 60
        :ptype wait_seconds: float
        :return: the entries, the head and how far the log was pruned
        :rtype: ReadPage
        :raises NumbersUnavailableError: when no copy answered
        :raises NumbersError: for any other refusal
        """
        if after < 0 or not 1 <= limit <= _MAX_READ_LIMIT or not 0 <= wait_seconds <= _MAX_READ_WAIT_SECONDS:
            raise ValueError(
                f"after must be 0 or more, limit 1 to {_MAX_READ_LIMIT} and wait_seconds 0 to {_MAX_READ_WAIT_SECONDS}"
            )
        body = {"log": log, "after": after, "limit": limit, "wait_seconds": wait_seconds}
        trail = _Trail()
        try:
            answer = await self._exchange("read", "/v1/read", body, trail, extra_seconds=wait_seconds)
        except _Unsent, _Unknown:
            raise self._unavailable("read", trail) from None
        if answer.status != 200:
            raise self._refusal("read", answer)
        entries = answer.body.get("entries")
        if not isinstance(entries, list):
            raise UnexpectedAnswerError("read", answer.status, "no entries list")
        return ReadPage(
            entries=tuple(_entry(item) for item in entries),
            head=_int_field("read", answer, "head"),
            pruned_through=_int_field("read", answer, "pruned_through", default=0),
        )

    async def append(self, log: str, expect_head: int, token: int, request_id: str, entry: EntryContent) -> Committed:
        """Commit ``entry`` as number ``expect_head + 1``, if the head is still ``expect_head`` and ``token`` still holds
        the pass. An unknown outcome is settled by repeating the same request and reading it back (module docstring).

        :param log: the log
        :ptype log: str
        :param expect_head: the head the writer planned from
        :ptype expect_head: int
        :param token: the writer pass's token
        :ptype token: int
        :param request_id: this append's id (``[A-Za-z0-9_.:-]{1,128}``); a repeat must carry the same one
        :ptype request_id: str
        :param entry: what the entry points to
        :ptype entry: EntryContent
        :return: the commit
        :rtype: Committed
        :raises EntryTooLargeError: when the entry would be over 4 KiB once stored (checked before sending)
        :raises HeadMovedError: when the head is not ``expect_head``, or entry ``expect_head + 1`` holds another
            request: not committed
        :raises NotWriterError: when the token no longer holds the pass: not committed
        :raises FloorNotSetError: when the service was restored and its floors are not set yet: not committed
        :raises NumbersUnavailableError: when no attempt reached a copy: not committed
        :raises AppendOutcomeUnknownError: when it is still not known whether the append is committed
        """
        size = len(stored_entry_json(log, expect_head + 1, token, request_id, entry).encode("utf-8"))
        if size > MAX_ENTRY_BYTES:
            raise EntryTooLargeError(size, MAX_ENTRY_BYTES, f"the entry would be {size} bytes once stored")
        body = {
            "log": log,
            "expect_head": expect_head,
            "token": token,
            "request_id": request_id,
            "tables": list(entry.tables),
            "file": entry.file,
            "sha256": entry.sha256,
            "ranges": [{"table": r.table, "first": r.first, "last": r.last} for r in entry.ranges],
        }
        trail = _Trail()
        try:
            answer = await self._exchange("append", "/v1/append", body, trail)
        except _Unsent, _Unknown:
            if not trail.unknown:
                raise self._unavailable("append", trail) from None
            return await self._settle(log, expect_head, token, request_id, trail, None)
        if answer.status == 200 and answer.result == "committed":
            return Committed(
                log=log,
                number=_int_field("append", answer, "number"),
                head=_int_field("append", answer, "head"),
                revision=_int_field("append", answer, "revision"),
                read_back=False,
            )
        refusal = self._append_refusal(log, expect_head, answer)
        if not trail.unknown:
            raise refusal
        return await self._settle(log, expect_head, token, request_id, trail, refusal)

    async def _settle(
        self,
        log: str,
        expect_head: int,
        token: int,
        request_id: str,
        trail: _Trail,
        refusal: NumbersError | None,
    ) -> Committed:
        """After an unknown answer, read entry ``expect_head + 1`` back and say whether this append is committed.

        :param log: the log
        :ptype log: str
        :param expect_head: the head the append expected
        :ptype expect_head: int
        :param token: the writer pass's token
        :ptype token: int
        :param request_id: the append's request id
        :ptype request_id: str
        :param trail: what the attempts met
        :ptype trail: _Trail
        :param refusal: the definite answer a repeat got, or ``None`` when no attempt got one
        :ptype refusal: NumbersError | None
        :return: the commit, when the entry holds this request
        :rtype: Committed
        :raises HeadMovedError: when entry ``expect_head + 1`` holds another request, or the head passed it with none
        :raises NotWriterError: when a repeat was told the token lost the pass and the entry is not there
        :raises AppendOutcomeUnknownError: when the read-back cannot settle it
        """
        number = expect_head + 1
        reasons = [*trail.unknown, *([str(refusal)] if refusal is not None else [])]
        try:
            page = await self.read(log, after=expect_head, limit=1)
        except NumbersError as exc:
            reasons.append(f"reading entry {number} back failed: {exc}")
            raise AppendOutcomeUnknownError(log, expect_head, request_id, tuple(reasons)) from None
        found = page.entries[0] if page.entries else None
        if found is not None and found.number == number:
            if found.request_id == request_id and found.token == token:
                logger.info(
                    "number service append confirmed by reading it back",
                    extra={"extra_data": {"log": log, "number": number, "request_id": request_id}},
                )
                return Committed(log=log, number=number, head=page.head, revision=None, read_back=True)
            raise HeadMovedError(log, expect_head, page.head)
        if page.pruned_through >= number:
            reasons.append(f"entry {number} was pruned (pruned through {page.pruned_through})")
            raise AppendOutcomeUnknownError(log, expect_head, request_id, tuple(reasons))
        # No entry at the number. Settled only when the log can never take this append: its head has passed the number
        # (heads never go back), or a repeat was refused for a reason that never clears (a token that lost the pass
        # never holds it again; a moved head never comes back). An earlier attempt still in flight cannot land then.
        if isinstance(refusal, (HeadMovedError, NotWriterError)):
            raise refusal
        if page.head > expect_head:
            raise HeadMovedError(log, expect_head, page.head)
        reasons.append(f"entry {number} is not there yet and the head is {page.head}, so an attempt may still land")
        raise AppendOutcomeUnknownError(log, expect_head, request_id, tuple(reasons))

    async def _exchange(
        self,
        call: str,
        path: str,
        body: Mapping[str, Any],
        trail: _Trail,
        *,
        repeat_unknown: bool = True,
        extra_seconds: float = 0.0,
    ) -> Answer:
        """Send one call, moving through the copies, until a copy gives a definite answer or the attempts run out.

        :param call: the call's name, for errors and logs
        :ptype call: str
        :param path: its path
        :ptype path: str
        :param body: the request, the same at every attempt
        :ptype body: Mapping[str, Any]
        :param trail: where each failed attempt is noted
        :ptype trail: _Trail
        :param repeat_unknown: whether an attempt with an unknown outcome may be repeated
        :ptype repeat_unknown: bool
        :param extra_seconds: how long the service is asked to hold the call open
        :ptype extra_seconds: float
        :return: the definite answer (any status but a 5xx)
        :rtype: Answer
        :raises _Unsent: when the last attempt reached no copy
        :raises _Unknown: when the last attempt's outcome is unknown
        """

        async def attempt() -> Answer:
            endpoint = self._endpoints[self._next]
            try:
                answer = await self._http.post(
                    endpoint, path, body, token=resolve_caller_token(self._token_ref), extra_seconds=extra_seconds
                )
            except NotSentError as exc:
                trail.unsent.append(f"{endpoint}: {exc}")
                self._move_on()
                raise _Unsent from None
            except NoAnswerError as exc:
                trail.unknown.append(f"{endpoint}: {exc}")
                self._move_on()
                raise _Unknown from None
            if answer.status == 503 and answer.result == "not_ready":
                trail.unsent.append(f"{endpoint}: not ready: {answer.error}")
                trail.not_ready += 1
                self._move_on()
                raise _Unsent
            if answer.status >= 500:
                trail.unknown.append(f"{endpoint}: HTTP {answer.status} {answer.result or 'no result'}: {answer.error}")
                self._move_on()
                raise _Unknown
            return answer

        def retry_on(exc: Exception) -> bool:
            return isinstance(exc, _Unsent) or (repeat_unknown and isinstance(exc, _Unknown))

        def on_retry(exc: Exception, attempt_number: int, pause: float) -> None:
            why = (trail.unsent if isinstance(exc, _Unsent) else trail.unknown)[-1]
            logger.warning(
                "number service call attempt failed; trying the next copy",
                extra={"extra_data": {"call": call, "attempt": attempt_number, "pause_seconds": pause, "why": why}},
            )

        return await retry_bounded(
            attempt,
            retry_on=retry_on,
            first_delay=self._first_pause,
            max_delay=self._max_pause,
            max_attempts=self._attempts,
            on_retry=on_retry,
        )

    def _move_on(self) -> None:
        """Start the next attempt at the next copy."""
        self._next = (self._next + 1) % len(self._endpoints)

    def _no_answer(self, call: str, log: str, trail: _Trail) -> NumbersError:
        """The error for a pass call that ended with no definite answer.

        :param call: the call
        :ptype call: str
        :param log: the log
        :ptype log: str
        :param trail: what the attempts met
        :ptype trail: _Trail
        :return: :class:`OutcomeUnknownError` when any attempt may have reached a copy, else the error for a call no
            copy took
        :rtype: NumbersError
        """
        if trail.unknown:
            return OutcomeUnknownError(call, log, tuple([*trail.unknown, *trail.unsent]))
        return self._unavailable(call, trail)

    def _unavailable(self, call: str, trail: _Trail) -> NumbersUnavailableError:
        """The error for a call no copy took.

        :param call: the call
        :ptype call: str
        :param trail: what the attempts met
        :ptype trail: _Trail
        :return: :class:`NotReadyError` when every attempt was answered ``not_ready``, else
            :class:`NumbersUnavailableError`
        :rtype: NumbersUnavailableError
        """
        reasons = tuple([*trail.unsent, *trail.unknown])
        if trail.not_ready == len(reasons):
            return NotReadyError(call, reasons)
        return NumbersUnavailableError(call, reasons)

    def _refusal(self, call: str, answer: Answer) -> NumbersError:
        """The error for a definite answer that is not the call's success.

        :param call: the call
        :ptype call: str
        :param answer: the answer
        :ptype answer: Answer
        :return: the error
        :rtype: NumbersError
        """
        if answer.status == 400:
            return BadRequestError(call, answer.error)
        if answer.status == 401:
            return UnauthorizedError(call, self._endpoints[self._next], self._token_ref)
        if answer.status == 413:
            return EntryTooLargeError(
                _stored_size(answer.error), MAX_ENTRY_BYTES, answer.error or "the service said so"
            )
        return UnexpectedAnswerError(call, answer.status, answer.result or answer.error or "no result")

    def _append_refusal(self, log: str, expect_head: int, answer: Answer) -> NumbersError:
        """The error for a definite answer to an append that is not ``committed``.

        :param log: the log
        :ptype log: str
        :param expect_head: the head the append expected
        :ptype expect_head: int
        :param answer: the answer
        :ptype answer: Answer
        :return: the error
        :rtype: NumbersError
        """
        if answer.status == 409:
            head = _int_field("append", answer, "head")
            if answer.result == "head_moved":
                return HeadMovedError(log, expect_head, head)
            if answer.result == "not_writer":
                return NotWriterError(log, head)
            if answer.result == "floor_not_set":
                return FloorNotSetError(log, head)
        return self._refusal("append", answer)


def _int_field(call: str, answer: Answer, name: str, default: int | None = None) -> int:
    """A whole-number field of an answer.

    :param call: the call, for the error
    :ptype call: str
    :param answer: the answer
    :ptype answer: Answer
    :param name: the field
    :ptype name: str
    :param default: the value when the field is absent (the service leaves out a zero ``pruned_through``); ``None``
        when it must be there
    :ptype default: int | None
    :return: the value
    :rtype: int
    :raises UnexpectedAnswerError: when it is missing or not a whole number
    """
    value = answer.body.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise UnexpectedAnswerError(call, answer.status, f"{name} is missing or not a whole number")
    return value


def _stored_size(text: str) -> int | None:
    """The stored size the service names in a ``too_large`` answer (``entry is N bytes; ...``).

    :param text: the service's error text
    :ptype text: str
    :return: the size, or ``None`` when the text names none
    :rtype: int | None
    """
    found = re.match(r"entry is (\d+) bytes", text)
    return int(found.group(1)) if found else None


def _entry(item: object) -> Entry:
    """One entry of a read's answer.

    :param item: the entry as the service sent it
    :ptype item: object
    :return: the entry
    :rtype: Entry
    :raises UnexpectedAnswerError: when it is not an entry
    """
    try:
        if not isinstance(item, dict):
            raise TypeError("not an object")
        ranges = item.get("ranges") or []
        return Entry(
            number=_whole(item["number"]),
            log=str(item["log"]),
            tables=tuple(str(table) for table in item["tables"]),
            file=str(item["file"]),
            sha256=str(item["sha256"]),
            ranges=tuple(KeyRange(table=str(r["table"]), first=str(r["first"]), last=str(r["last"])) for r in ranges),
            token=_whole(item["token"]),
            request_id=str(item["request_id"]),
            time=datetime.fromisoformat(str(item["time"])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise UnexpectedAnswerError("read", 200, f"an entry is not as the service writes one ({exc})") from None


def _whole(value: object) -> int:
    """A JSON whole number.

    :param value: the value
    :ptype value: object
    :return: it, as an int
    :rtype: int
    :raises TypeError: when it is not one
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{value!r} is not a whole number")
    return value
