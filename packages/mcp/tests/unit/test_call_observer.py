"""a server's call observer is told of every ``tools/call`` once, however it ended, and cannot change its answer.

the SDK's own clients over real loopback connections: ``ClientSession`` on the handshake-era protocol (2025-11-25)
and ``mcp.Client`` settling on 2026-07-28, served stateless and stateful. Each outcome is one record: a success, each
of the server's own refusals (an unknown tool, refused arguments, no identity, the authorizer's refusal and its own
code), a tool's named failure, a raised error, a cancellation, and a request the SDK refused before the server's
handler ran.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import anyio
import httpx2
import mcp
import mcp.types as mcp_types
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from threetears.mcp import (
    BearerTokenIdentityProvider,
    CallContext,
    CallRecord,
    Identity,
    McpServer,
    McpTool,
    McpToolError,
    Refusal,
    ToolCall,
    ToolRegistry,
    current_bearer_token,
)

from .conftest import LoopbackMcp

_DEADLINE_S = 5

_PROTOCOLS = pytest.mark.parametrize("modern", [False, True], ids=["2025-11-25", "2026-07-28"])
_MODES = pytest.mark.parametrize("stateless", [True, False], ids=["stateless", "stateful"])

_ALICE = UUID("7c8c38be-acac-5338-b298-5c84312483f6")


async def _resolve(token: str) -> Identity:
    if token != "alice":
        raise RuntimeError("unknown bearer")
    return Identity(principal_type="user", principal_id=_ALICE)


class _ByToolName:
    """refuses ``denied``, refuses ``conflicted`` with a code of its own, allows the rest."""

    async def allows(self, identity: Identity, permission: str) -> bool:
        return True

    async def authorize_call(self, identity: Identity, call: ToolCall) -> bool | Refusal:
        if call.tool_name == "denied":
            return False
        if call.tool_name == "conflicted":
            return Refusal(code="CONFLICT", message="changed under you")
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class _Tools:
    def __init__(self) -> None:
        self.started = anyio.Event()
        self.contexts: list[CallContext] = []

    async def ok(self) -> str:
        await anyio.sleep(0.02)
        return "ok"

    async def boom(self) -> str:
        raise ValueError("the tool broke")

    async def named(self) -> str:
        raise McpToolError("CONFLICT", "someone else wrote it")

    async def slow(self, *, ctx: CallContext) -> str:
        self.contexts.append(ctx)
        self.started.set()
        await anyio.sleep(30)
        return "never"


def _tool(name: str, handler: Any, schema: dict[str, Any] | None = None) -> McpTool:
    return McpTool(
        name=name,
        description=f"the {name} op",
        input_schema=schema if schema is not None else {"type": "object", "properties": {}},
        required_permission=f"t.{name}",
        handler=handler,
    )


class _Log:
    """the observer: keeps every record it is told of."""

    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    def __call__(self, record: CallRecord) -> None:
        self.records.append(record)


def _server(observer: Any, tools: _Tools) -> McpServer:
    registry = ToolRegistry()
    registry.register(_tool("ok", tools.ok))
    registry.register(
        _tool("strict", tools.ok, {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]})
    )
    registry.register(_tool("boom", tools.boom))
    registry.register(_tool("named", tools.named))
    registry.register(_tool("denied", tools.ok))
    registry.register(_tool("conflicted", tools.ok))
    registry.register(_tool("slow", tools.slow))
    return McpServer(
        name="observed",
        identity_provider=BearerTokenIdentityProvider(resolver=_resolve, token_source=current_bearer_token),
        authorizer=_ByToolName(),
        registry=registry,
        call_observer=observer,
    )


@contextlib.asynccontextmanager
async def _client(url: str, bearer: str | None, *, modern: bool) -> AsyncIterator[Any]:
    headers = {} if bearer is None else {"Authorization": f"Bearer {bearer}"}
    async with httpx2.AsyncClient(headers=headers) as http:
        if modern:
            async with mcp.Client(streamable_http_client(url, http_client=http)) as client:
                assert client.protocol_version == "2026-07-28"
                yield client
        else:
            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session


class TestEveryOutcomeIsOneRecord:
    @pytest.mark.asyncio
    @_PROTOCOLS
    @_MODES
    async def test_each_answer_is_told_once_with_its_code_and_caller(
        self, loopback_mcp: LoopbackMcp, modern: bool, stateless: bool
    ) -> None:
        log = _Log()
        calls = [
            ("ok", {}, None),
            ("no_such_tool", {}, "UNKNOWN_TOOL"),
            ("strict", {"n": "five"}, "INVALID_ARGUMENTS"),
            ("denied", {}, "PERMISSION_DENIED"),
            ("conflicted", {}, "CONFLICT"),
            ("named", {}, "CONFLICT"),
            ("boom", {}, "HANDLER_ERROR"),
        ]
        async with loopback_mcp(_server(log, _Tools()), stateless=stateless, json_response=False) as url:
            async with _client(url, "alice", modern=modern) as session:
                for name, arguments, _ in calls:
                    await session.call_tool(name, arguments)
        assert [(record.tool_name, record.code) for record in log.records] == [(name, code) for name, _, code in calls]
        assert all(record.identity is not None and record.identity.principal_id == _ALICE for record in log.records)
        assert [record.succeeded for record in log.records] == [True] + [False] * (len(calls) - 1)
        assert not any(record.cancelled for record in log.records)

    @pytest.mark.asyncio
    @_PROTOCOLS
    async def test_a_raised_error_and_a_named_failure_carry_their_exception(
        self, loopback_mcp: LoopbackMcp, modern: bool
    ) -> None:
        log = _Log()
        async with loopback_mcp(_server(log, _Tools())) as url:
            async with _client(url, "alice", modern=modern) as session:
                await session.call_tool("boom", {})
                await session.call_tool("named", {})
                await session.call_tool("ok", {})
        boom, named, ok = log.records
        assert isinstance(boom.error, ValueError)
        assert str(boom.error) == "the tool broke"
        assert isinstance(named.error, McpToolError)
        assert ok.error is None

    @pytest.mark.asyncio
    @_PROTOCOLS
    async def test_a_caller_without_an_identity_is_told_with_none(
        self, loopback_mcp: LoopbackMcp, modern: bool
    ) -> None:
        log = _Log()
        async with loopback_mcp(_server(log, _Tools())) as url:
            async with _client(url, None, modern=modern) as session:
                await session.call_tool("ok", {})
                await session.call_tool("no_such_tool", {})
        assert [(record.code, record.identity) for record in log.records] == [
            ("IDENTITY_UNAVAILABLE", None),
            ("UNKNOWN_TOOL", None),
        ]
        assert isinstance(log.records[0].error, RuntimeError)

    @pytest.mark.asyncio
    async def test_the_duration_covers_the_call(self, loopback_mcp: LoopbackMcp) -> None:
        log = _Log()
        async with loopback_mcp(_server(log, _Tools())) as url:
            async with _client(url, "alice", modern=False) as session:
                await session.call_tool("ok", {})
        assert log.records[0].duration >= 0.02

    @pytest.mark.asyncio
    async def test_a_cancelled_call_is_told_once_as_cancelled(self, loopback_mcp: LoopbackMcp) -> None:
        log, tools = _Log(), _Tools()
        answered: list[MCPError] = []
        async with loopback_mcp(_server(log, tools), stateless=False, json_response=False) as url:
            async with _client(url, "alice", modern=False) as session:

                async def call_slow() -> None:
                    # the SDK answers a cancelled request with an error, which the client raises
                    try:
                        await session.call_tool("slow", {})
                    except MCPError as exc:
                        answered.append(exc)

                async with anyio.create_task_group() as group:
                    group.start_soon(call_slow)
                    with anyio.fail_after(_DEADLINE_S):
                        await tools.started.wait()
                    request_id = tools.contexts[0].request_id
                    assert request_id is not None
                    await session.send_notification(
                        mcp_types.CancelledNotification(
                            params=mcp_types.CancelledNotificationParams(request_id=request_id, reason="test")
                        )
                    )
                    with anyio.fail_after(_DEADLINE_S):
                        while not (log.records and answered):
                            await anyio.sleep(0.01)
                    group.cancel_scope.cancel()
                # a later call shows nothing more arrived for the cancelled one
                await session.call_tool("ok", {})
        cancelled, later = log.records
        assert [str(exc) for exc in answered] == ["Request cancelled"]
        assert (cancelled.tool_name, cancelled.cancelled, cancelled.code) == ("slow", True, None)
        assert not cancelled.succeeded
        assert cancelled.identity is not None
        assert later.tool_name == "ok"

    @pytest.mark.asyncio
    async def test_a_request_the_sdk_refuses_is_told_as_malformed(self, loopback_mcp: LoopbackMcp) -> None:
        log = _Log()
        async with loopback_mcp(_server(log, _Tools())) as url:
            async with httpx2.AsyncClient(
                headers={
                    "Authorization": "Bearer alice",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-11-25",
                }
            ) as http:
                response = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}})
        assert "error" in json.loads(response.text)
        assert len(log.records) == 1
        refused = log.records[0]
        assert (refused.tool_name, refused.code) == (None, "MALFORMED_REQUEST")
        assert refused.error is not None
        assert refused.identity is not None and refused.identity.principal_id == _ALICE


class TestAnObserverThatRaises:
    @pytest.mark.asyncio
    @_PROTOCOLS
    async def test_the_answer_is_unchanged_and_the_failure_is_logged(
        self, loopback_mcp: LoopbackMcp, modern: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        def observer(record: CallRecord) -> None:
            raise RuntimeError("the call log is down")

        with caplog.at_level(logging.ERROR, logger="threetears.mcp.server"):
            async with loopback_mcp(_server(observer, _Tools())) as url:
                async with _client(url, "alice", modern=modern) as session:
                    ok = await session.call_tool("ok", {})
                    refused = await session.call_tool("no_such_tool", {})
        assert not ok.is_error
        assert isinstance(ok.content[0], mcp_types.TextContent)
        assert ok.content[0].text == "ok"
        assert refused.is_error
        assert [record.getMessage() for record in caplog.records if "observer" in record.getMessage()] == [
            "MCP call observer raised; the call's answer is unchanged",
        ] * 2
