"""
a Claude Code channel over stdio, fed by an app's request stream.

Claude Code starts a channel as an MCP server over stdio and wakes the session for every
``notifications/claude/channel`` it sends. This bridge is that server for an app built on 3tears'
conversation requests: it follows the app's request stream (``threetears.conversations.requests.stream``:
server-sent events, authenticated with the app's own key) and turns each delivery and notice into one
channel notification, the request's id, kind and sender as tag attributes::

    threetears-mcp channel --url https://app.example/api/v1/requests/stream --key-file ~/.app.key --name app-requests

and, in the project's ``.mcp.json``::

    {"mcpServers": {"app-requests": {"command": "threetears-mcp",
                                     "args": ["channel", "--url", "...", "--key-file", "...", "--name", "app-requests"]}}}

started with ``claude --dangerously-load-development-channels server:app-requests``.

It speaks only what a channel needs, by hand rather than through the MCP SDK: ``initialize`` (answering a
handshake revision, never 2026-07-28, which Claude Code's MCP client runtime does not register as a channel;
a request in the 2026-07-28 envelope is refused with the revisions it may use instead), ``ping``, an empty
``tools/list``, and the channel notification. It reconnects when the stream drops, backing off, and never
logs the key. It tells the app when it has written each delivery to its client, and drops one it wrote already: the
app sends again what it was not told arrived. Answering is the app's own MCP tools (the instructions say so); the bridge only carries words in.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx

from threetears.observe import cancel_and_wait, contain, get_logger

__all__ = [
    "DEFAULT_INSTRUCTIONS",
    "ChannelBridge",
    "negotiate",
    "read_key",
    "run_stdio",
]

log = get_logger(__name__)

#: the experimental capability that makes an MCP server a Claude Code channel
_CHANNEL_CAPABILITY: Final = "claude/channel"
#: the notification Claude Code turns into a <channel> tag
_NOTIFICATION: Final = "notifications/claude/channel"
#: the protocol revisions the initialize handshake reaches, newest first (2026-07-28 is not one of them)
_HANDSHAKE_REVISIONS: Final[tuple[str, ...]] = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
#: the key a 2026-07-28 request envelope carries in its ``_meta``
_MODERN_META_KEY: Final = "io.modelcontextprotocol/protocolVersion"
#: JSON-RPC error codes
_METHOD_NOT_FOUND: Final = -32601
_UNSUPPORTED_PROTOCOL_VERSION: Final = -32022
#: the deliveries a bridge remembers writing, to drop one the app sends again
_REMEMBERED: Final = 1000
#: seconds a confirmation may take; one that fails is made when the app sends the delivery again
_CONFIRM_TIMEOUT: Final = 10.0
#: a tag attribute name Claude Code keeps: letters, digits and underscores
_IDENTIFIER = re.compile(r"[^A-Za-z0-9_]")

DEFAULT_INSTRUCTIONS: Final = (
    'Requests addressed to you arrive as <channel source="{name}" request_id="..." kind="..." from="...">, '
    "with the request's words as the body. kind is question, approval or message; a message takes no answer. "
    "Answer a question or an approval with the app's own MCP tools (its request tools, passing the request_id), "
    "never by replying here: this channel only carries words in. Notices about requests you asked arrive with "
    'event="answered" or "settled" and the answer as the body.'
)


def negotiate(requested: str | None) -> str:
    """
    the revision to answer an initialize with: the client's, when the handshake reaches it, else the newest that does.

    :param requested: the client's ``protocolVersion``
    :ptype requested: str | None
    :return: the revision
    :rtype: str
    """
    return requested if requested in _HANDSHAKE_REVISIONS else _HANDSHAKE_REVISIONS[0]


def read_key(path: str | Path) -> str:
    """
    the app key in a file (its first line, trimmed).

    :param path: the file
    :ptype path: str | Path
    :return: the key
    :rtype: str
    :raises ValueError: when the file has no key
    """
    text = Path(path).expanduser().read_bytes().decode("utf-8").strip()
    key = text.splitlines()[0].strip() if text else ""
    if not key:
        raise ValueError(f"{path}: no key in it")
    return key


def _channel_params(body: Mapping[str, Any]) -> dict[str, Any]:
    """
    one stream event (a delivery or a notice) as a channel notification's params: the words as ``content``,
    the identifying fields as ``meta`` (tag attributes: identifier keys, string values).

    :param body: the event's JSON
    :ptype body: Mapping[str, Any]
    :return: ``{"content": ..., "meta": {...}}``
    :rtype: dict[str, Any]
    """
    kind = str(body.get("type") or "delivery")
    if kind == "notice":
        answer = body.get("answer")
        content = (
            f"Your {body.get('kind', 'request')} was {body.get('event', 'settled')}"
            + (f" by {body['by']}" if body.get("by") else "")
            + (f": {answer}" if answer else ".")
        )
        if body.get("text"):
            content += f"\n(You asked: {body['text']})"
        meta = {"event": body.get("event"), "status": body.get("status")}
    else:
        content = str(body.get("text") or "")
        meta = {
            "expects_answer": "yes" if body.get("expects_answer", True) else "no",
            "expires_at": body.get("expires_at"),
        }
    meta |= {
        "request_id": body.get("request_id"),
        "kind": body.get("kind"),
        "from": body.get("from"),
        "conversation_id": body.get("conversation_id"),
        "type": kind,
        "from_inbox": body.get("from_inbox"),
    }
    if body.get("inbox"):  # what reading or answering it has to name
        meta |= {"inbox": body["inbox"], "to": body.get("to"), "handover": body.get("handover")}
    clean = {_IDENTIFIER.sub("_", str(k)): str(v) for k, v in meta.items() if v not in (None, "")}
    return {"content": content, "meta": clean}


async def _sse_events(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str, str]]:
    """
    server-sent events from a stream's lines: ``(event, data)`` per event, keep-alive comments skipped.

    :param lines: the response's lines
    :ptype lines: AsyncIterator[str]
    :return: the events
    :rtype: AsyncIterator[tuple[str, str]]
    """
    event, data = "message", list[str]()
    async for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


Write = Callable[[dict[str, Any]], Awaitable[None]]


def stream_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The HTTP client the bridge follows the stream with: no read timeout (a quiet stream is fine), and redirects
    followed, since a mounted stream answers its bare path with a redirect to the slashed one (same origin, so the
    key goes along).

    :param transport: a transport to use instead of the network (tests)
    :ptype transport: httpx.AsyncBaseTransport | None
    :return: the client
    :rtype: httpx.AsyncClient
    """
    return httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=None), follow_redirects=True, transport=transport)


@dataclass
class ChannelBridge:
    """the stdio channel server: answers the MCP handshake and pushes one notification per stream event.

    :ivar url: the app's request stream
    :ivar key: the app key the stream takes (sent as a bearer token; never logged)
    :ivar name: the server's name, as its ``.mcp.json`` entry calls it
    :ivar instructions: what Claude reads when the channel connects (``{name}`` is filled in)
    :ivar version: the server version it reports
    :ivar max_backoff: the longest wait between reconnects, in seconds
    """

    url: str
    key: str
    name: str
    instructions: str = DEFAULT_INSTRUCTIONS
    version: str = "1"
    max_backoff: float = 30.0
    _written: tuple[str, ...] = field(default=(), init=False, repr=False)

    def __repr__(self) -> str:
        """the bridge, without its key."""
        return f"ChannelBridge(url={self.url!r}, name={self.name!r})"

    async def handle(self, message: Mapping[str, Any], write: Write) -> None:
        """
        answer one JSON-RPC message from the client.

        :param message: the message
        :ptype message: Mapping[str, Any]
        :param write: how a reply is sent
        :ptype write: Write
        :return: nothing
        :rtype: None
        """
        method, ident = message.get("method"), message.get("id")
        if ident is None:  # a notification (initialized, cancelled): nothing to answer
            return
        params = message.get("params") or {}
        meta = params.get("_meta") if isinstance(params, Mapping) else None
        if isinstance(meta, Mapping) and _MODERN_META_KEY in meta:
            await write(
                {
                    "jsonrpc": "2.0",
                    "id": ident,
                    "error": {
                        "code": _UNSUPPORTED_PROTOCOL_VERSION,
                        "message": "this channel speaks the initialize handshake",
                        "data": {"supported": list(_HANDSHAKE_REVISIONS), "requested": meta.get(_MODERN_META_KEY)},
                    },
                }
            )
            return
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, Mapping) else None
            result: dict[str, Any] = {
                "protocolVersion": negotiate(requested),
                "capabilities": {"experimental": {_CHANNEL_CAPABILITY: {}}},
                "serverInfo": {"name": self.name, "version": self.version},
                "instructions": self.instructions.replace("{name}", self.name),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": []}
        else:
            await write(
                {
                    "jsonrpc": "2.0",
                    "id": ident,
                    "error": {"code": _METHOD_NOT_FOUND, "message": f"no method {method!r} on a channel"},
                }
            )
            return
        await write({"jsonrpc": "2.0", "id": ident, "result": result})

    async def follow(self, write: Write, *, client: httpx.AsyncClient | None = None) -> None:
        """
        follow the stream for good: one channel notification per event, reconnecting with a backoff.

        :param write: how a notification is sent
        :ptype write: Write
        :param client: the HTTP client (a test's), or ``None`` for a new one
        :ptype client: httpx.AsyncClient | None
        :return: never, until cancelled
        :rtype: None
        """
        own = client is None
        http = client or stream_client()
        wait = 1.0
        try:
            while True:
                try:
                    async with http.stream(
                        "GET",
                        self.url,
                        headers={
                            "Authorization": f"Bearer {self.key}",
                            "Accept": "text/event-stream",
                            "X-Confirm-Receipt": "yes",
                        },
                    ) as response:
                        if response.status_code in (401, 403):
                            log.warning("the request stream refused the key", extra={"status": response.status_code})
                        elif not response.is_success:
                            log.warning(
                                "the request stream answered with an error", extra={"status": response.status_code}
                            )
                        response.raise_for_status()
                        log.info("following the request stream", extra={"url": self.url})
                        wait = 1.0
                        async for event, data in _sse_events(response.aiter_lines()):
                            if event not in ("delivery", "notice"):
                                continue
                            try:
                                body = json.loads(data)
                            except ValueError:
                                log.warning("a stream event was not JSON", extra={"event": event})
                                continue
                            await self._pass_on(body, write, http)
                except (httpx.HTTPError, OSError) as exc:
                    log.info(
                        "the request stream dropped; reconnecting", extra={"error": type(exc).__name__, "wait_s": wait}
                    )
                await asyncio.sleep(wait)
                wait = min(wait * 2, self.max_backoff)
        finally:
            if own:
                await http.aclose()

    async def _pass_on(self, body: Mapping[str, Any], write: Write, http: httpx.AsyncClient) -> None:
        """
        write one event to the client and, when the app waits to hear of it, say it arrived.

        :param body: the event
        :ptype body: Mapping[str, Any]
        :param write: how a notification is sent
        :ptype write: Write
        :param http: the client the stream is followed with
        :ptype http: httpx.AsyncClient
        :return: nothing
        :rtype: None
        """
        handover, delivery_id = body.get("handover"), str(body.get("delivery_id"))
        # what came through an inbox is named by whose copy it is too: one request may have come to two of them. and it
        # is read and answered by its number, so one handed over again under a new number is told again with it
        whose = {"to": str(body.get("to"))} if body.get("inbox") else {}
        written = delivery_id + "".join(f" {to} {handover}" for to in whose.values())
        if handover is None:  # a live notice, or an app that does not wait to hear
            await write({"jsonrpc": "2.0", "method": _NOTIFICATION, "params": _channel_params(body)})
            return
        if written not in self._written:
            await write({"jsonrpc": "2.0", "method": _NOTIFICATION, "params": _channel_params(body)})
            self._written = (*self._written, written)[-_REMEMBERED:]
        url = httpx.URL(self.url)
        try:
            response = await http.post(
                url.copy_with(path=f"{url.path.rstrip('/')}/received"),
                json={"delivery_id": delivery_id, "handover": handover, **whose},
                headers={"Authorization": f"Bearer {self.key}"},
                timeout=_CONFIRM_TIMEOUT,
            )
            if not response.is_success:
                log.info("the app did not take a confirmation", extra={"status": response.status_code})
        except httpx.HTTPError as exc:
            log.info(
                "a confirmation did not get through; the app sends the delivery again",
                extra={"error": type(exc).__name__},
            )

    async def serve(self, reader: asyncio.StreamReader, write: Write) -> None:
        """
        serve one client: answer its messages and follow the stream until its input closes.

        :param reader: the client's messages, one JSON object per line
        :ptype reader: asyncio.StreamReader
        :param write: how messages go back
        :ptype write: Write
        :return: when the client closes its end
        :rtype: None
        """
        follower: asyncio.Task[None] | None = None
        try:
            while line := await reader.readline():
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    log.warning("a client message was not JSON")
                    continue
                if not isinstance(message, Mapping):
                    continue
                await self.handle(message, write)
                # the stream is followed once the client says it is ready: a notification before that is lost
                if message.get("method") == "notifications/initialized" and follower is None:
                    follower = asyncio.create_task(self.follow(write))
        finally:
            if follower is not None:
                await cancel_and_wait(follower)


async def run_stdio(bridge: ChannelBridge) -> None:
    """
    serve the bridge on this process's stdin and stdout (newline-delimited JSON-RPC, as MCP's stdio transport).

    :param bridge: the bridge
    :ptype bridge: ChannelBridge
    :return: when stdin closes
    :rtype: None
    """
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout)
    writer = asyncio.StreamWriter(transport, protocol, None, loop)
    lock = asyncio.Lock()

    async def write(message: dict[str, Any]) -> None:
        async with lock:  # one whole line at a time: replies and notifications never interleave
            writer.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
            await writer.drain()

    try:
        await bridge.serve(reader, write)
    except Exception as exc:  # noqa: BLE001 -- recorded; the client sees the server end
        contain(exc, log=log, what="the channel bridge stopped")
        raise
