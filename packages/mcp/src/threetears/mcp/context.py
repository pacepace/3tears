"""the per-call context a tool handler can ask for: progress, a client log channel, cancellation.

a handler is called with its validated arguments as keywords. one that also wants to talk to the
client while it runs declares a parameter annotated :class:`CallContext`; :class:`~threetears.mcp.
server.McpServer` finds it by signature when the :class:`~threetears.mcp.tool.McpTool` is built and
passes the call's context in it. a handler without one is called exactly as before::

    async def build(*, target: str, ctx: CallContext) -> str:
        await ctx.report_progress(1, 3, "cloning")
        await ctx.log("info", {"phase": "clone", "target": target})
        ...

it also says who is calling: the :class:`~threetears.mcp.auth.Identity` the server resolved for the call, and,
over Streamable HTTP, the headers of the HTTP request that carried it::

    async def whoami(*, ctx: CallContext) -> str:
        return str(ctx.identity.principal_id) if ctx.identity is not None else "nobody"

the context carries no MCP SDK type, so a handler reaches progress, logging and cancellation
without importing the SDK. what it sends rides the call's own response stream, so it reaches the
client before the result; a Streamable-HTTP transport answering in plain JSON
(``json_response=True``, the default of :class:`~threetears.mcp.http_server.McpHttpTransport`,
``McpServer.build_http_app`` and ``McpServer.serve_http``) has no stream to carry it, so a server
that sends progress or log entries builds its transport with ``json_response=False``.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from threetears.mcp.auth import Identity

__all__ = [
    "CallContext",
    "CallObserver",
    "CallRecord",
    "LogLevel",
]

LogLevel = Literal["debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"]
"""the severity of a message to the client, the protocol's (RFC 5424) scale, least severe first."""

_ProgressSender = Callable[[float, float | None, str | None], Awaitable[None]]
"""sends one progress update for the call: ``(progress, total, message)``."""

_LogSender = Callable[[LogLevel, Any, str | None], Awaitable[None]]
"""sends one log message to the client: ``(level, data, logger)``."""

_ALL_LEVELS: frozenset[LogLevel] = frozenset(
    ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")
)


@dataclass(frozen=True, slots=True)
class CallRecord:
    """one ``tools/call`` as it ended, for a server's call observer: one per call, whatever answered it.

    :ivar tool_name: the tool the call named; None when the request named none (the SDK refused it as malformed)
    :ivar identity: the caller, as the server resolved it; None when it could not be resolved
    :ivar code: the error code the call's result carries under ``_meta`` (``UNKNOWN_TOOL``, ``INVALID_ARGUMENTS``,
        ``PERMISSION_DENIED``, a code the tool or the authorizer named, ...); ``MALFORMED_REQUEST`` for a request the
        SDK refused before the server saw it; None when the call succeeded, or was cancelled before it had an answer
    :ivar duration: seconds from the request reaching the server to its answer (or its cancellation)
    :ivar cancelled: whether the call was cancelled: by the client, by its session closing, or by its connection
        dropping (which still answers ``HANDLER_ERROR``)
    :ivar error: the exception the server answered for, when one was raised on the call's way: the handler's, the
        tool provider's, the authorizer's, ``prepare_arguments``', or the SDK's refusal of a malformed request; None
        otherwise
    """

    tool_name: str | None
    identity: Identity | None
    code: str | None
    duration: float
    cancelled: bool = False
    error: BaseException | None = None

    @property
    def succeeded(self) -> bool:
        """whether the call answered a result that is not an error.

        :return: ``True`` for a success
        :rtype: bool
        """
        return self.code is None and not self.cancelled


CallObserver = Callable[[CallRecord], None]
"""told of every ``tools/call`` as it ends (:class:`CallRecord`), for a host's call log.

called on the serving loop as the call's answer goes out, so it is quick and does not block: a host that writes the
record somewhere slow queues it. one that raises is logged and counted, and the call's answer is unchanged.
"""


class CallContext:
    """one tool call as its handler sees it: who to report progress to, a log channel, a cancel signal.

    :class:`~threetears.mcp.server.McpServer` builds one per call. a test of a handler builds one
    itself, with senders that record what they are given.

    :param tool_name: the tool being called
    :ptype tool_name: str
    :param request_id: the protocol request id of the call, when it has one
    :ptype request_id: str | int | None
    :param progress_token: the token the client sent to ask for progress; ``None`` when it did not
        ask, and :meth:`report_progress` then sends nothing
    :ptype progress_token: str | int | None
    :param progress_sender: sends one progress update; ``None`` sends nothing
    :ptype progress_sender: Callable[[float, float | None, str | None], Awaitable[None]] | None
    :param log_sender: sends one log message to the client; ``None`` sends nothing
    :ptype log_sender: Callable[[LogLevel, Any, str | None], Awaitable[None]] | None
    :param cancelled: set when the call is cancelled; the server that builds the context sets it.
        a fresh, unset event when not given
    :ptype cancelled: asyncio.Event | None
    :param log_levels: the levels the client takes for this call; :meth:`log` sends nothing at any other. every
        level when not given and there is a log sender, none when there is not
    :ptype log_levels: frozenset[LogLevel] | None
    :param identity: the caller, as the server resolved it for the call (and authorized it); None when not given
    :ptype identity: Identity | None
    :param headers: the headers of the HTTP request that carried the call, read-only, names lower case (looked up in
        any case); None when not given, and on a transport without HTTP requests (stdio)
    :ptype headers: Mapping[str, str] | None
    """

    def __init__(
        self,
        *,
        tool_name: str,
        request_id: str | int | None = None,
        progress_token: str | int | None = None,
        progress_sender: _ProgressSender | None = None,
        log_sender: _LogSender | None = None,
        cancelled: asyncio.Event | None = None,
        log_levels: frozenset[LogLevel] | None = None,
        identity: Identity | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """capture the call's identifiers and the channels back to the client.

        :param tool_name: the tool being called
        :ptype tool_name: str
        :param request_id: the call's protocol request id
        :ptype request_id: str | int | None
        :param progress_token: the client's progress token
        :ptype progress_token: str | int | None
        :param progress_sender: sends one progress update
        :ptype progress_sender: Callable[[float, float | None, str | None], Awaitable[None]] | None
        :param log_sender: sends one log message
        :ptype log_sender: Callable[[LogLevel, Any, str | None], Awaitable[None]] | None
        :param cancelled: the call's cancellation event
        :ptype cancelled: asyncio.Event | None
        :param log_levels: the levels the client takes for this call
        :ptype log_levels: frozenset[LogLevel] | None
        :param identity: the caller
        :ptype identity: Identity | None
        :param headers: the HTTP request's headers
        :ptype headers: Mapping[str, str] | None
        :return: nothing
        :rtype: None
        """
        self._identity = identity
        self._headers = headers
        self._tool_name = tool_name
        self._request_id = request_id
        self._progress_token = progress_token
        self._progress_sender = progress_sender
        self._log_sender = log_sender
        self._cancelled = cancelled if cancelled is not None else asyncio.Event()
        self._last_progress: float | None = None
        if log_sender is None:
            self._log_levels: frozenset[LogLevel] = frozenset()
        else:
            self._log_levels = log_levels if log_levels is not None else _ALL_LEVELS

    @property
    def tool_name(self) -> str:
        """the tool being called.

        :return: the tool's name
        :rtype: str
        """
        return self._tool_name

    @property
    def request_id(self) -> str | int | None:
        """the call's protocol request id, when it has one.

        :return: the request id
        :rtype: str | int | None
        """
        return self._request_id

    @property
    def identity(self) -> Identity | None:
        """the caller, as the server resolved it for this call; None when the context was built without one.

        the server resolves the caller before it authorizes the call, so in a handler it is always set: the identity
        the authorizer allowed, ``host`` and all.

        :return: the caller
        :rtype: Identity | None
        """
        return self._identity

    @property
    def headers(self) -> Mapping[str, str] | None:
        """the headers of the HTTP request that carried this call, read-only; None over stdio.

        names are lower case and looked up in any case (``ctx.headers.get("X-Request-Id")``). in a stateful session
        they are the call's own request's, not the session's first. ``Authorization`` is among them as sent.

        :return: the headers
        :rtype: Mapping[str, str] | None
        """
        return self._headers

    @property
    def progress_token(self) -> str | int | None:
        """the token the client sent to ask for progress, or ``None`` when it did not ask.

        :return: the progress token
        :rtype: str | int | None
        """
        return self._progress_token

    @property
    def log_levels(self) -> frozenset[LogLevel]:
        """the levels of log entry the client takes for this call; empty when it takes none.

        a host that forwards the call elsewhere (over the mesh) asks for entries at these levels only.

        :return: the levels
        :rtype: frozenset[LogLevel]
        """
        return self._log_levels

    @property
    def cancelled(self) -> bool:
        """whether the call has been cancelled.

        the handler itself learns of a cancellation as the cancellation exception at its next
        ``await``; this is for work the call started outside its own task (a worker thread, a task
        in a longer-lived group) to see it.

        :return: ``True`` once the call is cancelled
        :rtype: bool
        """
        return self._cancelled.is_set()

    async def wait_cancelled(self) -> None:
        """wait until the call is cancelled.

        it returns only on cancellation: a call that ends normally never sets the signal, so a waiter
        started outside the handler's task is stopped by whoever started it once the call returns.

        :return: nothing, once the call is cancelled
        :rtype: None
        """
        await self._cancelled.wait()

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        """send ``notifications/progress`` for this call, when the client asked for progress.

        sends nothing when the client sent no progress token: progress is an answer to the client's
        request for it, not a broadcast.

        :param progress: how far the call has got; must be finite and greater than the last value
            reported for this call (the protocol's rule, so the client can order updates)
        :ptype progress: float
        :param total: the value ``progress`` reaches when the call is done, when it is known
        :ptype total: float | None
        :param message: a human-readable description of the step
        :ptype message: str | None
        :return: nothing
        :rtype: None
        :raises ValueError: ``progress`` or ``total`` is not finite, or ``progress`` does not
            exceed the last value reported for this call
        """
        if not math.isfinite(progress) or (total is not None and not math.isfinite(total)):
            raise ValueError(f"progress and total must be finite numbers; got progress={progress}, total={total}")
        if self._last_progress is not None and progress <= self._last_progress:
            raise ValueError(
                f"progress must increase with each report: {progress} follows {self._last_progress} "
                f"for tool {self._tool_name!r}",
            )
        self._last_progress = progress
        if self._progress_token is None or self._progress_sender is None:
            return
        await self._progress_sender(progress, total, message)

    async def log(self, level: LogLevel, data: Any, *, logger: str | None = None) -> None:
        """send a ``notifications/message`` log entry to the client, on this call's stream.

        a client on protocol 2026-07-28 or later receives it only when its request opted in at
        ``level`` or below (the ``io.modelcontextprotocol/logLevel`` key of the request's
        ``_meta``); otherwise it is not sent, as the protocol requires.

        :param level: the entry's severity
        :ptype level: LogLevel
        :param data: the entry, any JSON-serializable value
        :ptype data: Any
        :param logger: the name of the logger the entry comes from, when one is useful to the client
        :ptype logger: str | None
        :return: nothing
        :rtype: None
        """
        if self._log_sender is None or level not in self._log_levels:
            return
        await self._log_sender(level, data, logger)
