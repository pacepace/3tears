"""a tool built with ``enforce_input_schema=False`` answers input its schema refuses in its own error shape.

the listed schema stays advice to the client: the server lists it as before and does not check a call against it, so
the call reaches the authorizer and the handler (after ``prepare_arguments``, when the tool has one), which answer
bad input as the tool's own failure. A tool that keeps the default is checked as before. Through the SDK's own
clients over real loopback connections, on both protocol eras.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Mapping
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import mcp
import mcp.types as mcp_types
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from threetears.mcp import ERROR_META_KEY, CallContext, Identity, McpServer, McpTool, ToolRegistry, tool_error

from .conftest import LoopbackMcp

_PROTOCOLS = pytest.mark.parametrize("modern", [False, True], ids=["2025-11-25", "2026-07-28"])

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"n": {"type": "integer"}},
    "required": ["n"],
    "additionalProperties": False,
}


async def _counts(**arguments: Any) -> Any:
    """answers bad input in the host's own envelope, as the tool's failure."""
    n = arguments.get("n")
    unknown = sorted(set(arguments) - {"n"})
    if unknown:
        return tool_error({"ok": False, "error": f"unknown argument {unknown[0]!r}"}, code="INVALID_ARGUMENTS")
    if not isinstance(n, int):
        return tool_error({"ok": False, "error": f"n must be a whole number, not {n!r}"}, code="INVALID_ARGUMENTS")
    return {"ok": True, "n": n}


def _server(*, enforce: bool, prepare: Any = None) -> McpServer:
    registry = ToolRegistry()
    registry.register(
        McpTool(
            name="count",
            description="counts to n",
            input_schema=_SCHEMA,
            required_permission="t.count",
            handler=_counts,
            prepare_arguments=prepare,
            enforce_input_schema=enforce,
        )
    )
    provider = MagicMock()
    provider.identify = AsyncMock(return_value=Identity(principal_type="user", principal_id=uuid4()))
    authorizer = MagicMock()
    authorizer.allows = AsyncMock(return_value=True)
    authorizer.start = AsyncMock()
    authorizer.stop = AsyncMock()
    return McpServer(name="opt-out", identity_provider=provider, authorizer=authorizer, registry=registry)


@contextlib.asynccontextmanager
async def _client(url: str, *, modern: bool) -> AsyncIterator[Any]:
    async with httpx2.AsyncClient() as http:
        if modern:
            async with mcp.Client(streamable_http_client(url, http_client=http)) as client:
                assert client.protocol_version == "2026-07-28"
                yield client
        else:
            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session


class TestAToolThatAnswersBadInputItself:
    @pytest.mark.asyncio
    @_PROTOCOLS
    async def test_a_wrong_type_and_an_unknown_name_reach_the_handler(
        self, loopback_mcp: LoopbackMcp, modern: bool
    ) -> None:
        async with loopback_mcp(_server(enforce=False)) as url:
            async with _client(url, modern=modern) as session:
                wrong_type = await session.call_tool("count", {"n": "five"})
                unknown = await session.call_tool("count", {"n": 1, "m": 2})
                missing = await session.call_tool("count", {})
                fine = await session.call_tool("count", {"n": 3})
        assert wrong_type.is_error
        assert wrong_type.structured_content == {"ok": False, "error": "n must be a whole number, not 'five'"}
        assert unknown.structured_content == {"ok": False, "error": "unknown argument 'm'"}
        assert missing.structured_content == {"ok": False, "error": "n must be a whole number, not None"}
        assert wrong_type.meta is not None
        assert wrong_type.meta[ERROR_META_KEY]["code"] == "INVALID_ARGUMENTS"
        assert not fine.is_error
        assert fine.structured_content == {"ok": True, "n": 3}

    @pytest.mark.asyncio
    async def test_the_schema_is_still_listed(self, loopback_mcp: LoopbackMcp) -> None:
        async with loopback_mcp(_server(enforce=False)) as url:
            async with _client(url, modern=False) as session:
                listed = (await session.list_tools()).tools
        assert listed[0].input_schema == _SCHEMA

    @pytest.mark.asyncio
    async def test_prepare_arguments_still_runs_first(self, loopback_mcp: LoopbackMcp) -> None:
        def integers(arguments: Mapping[str, Any]) -> dict[str, Any]:
            prepared = dict(arguments)
            if isinstance(prepared.get("n"), str) and prepared["n"].isdigit():
                prepared["n"] = int(prepared["n"])
            return prepared

        async with loopback_mcp(_server(enforce=False, prepare=integers)) as url:
            async with _client(url, modern=False) as session:
                prepared = await session.call_tool("count", {"n": "4"})
        assert prepared.structured_content == {"ok": True, "n": 4}

    @pytest.mark.asyncio
    async def test_an_argument_named_as_the_context_is_still_refused(self, loopback_mcp: LoopbackMcp) -> None:
        async def with_context(*, ctx: CallContext, **arguments: Any) -> str:
            return "ran"

        registry = ToolRegistry()
        registry.register(
            McpTool(
                name="ctx",
                description="takes a context",
                input_schema={"type": "object", "properties": {}},
                required_permission="t.ctx",
                handler=with_context,
                enforce_input_schema=False,
            )
        )
        server = McpServer(
            name="opt-out-ctx",
            identity_provider=MagicMock(
                identify=AsyncMock(return_value=Identity(principal_type="user", principal_id=uuid4()))
            ),
            authorizer=MagicMock(allows=AsyncMock(return_value=True), start=AsyncMock(), stop=AsyncMock()),
            registry=registry,
        )
        async with loopback_mcp(server) as url:
            async with _client(url, modern=False) as session:
                refused = await session.call_tool("ctx", {"ctx": "spoofed"})
        assert refused.is_error
        assert refused.meta is not None
        assert refused.meta[ERROR_META_KEY] == {
            "code": "INVALID_ARGUMENTS",
            "message": "'ctx' is not an argument of this tool",
            "retryable": False,
            "argument": "ctx",
        }


class TestTheDefaultStillEnforces:
    @pytest.mark.asyncio
    @_PROTOCOLS
    async def test_a_schema_invalid_call_is_refused_before_the_handler(
        self, loopback_mcp: LoopbackMcp, modern: bool
    ) -> None:
        async with loopback_mcp(_server(enforce=True)) as url:
            async with _client(url, modern=modern) as session:
                refused = await session.call_tool("count", {"n": "five"})
        assert refused.is_error
        assert refused.structured_content is None
        block = refused.content[0]
        assert isinstance(block, mcp_types.TextContent)
        assert block.text.startswith("Input validation error: ")
        assert refused.meta is not None
        assert refused.meta[ERROR_META_KEY]["argument"] == "n"
