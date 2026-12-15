"""an in-process NATS server speaking just enough of the client protocol for a real nats-py client.

Some behaviour lives in state only nats-py's read loop writes: the queue and pending-byte count of
a subscription that has no callback. A test that wants messages in that queue either reaches into
nats-py's private attributes to put them there, or has a server deliver them. This is the server.

It answers ``CONNECT`` and ``PING``, records every ``SUB`` and ``UNSUB`` it is sent, delivers
a ``MSG`` to a subscription on request, and drops a connection on request. It routes nothing on its own: a ``PUB`` is read and
dropped, so a test decides exactly what reaches a client and when. Opened with ``routes=True`` it routes instead, as a
server does: each ``PUB`` or ``HPUB`` goes to every subscription whose subject covers it (``*`` and ``>`` wildcards), once per
queue group, headers and reply subject kept -- enough for a real nats-py request to reach a real responder and its answer
to come back.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

__all__ = ["WireServer", "wire_server"]

_INFO = {
    "server_id": "threetears-unit-wire-server",
    "version": "2.10.0",
    "proto": 1,
    "max_payload": 1_048_576,
    "headers": True,
}


@dataclass
class WireServer:
    """one listening server; its ``url`` is what a nats-py client connects to.

    :ivar url: ``nats://`` address the server listens on
    :ivar routes: route each publish to the subscriptions that cover it, rather than drop it
    :ivar subscribed: every ``SUB`` received, as ``(subject, sid)``, in arrival order
    :ivar unsubscribed: the sid of every ``UNSUB`` received, in arrival order
    :ivar connections: every client connection accepted, in arrival order, open or not
    """

    url: str = ""
    routes: bool = False
    subscribed: list[tuple[str, int]] = field(default_factory=list)
    unsubscribed: list[int] = field(default_factory=list)
    connections: list[asyncio.StreamWriter] = field(default_factory=list)
    _writers: dict[int, asyncio.StreamWriter] = field(default_factory=dict)
    # what routing reads: (subject, sid, connection, queue group) per live SUB. a sid is per connection, so two
    # clients' subscriptions are told apart by their connection, never by the sid alone
    _routes: list[tuple[str, int, asyncio.StreamWriter, str | None]] = field(default_factory=list)

    def sid_for(self, subject: str) -> int:
        """the sid a client subscribed ``subject`` under.

        :param subject: the subscribed subject
        :ptype subject: str
        :return: the sid of its most recent ``SUB``
        :rtype: int
        :raises LookupError: when nothing subscribed to ``subject``
        """
        sids = [sid for subscribed, sid in self.subscribed if subscribed == subject]
        if not sids:
            raise LookupError(f"nothing subscribed to {subject!r}; subscribed: {self.subscribed}")
        return sids[-1]

    async def deliver(self, subject: str, data: bytes) -> None:
        """send one ``MSG`` for ``subject`` to the connection subscribed to it.

        :param subject: a subject some connection subscribed to
        :ptype subject: str
        :param data: the payload
        :ptype data: bytes
        :return: nothing
        :rtype: None
        """
        sid = self.sid_for(subject)
        writer = self._writers[sid]
        writer.write(f"MSG {subject} {sid} {len(data)}\r\n".encode() + data + b"\r\n")
        await writer.drain()

    async def _route(self, op: str, parts: list[str], body: bytes) -> None:
        """hand one publish to every subscription covering its subject, once per queue group.

        :param op: ``PUB`` or ``HPUB``
        :ptype op: str
        :param parts: the command line's words
        :ptype parts: list[str]
        :param body: the payload (headers first, for ``HPUB``) and its CRLF
        :ptype body: bytes
        :return: nothing
        :rtype: None
        """
        subject = parts[1]
        sizes = parts[-2:] if op == "HPUB" else parts[-1:]
        reply = parts[2 : -len(sizes)]
        served_groups: list[str] = []
        for pattern, sid, writer, queue in list(self._routes):
            if writer.is_closing() or not _covers(pattern, subject) or (queue is not None and queue in served_groups):
                continue
            if queue is not None:
                served_groups.append(queue)
            verb = "HMSG" if op == "HPUB" else "MSG"
            line = " ".join([verb, subject, str(sid), *reply, *sizes])
            writer.write(f"{line}\r\n".encode() + body)
            await writer.drain()

    async def drop(self, index: int) -> None:
        """close one client connection from the server's side, as a server that goes away does.

        :param index: its position in :attr:`connections`
        :ptype index: int
        :return: nothing
        :rtype: None
        """
        writer = self.connections[index]
        writer.close()
        await writer.wait_closed()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """one client connection, until it closes.

        :param reader: the connection's read side
        :ptype reader: asyncio.StreamReader
        :param writer: the connection's write side
        :ptype writer: asyncio.StreamWriter
        :return: nothing
        :rtype: None
        """
        self.connections.append(writer)
        writer.write(f"INFO {json.dumps(_INFO)}\r\n".encode())
        await writer.drain()
        while line := await reader.readline():
            parts = line.decode().split()
            op = parts[0].upper() if parts else ""
            if op == "PING":
                writer.write(b"PONG\r\n")
                await writer.drain()
            elif op == "SUB":
                sid = int(parts[-1])
                self.subscribed.append((parts[1], sid))
                self._writers[sid] = writer
                self._routes.append((parts[1], sid, writer, parts[2] if len(parts) == 4 else None))
            elif op == "UNSUB":
                self.unsubscribed.append(int(parts[1]))
                self._routes = [route for route in self._routes if route[1:3] != (int(parts[1]), writer)]
            elif op in {"PUB", "HPUB"}:
                body = await reader.readexactly(int(parts[-1]) + 2)
                if self.routes:
                    await self._route(op, parts, body)
        writer.close()


def _covers(pattern: str, subject: str) -> bool:
    """whether a subscription on ``pattern`` receives a publish on ``subject``, as a NATS server matches them.

    :param pattern: the subscribed subject, ``*`` matching one token and a final ``>`` the rest
    :ptype pattern: str
    :param subject: the published subject
    :ptype subject: str
    :return: whether it matches
    :rtype: bool
    """
    wanted, given = pattern.split("."), subject.split(".")
    if wanted and wanted[-1] == ">":
        matched = len(given) >= len(wanted) and all(w in ("*", g) for w, g in zip(wanted[:-1], given, strict=False))
    else:
        matched = len(given) == len(wanted) and all(w in ("*", g) for w, g in zip(wanted, given, strict=True))
    return matched


@asynccontextmanager
async def wire_server(*, routes: bool = False) -> AsyncIterator[WireServer]:
    """a :class:`WireServer` listening on a free local port for the duration of the block.

    :param routes: route each publish to the subscriptions covering it, rather than drop it
    :ptype routes: bool
    :return: the running server
    :rtype: AsyncIterator[WireServer]
    """
    state = WireServer(routes=routes)
    server = await asyncio.start_server(state.serve, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]
    state.url = f"nats://{host}:{port}"
    try:
        yield state
    finally:
        server.close()
        await server.wait_closed()
