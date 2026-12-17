"""The one place the number service client opens a connection: a POST of JSON to one copy, and what came back.

It sorts each failure by whether the request can have reached the copy, which is what the repeat rules turn on:

- :class:`NotSentError`: the connection never opened (refused, no route, connect timeout, no free connection in the
  pool). Nothing reached a copy, so any call may go to the next one.
- :class:`NoAnswerError`: the request may have reached the copy and no answer came back whole (a read or write
  timeout, a dropped or broken connection, a body over the cap or not JSON on a success). What it did is unknown.

Every other outcome is an :class:`Answer`, whatever its status. The caller decides what each status means.

Paths are fixed by the client and joined to the operator-configured base URL of each copy; redirects are not
followed and proxies from the environment are not used (the copies sit next to their callers). A body is read in
pieces up to a cap, and the cap is checked against a declared ``Content-Length`` before reading. Retries and their
backoff, and the log line for each failed attempt, are the client's (``client.py``), which reaches the service only
through this module.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

import httpx

__all__ = ["Answer", "NoAnswerError", "NotSentError", "Transport"]

#: the largest answer read: a read of 1000 entries of 4 KiB each, with room for the JSON around them
_MAX_ANSWER_BYTES: Final = 8 * 1024 * 1024

#: the failures raised before a request is sent
_NOT_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class NotSentError(Exception):
    """The request never reached a copy. The message names the failure, never a header."""


class NoAnswerError(Exception):
    """The request may have reached a copy, and no whole answer came back. The message names the failure."""


@dataclass(frozen=True, slots=True)
class Answer:
    """A copy's answer.

    :ivar status: the HTTP status
    :ivar body: the JSON object it sent, or an empty one when it sent none (a proxy's error page)
    """

    status: int
    body: Mapping[str, Any]

    @property
    def result(self) -> str:
        """The service's ``result`` word (``committed``, ``head_moved``, ``not_ready``, ...), or ``""``.

        :return: the word
        :rtype: str
        """
        word = self.body.get("result")
        return word if isinstance(word, str) else ""

    @property
    def error(self) -> str:
        """The service's ``error`` text, or ``""``.

        :return: the text
        :rtype: str
        """
        text = self.body.get("error")
        return text if isinstance(text, str) else ""


class Transport:
    """One long-lived HTTP client for every copy of the service."""

    def __init__(
        self,
        *,
        timeout_seconds: float,
        max_answer_bytes: int = _MAX_ANSWER_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Open the client.

        :param timeout_seconds: how long one request may take, before any wait the call asks the service for
        :ptype timeout_seconds: float
        :param max_answer_bytes: the largest answer read
        :ptype max_answer_bytes: int
        :param transport: the HTTP transport; ``None`` is httpx's own (a test passes a fake one)
        :ptype transport: httpx.AsyncBaseTransport | None
        """
        self._timeout_seconds = timeout_seconds
        self._max_answer_bytes = max_answer_bytes
        self._client = httpx.AsyncClient(
            transport=transport, timeout=timeout_seconds, follow_redirects=False, trust_env=False
        )

    async def aclose(self) -> None:
        """Close the client and its connections."""
        await self._client.aclose()

    async def post(
        self, endpoint: str, path: str, body: Mapping[str, Any], *, token: str, extra_seconds: float = 0.0
    ) -> Answer:
        """POST ``body`` as JSON to ``endpoint + path`` with the caller token, and return the answer.

        :param endpoint: the copy's base URL (``http://host:port``)
        :ptype endpoint: str
        :param path: the call's path (``/v1/append``)
        :ptype path: str
        :param body: the request
        :ptype body: Mapping[str, Any]
        :param token: the caller token, sent as the bearer token and nowhere else
        :ptype token: str
        :param extra_seconds: how long the service is asked to hold the call open (a read's wait), added to the timeout
        :ptype extra_seconds: float
        :return: the answer
        :rtype: Answer
        :raises NotSentError: when the request never reached the copy
        :raises NoAnswerError: when it may have, and no whole answer came back
        """
        try:
            async with self._client.stream(
                "POST",
                endpoint + path,
                json=dict(body),
                headers={"Authorization": f"Bearer {token}"},
                timeout=self._timeout_seconds + extra_seconds,
            ) as response:
                raw = await self._read_capped(response)
                status = response.status_code
        except _NOT_SENT as exc:
            raise NotSentError(f"{type(exc).__name__}: {exc}") from None
        except httpx.TransportError as exc:
            raise NoAnswerError(f"{type(exc).__name__}: {exc}") from None
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            if 200 <= status < 300:
                raise NoAnswerError(f"HTTP {status} with a body that is not a JSON object")
            parsed = {}
        return Answer(status=status, body=parsed)

    async def _read_capped(self, response: httpx.Response) -> bytes:
        """The response body, refused past the cap.

        :param response: the streamed response
        :ptype response: httpx.Response
        :return: the body
        :rtype: bytes
        :raises NoAnswerError: when the body is over the cap
        """
        declared = response.headers.get("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > self._max_answer_bytes:
            raise NoAnswerError(f"an answer of {declared} bytes, over the {self._max_answer_bytes}-byte cap")
        pieces: list[bytes] = []
        size = 0
        async for piece in response.aiter_bytes():
            size += len(piece)
            if size > self._max_answer_bytes:
                raise NoAnswerError(f"an answer over the {self._max_answer_bytes}-byte cap")
            pieces.append(piece)
        return b"".join(pieces)
