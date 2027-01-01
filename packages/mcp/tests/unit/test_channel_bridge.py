"""
the stdio Claude Code channel bridge (threetears.mcp.channel, ``threetears-mcp channel``).

what is pinned: it answers ``initialize`` with the ``claude/channel`` capability, its instructions and a
handshake revision (never 2026-07-28, which Claude Code does not register as a channel), refuses the 2026-07-28
envelope with the revisions it speaks, and once the client is initialized turns each stream event into one
``notifications/claude/channel`` whose meta keys are identifiers; it sends the key only as the bearer token.
The process test drives the real command over stdio against a local event stream.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import httpx

from threetears.mcp.channel import ChannelBridge, negotiate, read_key

#: what Claude Code's channels contract names (code.claude.com/docs/en/channels-reference)
CHANNEL_CAPABILITY = "claude/channel"
NOTIFICATION = "notifications/claude/channel"
HANDSHAKE_REVISIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

_DELIVERY = {
    "type": "delivery",
    "request_id": "r-1",
    "kind": "question",
    "from": "agent:a",
    "to": "agent:b",
    "text": "Which tile is hers?",
    "conversation_id": None,
    "expects_answer": True,
    "expires_at": None,
}


def test_the_handshake_never_lands_on_the_modern_revision() -> None:
    assert negotiate("2026-07-28") == HANDSHAKE_REVISIONS[0] == "2025-11-25"
    assert negotiate("2025-06-18") == "2025-06-18" and negotiate(None) == "2025-11-25"


async def _followed(chunks: list[str]) -> list[dict[str, Any]]:
    """the notifications the bridge writes for one stream response made of ``chunks``."""
    out: list[dict[str, Any]] = []
    got = asyncio.Event()

    async def write(message: dict[str, Any]) -> None:
        out.append(message)
        got.set()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer k"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(chunks).encode())

    bridge = ChannelBridge(url="http://app/stream", key="k", name="app-requests", max_backoff=60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = asyncio.create_task(bridge.follow(write, client=client))
        await asyncio.wait_for(got.wait(), timeout=5)
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    return out


async def test_each_event_becomes_one_notification_with_identifier_meta() -> None:
    odd = {**_DELIVERY, "request_id": "r-3", "odd-key": 1}
    notice = {
        "type": "notice",
        "event": "answered",
        "request_id": "r-2",
        "kind": "question",
        "status": "pending",
        "by": "user:x",
        "answer": "tile 3",
        "text": "Which?",
    }
    out = await _followed(
        [
            ": open\n\n",
            f"event: delivery\ndata: {json.dumps(_DELIVERY)}\n\n",
            ": keep-alive\n\n",
            "event: other\ndata: {}\n\n",
            "event: delivery\ndata: not json\n\n",
            f"event: notice\ndata: {json.dumps(notice)}\n\n",
            f"event: delivery\ndata: {json.dumps(odd)}\n\n",
        ]
    )
    assert [m["method"] for m in out] == [NOTIFICATION] * 3 and all("id" not in m for m in out)
    first, second, third = (m["params"] for m in out)
    assert first["content"] == "Which tile is hers?"
    assert first["meta"] == {
        "request_id": "r-1",
        "kind": "question",
        "from": "agent:a",
        "type": "delivery",
        "expects_answer": "yes",
    }
    assert second["content"].startswith("Your question was answered by user:x: tile 3")
    assert second["meta"]["event"] == "answered"
    assert all(k.replace("_", "").isalnum() for k in third["meta"])


async def test_a_delivery_is_written_once_and_confirmed_each_time_it_comes() -> None:
    """the app sends again what it was not told arrived: the repeat is confirmed by its own number, never written."""
    out: list[dict[str, Any]] = []
    confirmed: list[Any] = []
    enough = asyncio.Event()

    async def write(message: dict[str, Any]) -> None:
        out.append(message)

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer k"
        if request.method == "POST":
            assert request.url == "http://app/stream/received?team=x"
            confirmed.append((json.loads(request.content), len(out)))
            if len(confirmed) == 2:
                enough.set()
                return httpx.Response(409)
            raise httpx.ConnectError("the app went away", request=request)
        assert request.headers["x-confirm-receipt"] == "yes"
        events = [
            {**_DELIVERY, "delivery_id": "d-1", "handover": 1},
            {**_DELIVERY, "delivery_id": "d-1", "handover": 2},
        ]
        text = "".join(f"event: delivery\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=text.encode())

    bridge = ChannelBridge(url="http://app/stream/?team=x", key="k", name="app-requests", max_backoff=60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = asyncio.create_task(bridge.follow(write, client=client))
        await asyncio.wait_for(enough.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(out) == 1
    # each said only after the client had it
    assert confirmed == [({"delivery_id": "d-1", "handover": 1}, 1), ({"delivery_id": "d-1", "handover": 2}, 1)]


async def test_initialize_ping_tools_and_the_modern_envelope() -> None:
    bridge = ChannelBridge(url="http://x", key="secret-key", name="app-requests")
    out: list[dict[str, Any]] = []

    async def write(message: dict[str, Any]) -> None:
        out.append(message)

    await bridge.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2026-07-28", "capabilities": {}},
        },
        write,
    )
    result = out[-1]["result"]
    assert result["protocolVersion"] == "2025-11-25"
    assert result["capabilities"] == {"experimental": {CHANNEL_CAPABILITY: {}}}
    assert "app-requests" in result["instructions"] and result["serverInfo"]["name"] == "app-requests"
    await bridge.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"}, write)
    assert out[-1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    await bridge.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, write)
    assert out[-1]["result"] == {"tools": []}
    await bridge.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/list",
            "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}},
        },
        write,
    )
    assert out[-1]["error"]["code"] == -32022 and out[-1]["error"]["data"]["supported"] == list(HANDSHAKE_REVISIONS)
    await bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, write)
    assert len(out) == 4  # a notification gets no answer
    assert "secret-key" not in repr(bridge)


def test_the_key_file_is_read_trimmed(tmp_path: Path) -> None:
    (tmp_path / "k").write_text("  abc123  \n")
    assert read_key(tmp_path / "k") == "abc123"
    (tmp_path / "e").write_text("\n")
    with pytest.raises(ValueError):
        read_key(tmp_path / "e")


def test_the_key_file_is_utf8_whatever_the_locale_says(tmp_path: Path) -> None:
    """a key holding non-ASCII UTF-8 reads back exactly, in a process whose locale encoding is ASCII: the file is
    decoded as UTF-8, never by the locale."""
    key = "clé-ключ-鍵"
    (tmp_path / "k").write_bytes(f"{key}\n".encode("utf-8"))
    read = subprocess.run(  # noqa: S603 - this interpreter, a fixed program
        [
            sys.executable,
            "-c",
            "import sys; from threetears.mcp.channel import read_key; "
            "sys.stdout.buffer.write(read_key(sys.argv[1]).encode('utf-8'))",
            str(tmp_path / "k"),
        ],
        capture_output=True,
        env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "ascii"},
        check=False,
    )
    assert read.returncode == 0, read.stderr.decode("utf-8", "replace")
    assert read.stdout.decode("utf-8") == key


async def _stream_server(events: list[dict[str, Any]], seen: list[str]) -> tuple[asyncio.Server, int]:
    """a local event stream: checks the bearer key, sends each event, then holds the connection open."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        seen.append(head)
        if "authorization: bearer the-key" not in head.lower():
            writer.write(b"HTTP/1.1 401 Unauthorized\r\ncontent-length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\n\r\n: open\n\n")
        for body in events:
            writer.write(f"event: {body['type']}\ndata: {json.dumps(body)}\n\n".encode())
        await writer.drain()
        await asyncio.sleep(30)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _line(proc: asyncio.subprocess.Process) -> dict[str, Any]:
    assert proc.stdout is not None
    line: dict[str, Any] = json.loads(await asyncio.wait_for(proc.stdout.readline(), timeout=20))
    return line


async def test_the_command_is_a_channel_over_stdio(tmp_path: Path) -> None:
    seen: list[str] = []
    notice = {
        "type": "notice",
        "event": "settled",
        "request_id": "r-9",
        "kind": "question",
        "status": "answered",
        "by": "user:x",
        "answer": "yes",
    }
    server, port = await _stream_server([_DELIVERY, notice], seen)
    key = tmp_path / "key"
    key.write_text("the-key\n")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from threetears.mcp.cli import main; raise SystemExit(main())",
        "channel",
        "--url",
        f"http://127.0.0.1:{port}/stream",
        "--key-file",
        str(key),
        "--name",
        "app-requests",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ},
    )
    assert proc.stdin is not None
    try:
        proc.stdin.write(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "a-client"},
                        },
                    }
                )
                + "\n"
            ).encode()
        )
        await proc.stdin.drain()
        init = await _line(proc)
        assert init["id"] == 0 and init["result"]["capabilities"]["experimental"] == {CHANNEL_CAPABILITY: {}}
        assert init["result"]["protocolVersion"] == "2025-11-25"
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode())
        await proc.stdin.drain()
        first, second = await _line(proc), await _line(proc)
        assert first["method"] == second["method"] == NOTIFICATION and "id" not in first
        assert first["params"]["content"] == "Which tile is hers?"
        assert first["params"]["meta"]["request_id"] == "r-1" and first["params"]["meta"]["from"] == "agent:a"
        assert second["params"]["meta"]["event"] == "settled"
        assert any("bearer the-key" in h.lower() for h in seen)
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except TimeoutError:
            proc.kill()
            await proc.wait()
        server.close()
    assert proc.stderr is not None
    assert b"the-key" not in await proc.stderr.read()  # the key never reaches the logs


async def test_the_bridge_follows_a_redirect_to_the_slashed_stream_with_its_key() -> None:
    from threetears.mcp.channel import stream_client

    seen: list[tuple[str, str | None]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("authorization")))
        if not request.url.path.endswith("/"):
            return httpx.Response(307, headers={"location": str(request.url) + "/"})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="")

    async with stream_client(httpx.MockTransport(respond)) as client:
        async with client.stream("GET", "http://app.test/stream", headers={"Authorization": "Bearer k"}) as r:
            assert r.status_code == 200
    assert seen == [("/stream", "Bearer k"), ("/stream/", "Bearer k")]


def test_the_bridge_is_installed_as_the_threetears_mcp_command() -> None:
    """A consumer's MCP config starts the bridge as ``threetears-mcp channel``: a merge once dropped the script from
    the package, and every channel session failed to start ("Connection closed")."""
    from importlib.metadata import entry_points

    from threetears.mcp import cli

    (ep,) = [e for e in entry_points(group="console_scripts") if e.name == "threetears-mcp"]
    assert ep.load() is cli.main


async def test_what_came_through_an_inbox_is_confirmed_by_whose_copy_it_is() -> None:
    """one request may come to two inboxes of one agent: each copy is written, and confirmed by its own address."""
    out: list[dict[str, Any]] = []
    confirmed: list[Any] = []
    enough = asyncio.Event()

    async def write(message: dict[str, Any]) -> None:
        out.append(message["params"]["meta"])

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            confirmed.append(json.loads(request.content))
            if len(confirmed) == 2:
                enough.set()
            return httpx.Response(200)
        inboxes = ("right:message.work@messages.a", "right:message.work@messages.b")
        events = [{**_DELIVERY, "delivery_id": "d-1", "handover": 1, "to": each, "inbox": each} for each in inboxes]
        text = "".join(f"event: delivery\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=text.encode())

    bridge = ChannelBridge(url="http://app/stream", key="k", name="app-requests", max_backoff=60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = asyncio.create_task(bridge.follow(write, client=client))
        await asyncio.wait_for(enough.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [said["to"][-1] for said in confirmed] == ["a", "b"]
    assert [(meta["inbox"][-1], meta["handover"]) for meta in out] == [("a", "1"), ("b", "1")]


async def test_an_inboxs_message_under_a_new_number_is_told_again() -> None:
    """it is read and answered by its number: the client needs the one that counts now. the same number is a repeat."""
    out: list[str] = []
    confirmed: list[int] = []
    enough = asyncio.Event()

    async def write(message: dict[str, Any]) -> None:
        out.append(message["params"]["meta"]["handover"])

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            confirmed.append(json.loads(request.content)["handover"])
            if len(confirmed) == 4:
                enough.set()
            return httpx.Response(200)
        to = "right:message.work@messages.a"
        events = [{**_DELIVERY, "delivery_id": "d-1", "handover": n, "to": to, "inbox": to} for n in (1, 1, 2, 2)]
        text = "".join(f"event: delivery\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=text.encode())

    bridge = ChannelBridge(url="http://app/stream", key="k", name="app-requests", max_backoff=60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = asyncio.create_task(bridge.follow(write, client=client))
        await asyncio.wait_for(enough.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert out == ["1", "2"] and confirmed == [1, 1, 2, 2]
