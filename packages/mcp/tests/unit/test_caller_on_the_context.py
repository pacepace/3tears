"""a handler's call context names its caller and, over Streamable HTTP, the headers of the request that carried it.

the SDK's own clients over real loopback connections, each sending a bearer and a header of its own:
``ClientSession`` on the handshake-era protocol (2025-11-25) and ``mcp.Client`` settling on 2026-07-28, served
stateless and stateful. The identity is the one the server's resolver answered, ``host`` and all: the package
carries the host's object to the handler without reading it.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx2
import mcp
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from threetears.mcp import (
    BearerTokenIdentityProvider,
    CallContext,
    Identity,
    McpServer,
    McpTool,
    ToolRegistry,
    current_bearer_token,
)

from .conftest import LoopbackMcp

_PROTOCOLS = pytest.mark.parametrize("modern", [False, True], ids=["2025-11-25", "2026-07-28"])
_MODES = pytest.mark.parametrize("stateless", [True, False], ids=["stateless", "stateful"])


@dataclass(frozen=True)
class _Account:
    """what a host keeps about a caller, which the package never reads."""

    handle: str


_PRINCIPALS: dict[str, UUID] = {
    "alice": UUID("19d5c659-7638-5e33-8dc2-eb3c83d51a09"),
    "bob": UUID("f0c3359f-4cea-5c5f-9838-03301983121c"),
}


async def _resolve(token: str) -> Identity:
    principal = _PRINCIPALS.get(token)
    if principal is None:
        raise RuntimeError("unknown bearer")
    return Identity(principal_type="user", principal_id=principal, host=_Account(handle=token))


class _AllowAll:
    def __init__(self) -> None:
        self.allowed: list[Identity] = []

    async def allows(self, identity: Identity, permission: str) -> bool:
        self.allowed.append(identity)
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class _Seen:
    def __init__(self) -> None:
        self.contexts: list[CallContext] = []

    async def whoami(self, *, ctx: CallContext) -> str:
        self.contexts.append(ctx)
        return "ok"


def _server(seen: _Seen, authorizer: _AllowAll) -> McpServer:
    registry = ToolRegistry()
    registry.register(
        McpTool(
            name="whoami",
            description="who is calling",
            input_schema={"type": "object", "properties": {}},
            required_permission="t.whoami",
            handler=seen.whoami,
        )
    )
    return McpServer(
        name="caller",
        identity_provider=BearerTokenIdentityProvider(resolver=_resolve, token_source=current_bearer_token),
        authorizer=authorizer,
        registry=registry,
    )


@contextlib.asynccontextmanager
async def _client(url: str, http: httpx2.AsyncClient, *, modern: bool) -> AsyncIterator[Any]:
    if modern:
        async with mcp.Client(streamable_http_client(url, http_client=http)) as client:
            assert client.protocol_version == "2026-07-28"
            yield client
    else:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


class TestTheContextNamesTheCaller:
    @pytest.mark.asyncio
    @_PROTOCOLS
    @_MODES
    async def test_the_handler_sees_the_identity_the_authorizer_allowed_host_and_all(
        self, loopback_mcp: LoopbackMcp, modern: bool, stateless: bool
    ) -> None:
        seen, authorizer = _Seen(), _AllowAll()
        async with loopback_mcp(_server(seen, authorizer), stateless=stateless) as url:
            for token in ("alice", "bob"):
                async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
                    async with _client(url, http, modern=modern) as session:
                        assert not (await session.call_tool("whoami", {})).is_error
        identities = [ctx.identity for ctx in seen.contexts]
        assert [identity.principal_id for identity in identities if identity is not None] == [
            _PRINCIPALS["alice"],
            _PRINCIPALS["bob"],
        ]
        assert [identity.host for identity in identities if identity is not None] == [
            _Account("alice"),
            _Account("bob"),
        ]
        assert identities == authorizer.allowed

    @pytest.mark.asyncio
    @_PROTOCOLS
    @_MODES
    async def test_the_handler_sees_the_headers_of_the_request_that_carried_its_call(
        self, loopback_mcp: LoopbackMcp, modern: bool, stateless: bool
    ) -> None:
        seen = _Seen()
        async with loopback_mcp(_server(seen, _AllowAll()), stateless=stateless) as url:
            async with httpx2.AsyncClient(headers={"Authorization": "Bearer alice", "X-Trace": "first"}) as http:
                async with _client(url, http, modern=modern) as session:
                    await session.call_tool("whoami", {})
                    http.headers["X-Trace"] = "second"
                    await session.call_tool("whoami", {})
        traces = [ctx.headers.get("x-trace") if ctx.headers is not None else None for ctx in seen.contexts]
        assert traces == ["first", "second"]
        first = seen.contexts[0].headers
        assert first is not None
        assert first.get("X-Trace") == "first"
        assert first.get("authorization") == "Bearer alice"


class TestAContextBuiltByItself:
    def test_it_names_no_caller_and_no_headers(self) -> None:
        ctx = CallContext(tool_name="t")
        assert (ctx.identity, ctx.headers) == (None, None)

    def test_it_carries_what_it_is_given(self) -> None:
        identity = Identity(principal_type="user", principal_id=uuid4())
        ctx = CallContext(tool_name="t", identity=identity, headers={"x-trace": "t1"})
        assert ctx.identity is identity
        assert ctx.headers == {"x-trace": "t1"}


class TestTheHostsObjectOnAnIdentity:
    def test_none_unless_the_host_sets_one(self) -> None:
        assert Identity(principal_type="user", principal_id=uuid4()).host is None

    def test_it_takes_no_part_in_equality_hashing_or_repr(self) -> None:
        principal = uuid4()
        bare = Identity(principal_type="user", principal_id=principal)
        carrying = Identity(principal_type="user", principal_id=principal, host={"unhashable": ["payload"]})
        assert carrying == bare
        assert hash(carrying) == hash(bare)
        assert "unhashable" not in repr(carrying)
