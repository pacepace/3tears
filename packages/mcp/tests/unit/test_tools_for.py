"""a server built with ``tools_for=`` lists and calls, for each caller, the tools that caller's answer holds.

the SDK's own clients over real loopback connections, each sending a bearer of its own: ``ClientSession`` on the
handshake-era protocol (2025-11-25) and ``mcp.Client`` settling on 2026-07-28, served stateless and stateful. A tool
one caller's answer leaves out is, to that caller, a tool no caller has: not listed, and a call naming it is answered
``UNKNOWN_TOOL`` word for word as a name nobody registered is, its handler never run.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterable
from typing import Any
from unittest.mock import AsyncMock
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
    ERROR_META_KEY,
    BearerTokenIdentityProvider,
    CallerToolProvider,
    Identity,
    McpServer,
    McpTool,
    ToolRegistry,
    current_bearer_token,
)

from .conftest import LoopbackMcp

_DEADLINE_S = 5

_PROTOCOLS = pytest.mark.parametrize("modern", [False, True], ids=["2025-11-25", "2026-07-28"])
_MODES = pytest.mark.parametrize("stateless", [True, False], ids=["stateless", "stateful"])

#: the principals the server knows, by bearer
_ALICE = UUID("00000000-0000-0000-0000-00000000a11c")
_BOB = UUID("00000000-0000-0000-0000-000000000b0b")
_PRINCIPALS = {"alice": _ALICE, "bob": _BOB}


async def _resolve(token: str) -> Identity:
    principal = _PRINCIPALS.get(token)
    if principal is None:
        raise RuntimeError("unknown bearer")
    return Identity(principal_type="user", principal_id=principal)


class _AllowAll:
    async def allows(self, identity: Identity, permission: str) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


def _tool(name: str, ran: list[str]) -> McpTool:
    async def handler() -> str:
        ran.append(name)
        return f"{name} ran"

    return McpTool(
        name=name,
        description=f"the {name} op",
        input_schema={"type": "object", "properties": {}},
        required_permission=f"t.{name}",
        handler=handler,
    )


class _Scoped:
    """every caller sees ``shared``; the ``granted`` ones (alice) also ``admin_only``. Records who it was asked for."""

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.asked: list[UUID] = []
        self.granted = {_ALICE}
        self.shared = _tool("shared", self.ran)
        self.admin_only = _tool("admin_only", self.ran)

    def __call__(self, identity: Identity) -> Iterable[McpTool]:
        self.asked.append(identity.principal_id)
        if identity.principal_id in self.granted:
            return [self.shared, self.admin_only]
        return [self.shared]


def _server(tools_for: CallerToolProvider) -> McpServer:
    return McpServer(
        name="scoped",
        identity_provider=BearerTokenIdentityProvider(resolver=_resolve, token_source=current_bearer_token),
        authorizer=_AllowAll(),
        tools_for=tools_for,
    )


@contextlib.asynccontextmanager
async def _client(url: str, bearer: str | None, *, modern: bool, **options: Any) -> AsyncIterator[Any]:
    headers = {} if bearer is None else {"Authorization": f"Bearer {bearer}"}
    async with httpx2.AsyncClient(headers=headers) as http:
        if modern:
            async with mcp.Client(streamable_http_client(url, http_client=http), **options) as client:
                assert client.protocol_version == "2026-07-28"
                yield client
        else:
            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write, **options) as session:
                    await session.initialize()
                    yield session


async def _names(session: Any) -> list[str]:
    return [tool.name for tool in (await session.list_tools()).tools]


def _error(result: mcp_types.CallToolResult) -> dict[str, Any]:
    assert result.is_error
    assert result.meta is not None
    error: dict[str, Any] = result.meta[ERROR_META_KEY]
    return error


class TestEachCallerIsServedItsOwnTools:
    @pytest.mark.asyncio
    @_PROTOCOLS
    @_MODES
    async def test_two_callers_are_listed_their_own_tools(
        self, loopback_mcp: LoopbackMcp, modern: bool, stateless: bool
    ) -> None:
        scoped = _Scoped()
        async with loopback_mcp(_server(scoped), stateless=stateless, json_response=False) as url:
            async with _client(url, "alice", modern=modern) as alice:
                alice_sees = await _names(alice)
            async with _client(url, "bob", modern=modern) as bob:
                bob_sees = await _names(bob)
        assert (alice_sees, bob_sees) == (["shared", "admin_only"], ["shared"])

    @pytest.mark.asyncio
    @_PROTOCOLS
    @_MODES
    async def test_a_tool_left_out_of_a_callers_list_answers_as_one_nobody_has(
        self, loopback_mcp: LoopbackMcp, modern: bool, stateless: bool
    ) -> None:
        scoped = _Scoped()
        async with loopback_mcp(_server(scoped), stateless=stateless, json_response=False) as url:
            async with _client(url, "bob", modern=modern) as bob:
                hidden = await bob.call_tool("admin_only", {})
                nowhere = await bob.call_tool("no_such_tool", {})
                served = await bob.call_tool("shared", {})
        assert _error(hidden) == {
            "code": "UNKNOWN_TOOL",
            "message": "no tool named 'admin_only' registered",
            "retryable": False,
        }
        assert _error(nowhere)["code"] == "UNKNOWN_TOOL"
        assert _error(nowhere)["message"] == "no tool named 'no_such_tool' registered"
        assert not served.is_error
        assert scoped.ran == ["shared"]

    @pytest.mark.asyncio
    @_PROTOCOLS
    async def test_the_caller_who_has_the_tool_can_call_it(self, loopback_mcp: LoopbackMcp, modern: bool) -> None:
        scoped = _Scoped()
        async with loopback_mcp(_server(scoped)) as url:
            async with _client(url, "alice", modern=modern) as alice:
                result = await alice.call_tool("admin_only", {})
        assert not result.is_error
        assert scoped.ran == ["admin_only"]
        assert _ALICE in scoped.asked and _BOB not in scoped.asked

    @pytest.mark.asyncio
    async def test_a_provider_may_answer_an_awaitable(self, loopback_mcp: LoopbackMcp) -> None:
        scoped = _Scoped()

        async def tools_for(identity: Identity) -> Iterable[McpTool]:
            await anyio.sleep(0)
            return scoped(identity)

        async with loopback_mcp(_server(tools_for)) as url:
            async with _client(url, "alice", modern=False) as alice:
                listed = await _names(alice)
                result = await alice.call_tool("admin_only", {})
        assert listed == ["shared", "admin_only"]
        assert not result.is_error


class TestACallerThatCannotBeResolved:
    @pytest.mark.asyncio
    @_PROTOCOLS
    async def test_its_list_is_refused_and_its_call_answers_identity_unavailable_before_any_lookup(
        self, loopback_mcp: LoopbackMcp, modern: bool
    ) -> None:
        scoped = _Scoped()
        async with loopback_mcp(_server(scoped)) as url:
            async with _client(url, None, modern=modern) as anonymous:
                with pytest.raises(MCPError, match="caller identity could not be resolved"):
                    await anonymous.list_tools()
                refused = await anonymous.call_tool("shared", {})
        assert _error(refused)["code"] == "IDENTITY_UNAVAILABLE"
        assert scoped.asked == []
        assert scoped.ran == []


class TestListChangesInStatefulMode:
    @pytest.mark.asyncio
    async def test_each_session_told_of_a_change_lists_its_own_tools_again(self, loopback_mcp: LoopbackMcp) -> None:
        scoped = _Scoped()
        server = _server(scoped)
        told = {"alice": anyio.Event(), "bob": anyio.Event()}

        def handler_for(bearer: str) -> Any:
            async def handler(message: Any) -> None:
                if isinstance(getattr(message, "root", message), mcp_types.ToolListChangedNotification):
                    told[bearer].set()

            return handler

        async with loopback_mcp(server, stateless=False, json_response=False) as url:
            async with _client(url, "alice", modern=False, message_handler=handler_for("alice")) as alice:
                async with _client(url, "bob", modern=False, message_handler=handler_for("bob")) as bob:
                    await _names(alice)
                    await _names(bob)
                    # alice's grant to admin_only goes and bob gains one
                    scoped.granted = {_BOB}
                    await server.notify_tools_changed()
                    with anyio.fail_after(_DEADLINE_S):
                        await told["alice"].wait()
                        await told["bob"].wait()
                    after = (await _names(alice), await _names(bob))
        assert after == (["shared"], ["shared", "admin_only"])


class TestTheServerTakesOneToolSource:
    def test_tools_for_with_a_registry_is_refused(self) -> None:
        with pytest.raises(ValueError, match="exactly one of registry= and tool_provider=, or tools_for="):
            McpServer(
                name="x",
                identity_provider=AsyncMock(),
                authorizer=_AllowAll(),
                registry=ToolRegistry(),
                tools_for=_Scoped(),
            )

    def test_tools_for_with_a_tool_provider_is_refused(self) -> None:
        with pytest.raises(ValueError, match="exactly one of registry= and tool_provider=, or tools_for="):
            McpServer(
                name="x",
                identity_provider=AsyncMock(),
                authorizer=_AllowAll(),
                tool_provider=list,
                tools_for=_Scoped(),
            )
