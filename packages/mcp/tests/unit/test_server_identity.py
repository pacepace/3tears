"""a server's version and instructions reach the client on both protocol eras; left unset, nothing changes.

the SDK's own clients over a real loopback connection: ``ClientSession`` on the handshake-era protocol (2025-11-25),
where both ride the ``initialize`` result, and ``mcp.Client`` settling on 2026-07-28, where the instructions ride the
``server/discover`` result and the version each result's ``serverInfo`` stamp. Instructions given as a callable are
written for the caller the carrying request's bearer names, on either era, stateless or stateful.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx2
import mcp
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from threetears.mcp import BearerTokenIdentityProvider, Identity, McpServer, ToolRegistry, current_bearer_token

from .conftest import LoopbackMcp


def _server(**identity: Any) -> McpServer:
    provider = MagicMock()
    provider.identify = AsyncMock(return_value=Identity(principal_type="user", principal_id=uuid4()))
    authorizer = MagicMock()
    authorizer.allows = AsyncMock(return_value=True)
    authorizer.start = AsyncMock()
    authorizer.stop = AsyncMock()
    return McpServer(
        name="identified", identity_provider=provider, authorizer=authorizer, registry=ToolRegistry(), **identity
    )


@contextlib.asynccontextmanager
async def _handshake(url: str) -> AsyncIterator[Any]:
    async with httpx2.AsyncClient() as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                yield await session.initialize()


@contextlib.asynccontextmanager
async def _modern(url: str) -> AsyncIterator[mcp.Client]:
    async with httpx2.AsyncClient() as http:
        async with mcp.Client(streamable_http_client(url, http_client=http)) as client:
            assert client.protocol_version == "2026-07-28"
            yield client


_GUIDE = "Use session_send for long work; poll with session_status."


@pytest.mark.asyncio
@pytest.mark.parametrize("stateless", [True, False], ids=["stateless", "stateful"])
async def test_the_handshake_carries_the_version_and_the_instructions(
    loopback_mcp: LoopbackMcp, stateless: bool
) -> None:
    async with loopback_mcp(_server(version="2.0.0", instructions=_GUIDE), stateless=stateless) as url:
        async with _handshake(url) as initialized:
            assert (initialized.server_info.name, initialized.server_info.version) == ("identified", "2.0.0")
            assert initialized.instructions == _GUIDE


@pytest.mark.asyncio
async def test_a_2026_client_reads_the_instructions_from_discover_and_the_version_from_the_stamp(
    loopback_mcp: LoopbackMcp,
) -> None:
    async with loopback_mcp(_server(version="2.0.0", instructions=_GUIDE)) as url:
        async with _modern(url) as client:
            assert client.instructions == _GUIDE
            await client.list_tools()
            assert client.server_info is not None
            assert (client.server_info.name, client.server_info.version) == ("identified", "2.0.0")


@pytest.mark.asyncio
async def test_left_unset_the_version_is_empty_and_no_instructions_are_sent(loopback_mcp: LoopbackMcp) -> None:
    async with loopback_mcp(_server()) as url:
        async with _handshake(url) as initialized:
            assert initialized.server_info.version == ""
            assert initialized.instructions is None
        async with _modern(url) as client:
            assert client.instructions is None


_PRINCIPALS = {
    "alice": UUID("46f7c3dd-98e4-5ef5-9a83-6d8d0d12dbdd"),
    "bob": UUID("298565c1-5e7f-54da-ac22-f3891180aa8e"),
}


async def _resolve(token: str) -> Identity:
    principal = _PRINCIPALS.get(token)
    if principal is None:
        raise RuntimeError("unknown bearer")
    return Identity(principal_type="user", principal_id=principal)


def _instructed(instructions: Any) -> McpServer:
    authorizer = MagicMock()
    authorizer.allows = AsyncMock(return_value=True)
    authorizer.start = AsyncMock()
    authorizer.stop = AsyncMock()
    return McpServer(
        name="identified",
        identity_provider=BearerTokenIdentityProvider(resolver=_resolve, token_source=current_bearer_token),
        authorizer=authorizer,
        registry=ToolRegistry(),
        instructions=instructions,
    )


class _ByCaller:
    """instructions naming the caller they were written for; records each identity it was given."""

    def __init__(self) -> None:
        self.given: list[Identity | None] = []

    def __call__(self, identity: Identity | None) -> str | None:
        self.given.append(identity)
        if identity is None:
            return None
        names = {principal: name for name, principal in _PRINCIPALS.items()}
        return f"guide for {names[identity.principal_id]}"


def _bearer(token: str | None) -> dict[str, str]:
    return {} if token is None else {"Authorization": f"Bearer {token}"}


class TestInstructionsForTheCaller:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stateless", [True, False], ids=["stateless", "stateful"])
    async def test_the_handshake_carries_each_callers_own_instructions(
        self, loopback_mcp: LoopbackMcp, stateless: bool
    ) -> None:
        async with loopback_mcp(_instructed(_ByCaller()), stateless=stateless) as url:
            seen = []
            for token in ("alice", "bob"):
                async with httpx2.AsyncClient(headers=_bearer(token)) as http:
                    async with streamable_http_client(url, http_client=http) as (read, write):
                        async with ClientSession(read, write) as session:
                            seen.append((await session.initialize()).instructions)
        assert seen == ["guide for alice", "guide for bob"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stateless", [True, False], ids=["stateless", "stateful"])
    async def test_a_2026_client_reads_its_own_instructions_from_discover(
        self, loopback_mcp: LoopbackMcp, stateless: bool
    ) -> None:
        async with loopback_mcp(_instructed(_ByCaller()), stateless=stateless) as url:
            seen = []
            for token in ("alice", "bob"):
                async with httpx2.AsyncClient(headers=_bearer(token)) as http:
                    async with mcp.Client(streamable_http_client(url, http_client=http)) as client:
                        assert client.protocol_version == "2026-07-28"
                        seen.append(client.instructions)
        assert seen == ["guide for alice", "guide for bob"]

    @pytest.mark.asyncio
    async def test_a_caller_without_an_identity_is_given_none_and_none_sends_no_instructions(
        self, loopback_mcp: LoopbackMcp
    ) -> None:
        by_caller = _ByCaller()
        async with loopback_mcp(_instructed(by_caller)) as url:
            async with _handshake(url) as initialized:
                assert initialized.instructions is None
            async with _modern(url) as client:
                assert client.instructions is None
        assert by_caller.given
        assert all(identity is None for identity in by_caller.given)

    @pytest.mark.asyncio
    async def test_the_callable_may_answer_an_awaitable(self, loopback_mcp: LoopbackMcp) -> None:
        async def guide(identity: Identity | None) -> str:
            return "anonymous guide" if identity is None else "known guide"

        async with loopback_mcp(_instructed(guide)) as url:
            async with _handshake(url) as initialized:
                assert initialized.instructions == "anonymous guide"

    @pytest.mark.asyncio
    async def test_a_failing_callable_fails_the_handshake_without_sending_its_error(
        self, loopback_mcp: LoopbackMcp, caplog: pytest.LogCaptureFixture
    ) -> None:
        def guide(identity: Identity | None) -> str:
            raise LookupError("secret table missing")

        async with loopback_mcp(_instructed(guide)) as url:
            with pytest.raises(Exception) as raised:  # noqa: PT011 -- the client's error type is the SDK's to choose
                async with _handshake(url):
                    pass
        assert "secret table missing" not in str(raised.value)
        assert any("instructions callable failed" in record.getMessage() for record in caplog.records)
