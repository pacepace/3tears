"""a small MCP server over standard input and output: a handful of tools, and no notification but that a call was cancelled.

Grown out of the channel bridge in ``threetears.mcp.channel``, and written by hand for the same reason: the MCP SDK and the web
server it brings would be started beside every session.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final

from threetears.interfaces.mcp_handshake import HANDSHAKE_REVISIONS, MODERN_META_KEY, negotiate
from threetears.observe import cancel_and_wait, contain, get_logger

__all__ = ["McpStdio"]

log = get_logger(__name__)

_NO_METHOD: Final = -32601
_BAD_VERSION: Final = -32022

#: the longest line a client may send
_LINE: Final[int] = 16 * 1024 * 1024

Write = Callable[[dict[str, Any]], Awaitable[None]]


class McpStdio:
    """the server."""

    def __init__(
        self,
        name: str,
        instructions: str,
        tools: Sequence[Mapping[str, Any]],
        call: Callable[[str, Mapping[str, Any]], Awaitable[tuple[str, bool]]],
        *,
        met: Callable[[Mapping[str, Any]], None] = lambda _client: None,
    ) -> None:
        """serve some tools.

        :param name: the server's name
        :ptype name: str
        :param instructions: what the model is told of them
        :ptype instructions: str
        :param tools: each as MCP lists it
        :ptype tools: Sequence[Mapping[str, Any]]
        :param call: runs one, by its name and arguments: the text, and whether it is a failure
        :ptype call: Callable[[str, Mapping[str, Any]], Awaitable[tuple[str, bool]]]
        :param met: told who the client is
        :ptype met: Callable[[Mapping[str, Any]], None]
        """
        self._name = name
        self._instructions = instructions
        self._tools = list(tools)
        self._call = call
        self._met = met
        self._client: Mapping[str, Any] | None = None
        self._write: Write | None = None
        self._running: Mapping[Any, asyncio.Task[None]] = MappingProxyType({})

    async def offer(
        self,
        instructions: str,
        tools: Sequence[Mapping[str, Any]],
        call: Callable[[str, Mapping[str, Any]], Awaitable[tuple[str, bool]]],
        *,
        met: Callable[[Mapping[str, Any]], None] = lambda _client: None,
    ) -> None:
        """serve other tools from now on. A client that is there already is told, and asks for them.

        :param instructions: what the model is told of them; a client that is there already does not ask again
        :ptype instructions: str
        :param tools: each as MCP lists it
        :ptype tools: Sequence[Mapping[str, Any]]
        :param call: runs one
        :ptype call: Callable[[str, Mapping[str, Any]], Awaitable[tuple[str, bool]]]
        :param met: told who the client is, at once when it said so already
        :ptype met: Callable[[Mapping[str, Any]], None]
        :return: nothing
        :rtype: None
        """
        self._instructions, self._tools, self._call, self._met = instructions, list(tools), call, met
        if self._client is not None:
            met(self._client)
            if self._write is not None:
                await self._write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    async def handle(self, message: Mapping[str, Any], write: Write) -> None:
        """answer one message of the client.

        :param message: the message
        :ptype message: Mapping[str, Any]
        :param write: how a reply is sent
        :ptype write: Write
        :return: nothing. A tool's answer follows when it is there
        :rtype: None
        """
        method, ident = message.get("method"), message.get("id")
        params = message.get("params")
        params = params if isinstance(params, Mapping) else {}
        if ident is None:
            if method == "notifications/cancelled" and (task := self._running.get(params.get("requestId"))) is not None:
                task.cancel()
            return
        meta = params.get("_meta")
        if isinstance(meta, Mapping) and MODERN_META_KEY in meta:
            data = {"supported": list(HANDSHAKE_REVISIONS), "requested": meta.get(MODERN_META_KEY)}
            await write(_error(ident, _BAD_VERSION, "this server speaks the initialize handshake", data))
            return
        if method == "tools/call":
            task = asyncio.create_task(self._run(ident, params, write))
            self._running = MappingProxyType({**self._running, ident: task})
            return
        if method == "initialize":
            self._client = params.get("clientInfo") or {}
            self._met(self._client)
            result: dict[str, Any] = {
                "protocolVersion": negotiate(params.get("protocolVersion")),
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": self._name, "version": "1"},
                "instructions": self._instructions,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self._tools}
        else:
            await write(_error(ident, _NO_METHOD, f"no method {method!r} here"))
            return
        await write({"jsonrpc": "2.0", "id": ident, "result": result})

    async def _run(self, ident: Any, params: Mapping[str, Any], write: Write) -> None:
        """run a tool and answer.

        :param ident: the call's id
        :ptype ident: Any
        :param params: its name and arguments
        :ptype params: Mapping[str, Any]
        :param write: how the answer is sent
        :ptype write: Write
        :return: nothing
        :rtype: None
        """
        try:
            arguments = params.get("arguments")
            text, failed = await self._call(
                str(params.get("name")), arguments if isinstance(arguments, Mapping) else {}
            )
        except Exception as exc:  # noqa: BLE001 -- recorded, and the model is told
            contain(exc, log=log, what="a tool failed")
            text, failed = (
                "This did not work, and it is the connector's fault. What was asked may not have been done.",
                True,
            )
        finally:
            self._running = MappingProxyType({name: task for name, task in self._running.items() if name != ident})
        await write(
            {
                "jsonrpc": "2.0",
                "id": ident,
                "result": {"content": [{"type": "text", "text": text}], "isError": failed},
            }
        )

    async def serve(self) -> None:
        """serve this process's standard input and output until the client goes.

        :return: nothing
        :rtype: None
        """
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=_LINE)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout)
        writer = asyncio.StreamWriter(transport, protocol, None, loop)
        lock = asyncio.Lock()

        async def write(message: dict[str, Any]) -> None:
            async with lock:  # one whole line at a time
                writer.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
                await writer.drain()

        self._write = write
        try:
            while line := await reader.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    log.warning("a client's message was not JSON")
                    continue
                if isinstance(message, Mapping):
                    await self.handle(message, write)
        finally:
            self._write = None
            for task in list(self._running.values()):
                await cancel_and_wait(task)


def _error(ident: Any, code: int, words: str, data: Any = None) -> dict[str, Any]:
    """an error as JSON-RPC has it.

    :param ident: the call's id
    :ptype ident: Any
    :param code: its code
    :ptype code: int
    :param words: what is wrong
    :ptype words: str
    :param data: more of it
    :ptype data: Any
    :return: the message
    :rtype: dict[str, Any]
    """
    error = {"code": code, "message": words} | ({} if data is None else {"data": data})
    return {"jsonrpc": "2.0", "id": ident, "error": error}
