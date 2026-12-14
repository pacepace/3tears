"""tests for ToolServer NATS-based tool serving."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from threetears.agent.tools.base_tool import MCPToolDefinition, TearsTool, ToolResult
from threetears.agent.tools.server import (
    CALLS_IN_FLIGHT,
    CallRequest,
    CallResponse,
    HeartbeatMessage,
    RegistrationManifest,
    ToolManifestEntry,
    ToolServer,
)
from threetears.core.security import (
    IDENTITY_REFUSED,
    IDENTITY_REFUSED_MESSAGE,
    TOOL_PROXY_ASSERTION_UNVERIFIED,
    TOOL_PROXY_ASSERTION_UNVERIFIED_MESSAGE,
    ProxyAssertionSigner,
)
from threetears.core.security.identity_token import (
    IdentityClaims,
    build_jwks,
    generate_signing_keypair,
    sign_identity_token,
)
from threetears.interfaces.media import ObjectHandle
from threetears.nats import IncomingMessage, NatsClient, Subjects

from packages.agent.tools.tests.unit.tools.pod_auth import RecordingNatsClient
from threetears.core.testing.replay_guard import FakeReplayGuard
from packages.agent.tools.tests.unit.tools.pod_auth import jwks_provider as _pod_jwks_provider
from packages.agent.tools.tests.unit.tools.pod_auth import mint_user_assertion as _pod_mint_hub_token
from packages.agent.tools.tests.unit.tools.pod_auth import recording_tool_server as _recording_tool_server
from packages.agent.tools.tests.unit.tools.pod_auth import signed_call_payload as _signed_call_payload


# -- helpers --


class StubTool(TearsTool):
    """stub TearsTool for testing ToolServer."""

    def __init__(self, name: str = "test.stub", version: str = "1.0") -> None:
        """initialize stub tool.

        :param name: namespaced tool name
        :ptype name: str
        :param version: version string
        :ptype version: str
        """
        self._name = name
        self._version = version

    async def execute(self, **kwargs: Any) -> ToolResult:
        """execute stub tool.

        :param kwargs: tool input parameters
        :ptype kwargs: Any
        :return: success result echoing arguments
        :rtype: ToolResult
        """
        result = ToolResult(
            success=True,
            content=json.dumps(kwargs),
        )
        return result

    def mcp_schema(self) -> MCPToolDefinition:
        """return stub MCP schema.

        :return: tool definition
        :rtype: MCPToolDefinition
        """
        result = MCPToolDefinition(
            name=self._name,
            version=self._version,
            description="stub tool for testing",
            input_schema={"type": "object", "properties": {}},
        )
        return result

    def mcp_name(self) -> str:
        """return namespaced tool name.

        :return: namespaced tool name
        :rtype: str
        """
        return self._name

    def mcp_version(self) -> str:
        """return tool version.

        :return: version string
        :rtype: str
        """
        return self._version


class FailingTool(TearsTool):
    """stub TearsTool that always raises on execute."""

    async def execute(self, **kwargs: Any) -> ToolResult:
        """execute and raise.

        :param kwargs: ignored
        :ptype kwargs: Any
        :return: never returns
        :rtype: ToolResult
        :raises RuntimeError: always
        """
        raise RuntimeError("intentional failure")

    def mcp_schema(self) -> MCPToolDefinition:
        """return failing tool MCP schema.

        :return: tool definition
        :rtype: MCPToolDefinition
        """
        result = MCPToolDefinition(
            name="test.failing",
            version="1.0",
            description="tool that always fails",
            input_schema={"type": "object", "properties": {}},
        )
        return result

    def mcp_name(self) -> str:
        """return namespaced tool name.

        :return: namespaced tool name
        :rtype: str
        """
        return "test.failing"

    def mcp_version(self) -> str:
        """return tool version.

        :return: version string
        :rtype: str
        """
        return "1.0"


def _make_nats_msg(
    data: dict[str, Any],
    *,
    reply_subject: str = "_INBOX.test",
) -> IncomingMessage:
    """build an :class:`IncomingMessage` envelope for handler tests.

    handlers receive the wrapper's typed envelope (``data`` +
    ``reply_subject``); the legacy ``msg.respond(...)`` shape was
    replaced by ``self._respond(msg, response)`` which routes through
    :meth:`NatsClient.publish_reply` against the inbound reply
    subject. tests build the server over a recording client
    (:func:`_recording_tool_server`) so they can assert which response
    landed on which reply subject.

    :param data: payload dict to serialize as JSON
    :ptype data: dict[str, Any]
    :param reply_subject: reply inbox subject the handler will respond on
    :ptype reply_subject: str
    :return: wrapper-shaped envelope
    :rtype: IncomingMessage
    """
    return IncomingMessage(
        data=json.dumps(data).encode("utf-8"),
        reply_subject=reply_subject,
        subject="3tears.tools.internal.test-pod",
    )


class _RecordingResolutionCache:
    """an object-resolution store that answers every lookup and records the ask."""

    def __init__(self, handle: ObjectHandle) -> None:
        self._handle = handle
        self.lookups: list[tuple[UUID, UUID]] = []
        self.remembered: list[tuple[UUID, ObjectHandle]] = []

    async def lookup(self, customer_id: UUID, object_id: UUID) -> ObjectHandle | None:
        """record the ask and answer with the configured handle."""
        self.lookups.append((customer_id, object_id))
        return self._handle

    async def remember(self, customer_id: UUID, handle: ObjectHandle) -> None:
        """record a write that should never happen while lookup answers."""
        self.remembered.append((customer_id, handle))


# -- registration tests --


class TestToolServerRegister:
    """tests for ToolServer.register method."""

    def test_register_adds_tool(self) -> None:
        """register stores tool keyed by name@version."""
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        tool = StubTool(name="test.stub", version="1.0")
        server.register(tool)
        assert "test.stub@1.0" in server.tool_names
        assert server.tools_count == 1

    def test_register_multiple_tools(self) -> None:
        """register stores multiple distinct tools."""
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        tool_a = StubTool(name="test.alpha", version="1.0")
        tool_b = StubTool(name="test.beta", version="2.0")
        server.register(tool_a)
        server.register(tool_b)
        assert server.tools_count == 2
        assert "test.alpha@1.0" in server.tool_names
        assert "test.beta@2.0" in server.tool_names

    def test_register_same_key_overwrites(self) -> None:
        """registering tool with same name@version overwrites previous.

        the ``name@version`` key stays at one registration (the later
        ``register`` call wins) so ``tools_count`` remains 1 and
        ``tool_names`` carries exactly one entry. dispatch semantics
        (``tool_b`` replaces ``tool_a``) are covered in
        :class:`TestToolServerHandleCall`.
        """
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        tool_a = StubTool(name="test.stub", version="1.0")
        tool_b = StubTool(name="test.stub", version="1.0")
        server.register(tool_a)
        server.register(tool_b)
        assert server.tools_count == 1
        assert server.tool_names == ("test.stub@1.0",)


# -- serve tests --


class TestToolServerServe:
    """tests for ToolServer.serve method (mocked NATS)."""

    @pytest.mark.asyncio
    async def test_serve_connects_to_nats(self) -> None:
        """serve connects to NATS server at configured URL."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="test-pod-1",
        )
        tool = StubTool()
        server.register(tool)

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            # start serve in background, then shut down quickly
            serve_task = asyncio.create_task(server.serve())
            # give event loop a tick for serve to start
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        mock_nc.subscribe.assert_called()

    @pytest.mark.asyncio
    async def test_an_attached_resolution_cache_reaches_the_self_provisioned_resolver(self) -> None:
        """the second lifecycle seam: what the owner attaches is what the resolver caches in.

        ``ToolServerBootstrap`` builds the pod's two-tier resolution store in its connected
        callback and attaches it here. Without this link the store is built, wired to L2, and
        read by nobody -- the resolver keeps its per-process dict and every replica pays its
        own hub round trip, which is the exact defect the store exists to close.
        """
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="test-pod-resolution-cache",
        )
        server.register(StubTool())

        customer = UUID("06a41d51-a6d5-7824-8000-29ab66754fc0")
        handle = ObjectHandle(
            object_id=UUID("019f1924-1a31-72d3-81b4-855415bd34ba"),
            s3_key="k/e/y",
            mime_type="text/plain",
            size_bytes=7,
        )
        cache = _RecordingResolutionCache(handle)

        async def _hook(client: Any) -> None:
            del client
            server.attach_object_resolution_cache(cache)

        server.add_connected_callback(_hook)

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        resolver = server.object_resolver
        assert resolver is not None
        resolved = await resolver.resolve(handle.object_id, customer_id=customer, identity_token="t")
        assert resolved == handle
        assert cache.lookups == [(customer, handle.object_id)]

    @pytest.mark.asyncio
    async def test_connected_callbacks_run_before_the_pod_is_reachable(self) -> None:
        """``coll-task-07c``: the OWNER's wiring hook runs before subscribe and before registration.

        The ordering is the requirement, not the invocation. ``ToolServerBootstrap`` builds the
        pod's three-tier collection stack in this hook; if it ran after the call subject were bound
        or after the registration manifest were published, a call could arrive at a pod whose own
        collections were still unwired -- and the L2 accessors degrade an unopened bucket to a
        WARNING, so that race would present as a dead cache rather than as an error.
        """
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="test-pod-connected-cb",
        )
        server.register(StubTool())

        order: list[str] = []
        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock(side_effect=lambda **_: order.append("subscribe"))
        mock_nc.publish = AsyncMock(side_effect=lambda **_: order.append("publish"))
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        seen: list[Any] = []

        async def _hook(client: Any) -> None:
            order.append("connected_callback")
            seen.append(client)

        server.add_connected_callback(_hook)

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        assert seen == [mock_nc], "the hook must receive the connection the pod actually opened"
        assert order, "serve() did not reach the wiring phase"
        assert order[0] == "connected_callback", order

    @pytest.mark.asyncio
    async def test_the_self_provisioned_assertion_guard_is_bound_before_the_pod_is_reachable(self) -> None:
        """the pod binds its nonce bucket at start, not at the first call it answers.

        After a broker restart the guard refuses every assertion issued before its bucket's
        creation time plus its reach. Left to the first call, the bucket is created by that call,
        so the call itself is refused as ``proxy assertion nonce replay`` -- the hub's own tool
        pods did exactly that after a restart. The hub never sees this guard, so only the pod can
        bind it.
        """
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="test-pod-guard-bind",
        )
        server.register(StubTool())

        order: list[str] = []

        def _open_bucket(**kwargs: Any) -> AsyncMock:
            order.append(f"kv_bucket:{kwargs['name']}")
            return AsyncMock()

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.kv_bucket = AsyncMock(side_effect=_open_bucket)
        mock_nc.subscribe = AsyncMock(side_effect=lambda **_: order.append("subscribe"))
        mock_nc.publish = AsyncMock(side_effect=lambda **_: order.append("publish"))
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        assert "kv_bucket:proxy_assertion_nonces" in order, order
        assert "subscribe" in order, order
        assert order.index("kv_bucket:proxy_assertion_nonces") < order.index("subscribe"), order

    @pytest.mark.asyncio
    async def test_the_self_provisioned_assertion_guard_binds_and_never_creates(self) -> None:
        """a pod holds no STREAM.CREATE: the hub declares the nonce bucket, the pod binds it.

        ``STREAM.CREATE`` carries ``sources`` in its body, so a pod allowed to create a bucket of its
        own could copy any stream on the bus into it. The guard the server builds itself therefore
        opens bind-only.
        """
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="test-pod-guard-bind-only",
        )
        server.register(StubTool())

        opened: list[dict[str, Any]] = []

        def _open_bucket(**kwargs: Any) -> AsyncMock:
            opened.append(kwargs)
            return AsyncMock()

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.kv_bucket = AsyncMock(side_effect=_open_bucket)
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        nonces = [kwargs for kwargs in opened if kwargs["name"] == "proxy_assertion_nonces"]
        assert nonces, opened
        assert all(kwargs["create_if_missing"] is False for kwargs in nonces), nonces

    @pytest.mark.asyncio
    async def test_an_injected_assertion_guard_is_bound_before_the_pod_is_reachable(self) -> None:
        """a guard the owner supplies is bound by the pod too, before anything is subscribed."""
        guard = FakeReplayGuard()
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="test-pod-injected-guard-bind",
            assertion_replay_guard=guard,
        )
        server.register(StubTool())

        binds_at_subscribe: list[int] = []
        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock(side_effect=lambda **_: binds_at_subscribe.append(guard.binds))
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        assert binds_at_subscribe, "serve() never subscribed"
        assert binds_at_subscribe[0] == 1, binds_at_subscribe

    @pytest.mark.asyncio
    async def test_a_bucket_that_cannot_be_opened_fails_serve_with_nothing_subscribed_or_registered(
        self,
    ) -> None:
        """the pod does not come up without its nonce bucket; it fails where a restart can answer it.

        Catching the failure to keep the pod up would reopen the first-use window and leave every
        proxied call refused, with the registry still routing to a pod that cannot verify one.
        """
        from threetears.nats import KvError

        guard = FakeReplayGuard(bind_error=KvError("proxy_assertion_nonces bucket unavailable"))
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="test-pod-bind-fails",
            assertion_replay_guard=guard,
        )
        server.register(StubTool())

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with (
            patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc),
            pytest.raises(KvError, match="proxy_assertion_nonces"),
        ):
            await asyncio.wait_for(server.serve(), timeout=5.0)

        assert guard.binds == 1
        mock_nc.subscribe.assert_not_awaited()
        mock_nc.publish.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_serve_sends_registration_manifest(self) -> None:
        """serve publishes registration manifest on connect."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            namespace="testns",
            pod_id="test-pod-2",
        )
        tool = StubTool(name="test.stub", version="1.0")
        server.register(tool)

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        # find the registration publish call (kw-only ``subject=Subject(...)``)
        publish_calls = mock_nc.publish.call_args_list
        registration_call = None
        for call in publish_calls:
            subj_arg = call.kwargs.get("subject")
            subject_path = subj_arg.path if subj_arg is not None else ""
            if "tools.register" in subject_path:
                registration_call = call
                break

        assert registration_call is not None
        subject_arg = registration_call.kwargs["subject"]
        assert subject_arg.path == "testns.tools.register"
        message = registration_call.kwargs["message"]
        payload = json.loads(message.model_dump_json())
        assert payload["pod_id"] == "test-pod-2"
        assert len(payload["tools"]) == 1
        assert payload["tools"][0]["name"] == "test.stub"
        assert payload["tools"][0]["version"] == "1.0"

    @pytest.mark.asyncio
    async def test_serve_self_provisions_jwks_provider(self) -> None:
        """with no injected provider, serve self-provisions a Hub-JWKS provider (enforce-only).

        observable proof (no private access): the self-provisioned provider fetches the Hub JWKS
        over this pod's own connection during serve.
        """
        server = ToolServer(
            nats_url="nats://localhost:9999",
            namespace="testns",
            pod_id="test-pod-jwks",
        )
        server.register(StubTool(name="test.stub", version="1.0"))

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        fetched_jwks = any(
            getattr(call.kwargs.get("subject"), "path", "").endswith(".hub.jwks")
            for call in mock_nc.request_raw.await_args_list
        )
        assert fetched_jwks, "serve must self-provision a provider that fetches the Hub JWKS"

    @pytest.mark.asyncio
    async def test_serve_subscribes_to_call_subject(self) -> None:
        """serve subscribes to tool call subject with pod_id."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            namespace="testns",
            pod_id="test-pod-3",
        )
        tool = StubTool()
        server.register(tool)

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        subscribe_calls = mock_nc.subscribe.call_args_list
        subject_paths = [c.kwargs["subject"].path for c in subscribe_calls]
        assert "testns.tools.internal.test-pod-3" in subject_paths


class TestToolServerCallGroupMembership:
    """hold_calls / open_calls / leave_calls: whether NATS routes calls to this replica."""

    @staticmethod
    def _mock_nc() -> AsyncMock:
        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock(side_effect=lambda **kwargs: MagicMock(name=kwargs["subject"].path))
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock(return_value=True)
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))
        return mock_nc

    @staticmethod
    def _call_subscribes(mock_nc: AsyncMock) -> int:
        return sum(
            1 for c in mock_nc.subscribe.call_args_list if c.kwargs["subject"].path.startswith("testns.tools.internal.")
        )

    @staticmethod
    async def _stop(server: ToolServer, serve_task: asyncio.Task[None]) -> None:
        await server.shutdown()
        await asyncio.wait_for(serve_task, timeout=1.0)

    async def test_an_unheld_server_joins_before_it_registers(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            assert server.serving_calls is True
            assert self._call_subscribes(mock_nc) == 1
            await self._stop(server, serve_task)
        assert server.serving_calls is False
        mock_nc.drain.assert_awaited_once()

    async def test_a_held_server_registers_but_joins_only_once_opened(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls()
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            await asyncio.sleep(0.05)
            assert server.is_ready is True, "a held server still registers and binds its probe subject"
            assert server.serving_calls is False
            assert self._call_subscribes(mock_nc) == 0
            server.open_calls()
            await asyncio.sleep(0.05)
            assert server.serving_calls is True
            assert self._call_subscribes(mock_nc) == 1
            await self._stop(server, serve_task)

    async def test_calls_opened_before_serve_join_at_once(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls()
        server.open_calls()
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            await asyncio.sleep(0.05)
            assert server.serving_calls is True
            await self._stop(server, serve_task)

    async def test_a_server_that_left_never_joins(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls()
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            assert await server.leave_calls() is True
            server.open_calls()
            await asyncio.sleep(0.05)
            assert server.serving_calls is False
            assert self._call_subscribes(mock_nc) == 0
            mock_nc.drain.assert_not_awaited()
            await self._stop(server, serve_task)

    async def test_leaving_drains_the_call_subscription_then_waits_for_the_replies_owed(self) -> None:
        """the answering of routed calls itself is proven against real NATS in the integration suite."""
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            with patch.object(server, "await_sync_replies", AsyncMock(return_value=False)) as owed:
                assert await server.leave_calls(timeout=3.0) is False, "a reply still owed past the bound is said"
            assert mock_nc.drain.await_args.kwargs["timeout"] == 3.0
            assert owed.await_args is not None, "the replies still owed were awaited"
            assert 0.0 <= owed.await_args.kwargs["timeout"] <= 3.0, "one bound covers the drain and the replies"
            await self._stop(server, serve_task)

    async def test_a_held_server_that_cannot_join_tries_again(self) -> None:
        from threetears.nats.errors import SubscribeError  # noqa: PLC0415

        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls()
        mock_nc = self._mock_nc()
        failures = [SubscribeError("the server refused the subscription")]

        def subscribe(**kwargs: Any) -> MagicMock:
            if kwargs["subject"].path.startswith("testns.tools.internal.") and failures:
                raise failures.pop()
            return MagicMock()

        mock_nc.subscribe = AsyncMock(side_effect=subscribe)
        with (
            patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc),
            patch("threetears.agent.tools.server.JOIN_CALLS_RETRY_SECONDS", 0.01),
        ):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            server.open_calls()
            await asyncio.sleep(0.1)
            assert server.serving_calls is True, "one refused subscribe does not keep the replica out for good"
            await self._stop(server, serve_task)

    @staticmethod
    def _held_subscribes(mock_nc: AsyncMock) -> list[Any]:
        return [c for c in mock_nc.subscribe.call_args_list if str(c.kwargs.get("queue", "")).endswith(".held")]

    async def test_a_held_server_answers_its_control_tools_in_a_group_of_their_own_once_asked(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls(answering=["test.stub"])
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            await asyncio.sleep(0.05)
            assert self._held_subscribes(mock_nc) == [], "nothing is answered before the owner says it can be"
            server.answer_while_held()
            await asyncio.sleep(0.05)
            held = self._held_subscribes(mock_nc)
            assert len(held) == 1 and held[0].kwargs["queue"] == "testns.tools.internal.calls-pod.held"
            assert held[0].kwargs["subject"].path == "testns.tools.internal.calls-pod"
            assert server.serving_calls is False, "the readiness check stays not ready: readers' calls are held"
            server.open_calls()
            await asyncio.sleep(0.05)
            assert server.serving_calls is True
            # the held group drained once the call group took every call
            assert mock_nc.drain.await_count == 1
            await self._stop(server, serve_task)

    async def test_both_call_subscriptions_take_calls_concurrently_and_the_bound_is_configurable(self) -> None:
        """the call group and the held group each take up to ``max_calls_in_flight`` calls at once: a serial
        subscription held every call behind a slow one (cobalt prod, 2026-10-31)."""
        for configured, expected in ((None, CALLS_IN_FLIGHT), (5, 5)):
            kwargs: dict[str, Any] = {} if configured is None else {"max_calls_in_flight": configured}
            server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod", **kwargs)
            server.register(StubTool())
            server.hold_calls(answering=["test.stub"])
            mock_nc = self._mock_nc()
            with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
                serve_task = asyncio.create_task(server.serve())
                await server.wait_ready(timeout=1.0)
                server.answer_while_held()
                await asyncio.sleep(0.05)
                server.open_calls()
                await asyncio.sleep(0.05)
                calls = [
                    c
                    for c in mock_nc.subscribe.call_args_list
                    if c.kwargs["subject"].path == "testns.tools.internal.calls-pod"
                ]
                assert len(calls) == 2, calls
                assert [c.kwargs["max_in_flight"] for c in calls] == [expected, expected]
                await self._stop(server, serve_task)

    def test_max_calls_in_flight_below_one_is_refused(self) -> None:
        with pytest.raises(ValueError, match="max_calls_in_flight"):
            ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod", max_calls_in_flight=0)

    async def test_a_held_server_asked_to_answer_after_its_calls_opened_does_not(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls(answering=["test.stub"])
        server.open_calls()
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            await asyncio.sleep(0.05)
            server.answer_while_held()
            await asyncio.sleep(0.05)
            assert self._held_subscribes(mock_nc) == [] and server.serving_calls is True
            await self._stop(server, serve_task)

    async def test_a_held_subscribe_still_in_flight_when_the_replica_leaves_is_drained(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls(answering=["test.stub"])
        mock_nc = self._mock_nc()
        release = asyncio.Event()
        late = MagicMock(name="late-held-subscription")

        async def subscribe(**kwargs: Any) -> MagicMock:
            if str(kwargs.get("queue", "")).endswith(".held"):
                await release.wait()
                return late
            return MagicMock(name=kwargs["subject"].path)

        mock_nc.subscribe = AsyncMock(side_effect=subscribe)
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            server.answer_while_held()
            await asyncio.sleep(0.05)
            assert await server.leave_calls(timeout=1.0) is True
            release.set()
            await asyncio.sleep(0.05)
            drained = [c.args[0] if c.args else c.kwargs.get("subscription") for c in mock_nc.drain.await_args_list]
            assert late in drained, "a subscription that landed after the replica left would be routed calls"
            assert server.serving_calls is False
            await self._stop(server, serve_task)

    async def test_a_held_server_that_left_the_control_calls_leaves_the_held_group_and_never_rejoins(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        server.hold_calls(answering=["test.stub"])
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            server.answer_while_held()
            await asyncio.sleep(0.05)
            assert len(self._held_subscribes(mock_nc)) == 1
            assert await server.leave_control_calls(timeout=1.0) is True
            assert mock_nc.drain.await_count == 1, "the held group was not left"
            server.answer_while_held()
            await asyncio.sleep(0.05)
            assert len(self._held_subscribes(mock_nc)) == 1, "the held group was joined again"
            server.open_calls()
            await asyncio.sleep(0.05)
            assert server.serving_calls is True, "the readers' calls still open"
            await self._stop(server, serve_task)

    async def test_hold_calls_after_serve_is_refused(self) -> None:
        server = ToolServer(nats_url="nats://localhost:9999", namespace="testns", pod_id="calls-pod")
        server.register(StubTool())
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await server.wait_ready(timeout=1.0)
            with pytest.raises(RuntimeError, match="before serve"):
                server.hold_calls()
            await self._stop(server, serve_task)


# -- handle_call tests --


class TestToolServerHandleCall:
    """tests for ToolServer.handle_call method."""

    @pytest.mark.asyncio
    async def test_handle_call_routes_to_correct_tool(self) -> None:
        """handle_call dispatches to tool matching name@version.

        correlation_id rides on ``context.correlation_id`` (UUID) per
        context-task-01; the server echoes the whole
        :class:`CallContext` back on :class:`CallResponse.context` so
        the response shape matches the request.
        """
        server, rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=_pod_jwks_provider,
            assertion_replay_guard=FakeReplayGuard(),
        )
        tool = StubTool(name="test.stub", version="1.0")
        server.register(tool)

        correlation_id = uuid4()
        msg = _make_nats_msg(
            _signed_call_payload(
                pod_id="test-pod",
                tool_name="test.stub",
                tool_version="1.0",
                arguments={"key": "value"},
                correlation_id=str(correlation_id),
            )
        )

        await server.handle_call(msg)

        assert len(rec.replies) == 1
        reply_subject, response = rec.last_reply
        assert reply_subject == "_INBOX.test"
        response_data = json.loads(response.model_dump_json())
        assert response_data["success"] is True
        assert "correlation_id" not in response_data
        assert response_data["context"]["correlation_id"] == str(correlation_id)
        content = json.loads(response_data["content"])
        assert content == {"key": "value"}

    @pytest.mark.asyncio
    async def test_handle_call_returns_tool_result_on_success(self) -> None:
        """handle_call returns serialized ToolResult with success=True."""
        server, rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=_pod_jwks_provider,
            assertion_replay_guard=FakeReplayGuard(),
        )
        tool = StubTool(name="test.stub", version="1.0")
        server.register(tool)

        msg = _make_nats_msg(_signed_call_payload(pod_id="test-pod", tool_name="test.stub", tool_version="1.0"))

        await server.handle_call(msg)

        response_data = json.loads(rec.last_reply[1].model_dump_json())
        assert response_data["success"] is True
        assert response_data["error"] is None

    @pytest.mark.asyncio
    async def test_handle_call_returns_error_on_unknown_tool(self) -> None:
        """handle_call returns error response for unregistered tool."""
        server, rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=_pod_jwks_provider,
            assertion_replay_guard=FakeReplayGuard(),
        )

        correlation_id = uuid4()
        msg = _make_nats_msg(
            _signed_call_payload(
                pod_id="test-pod",
                tool_name="nonexistent.tool",
                tool_version="1.0",
                correlation_id=str(correlation_id),
            )
        )

        await server.handle_call(msg)

        response_data = json.loads(rec.last_reply[1].model_dump_json())
        assert response_data["success"] is False
        assert "nonexistent.tool@1.0" in response_data["error"]
        assert response_data["context"]["correlation_id"] == str(correlation_id)

    @pytest.mark.asyncio
    async def test_handle_call_returns_error_on_execution_failure(self) -> None:
        """handle_call returns error response when tool raises exception."""
        server, rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=_pod_jwks_provider,
            assertion_replay_guard=FakeReplayGuard(),
        )
        tool = FailingTool()
        server.register(tool)

        correlation_id = uuid4()
        msg = _make_nats_msg(
            _signed_call_payload(
                pod_id="test-pod",
                tool_name="test.failing",
                tool_version="1.0",
                correlation_id=str(correlation_id),
            )
        )

        await server.handle_call(msg)

        response_data = json.loads(rec.last_reply[1].model_dump_json())
        assert response_data["success"] is False
        assert "intentional failure" in response_data["error"]
        assert response_data["context"]["correlation_id"] == str(correlation_id)

    @pytest.mark.asyncio
    async def test_handle_call_returns_error_on_malformed_request(self) -> None:
        """handle_call returns error response for invalid JSON payload."""
        server, rec = _recording_tool_server()

        msg = IncomingMessage(
            data=b"not valid json",
            reply_subject="_INBOX.test",
            subject="3tears.tools.internal.test-pod",
        )

        await server.handle_call(msg)

        assert len(rec.replies) == 1
        response_data = json.loads(rec.last_reply[1].model_dump_json())
        assert response_data["success"] is False
        assert response_data["error"] is not None


# -- heartbeat tests --


class TestToolServerHeartbeat:
    """tests for ToolServer heartbeat loop."""

    @pytest.mark.asyncio
    async def test_heartbeat_published_at_interval(self) -> None:
        """heartbeat publishes to correct subject with pod_id and tools_count."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            namespace="testns",
            pod_id="hb-pod",
            heartbeat_interval=0.05,
        )
        tool = StubTool()
        server.register(tool)

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        # Healthy NATS: the heartbeat loop's liveness supervisor os._exit(1)s the
        # PROCESS after a sustained-unhealthy streak, and ToolServer.is_healthy is
        # `not is_closed and is_healthy`. A bare AsyncMock leaves both truthy ->
        # is_closed truthy -> unhealthy -> the supervisor kills the test process
        # (exit 1, no traceback). This test runs the loop long enough to hit the
        # threshold, so pin the client healthy (the publish path it exercises).
        mock_nc.is_closed = False
        mock_nc.is_healthy = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            # wait for at least one heartbeat
            await asyncio.sleep(0.15)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        heartbeat_calls = [c for c in mock_nc.publish.call_args_list if "heartbeat" in c.kwargs.get("subject").path]
        assert len(heartbeat_calls) >= 1
        subject_arg = heartbeat_calls[0].kwargs["subject"]
        assert subject_arg.path == "testns.tools.heartbeat.hb-pod"
        message = heartbeat_calls[0].kwargs["message"]
        payload = json.loads(message.model_dump_json())
        assert payload["pod_id"] == "hb-pod"
        assert payload["tools_count"] == 1
        assert "timestamp" in payload


# -- shutdown tests --


class TestToolServerShutdown:
    """tests for ToolServer.shutdown method."""

    @pytest.mark.asyncio
    async def test_shutdown_stops_heartbeat_and_drains_nats(self) -> None:
        """shutdown cancels heartbeat task and drains NATS connection."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="shutdown-pod",
            heartbeat_interval=0.05,
        )
        tool = StubTool()
        server.register(tool)

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        # healthy connection so the heartbeat-loop liveness supervisor does not trip its os._exit
        # crash-recycle during this short-interval test (bare AsyncMock leaves is_closed truthy).
        mock_nc.is_closed = False
        mock_nc.is_healthy = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            assert server.is_running is True
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        assert server.is_running is False
        # the wrapper exposes a single ``shutdown()`` that internally
        # drains + closes the underlying nats-py connection.
        mock_nc.shutdown.assert_called_once()


# -- wire format model tests --


class TestWireFormatModels:
    """tests for Pydantic wire format models."""

    def test_call_request_serialization(self) -> None:
        """CallRequest serializes to JSON with required fields.

        correlation_id is no longer a flat field on :class:`CallRequest`;
        it rides on :class:`CallContext.correlation_id` since
        context-task-01.
        """
        from threetears.agent.tools.context_envelope import CallContext

        correlation_id = uuid4()
        req = CallRequest(
            tool_name="test.stub",
            tool_version="1.0",
            arguments={"key": "value"},
            context=CallContext(correlation_id=correlation_id),
        )
        data = json.loads(req.model_dump_json())
        assert data["tool_name"] == "test.stub"
        assert data["tool_version"] == "1.0"
        assert data["arguments"] == {"key": "value"}
        assert "correlation_id" not in data
        assert data["context"]["correlation_id"] == str(correlation_id)

    def test_call_response_serialization(self) -> None:
        """CallResponse serializes to JSON with all fields.

        correlation_id is no longer a flat field on :class:`CallResponse`;
        it rides on :class:`CallContext.correlation_id` since
        context-task-01 unified request + response identity on a single
        :class:`CallContext` shape.
        """
        from threetears.agent.tools.context_envelope import CallContext

        correlation_id = uuid4()
        resp = CallResponse(
            success=True,
            content="result text",
            metadata=None,
            error=None,
            context=CallContext(correlation_id=correlation_id),
        )
        data = json.loads(resp.model_dump_json())
        assert data["success"] is True
        assert data["content"] == "result text"
        assert data["metadata"] is None
        assert data["error"] is None
        assert "correlation_id" not in data
        assert data["context"]["correlation_id"] == str(correlation_id)

    def test_registration_manifest_serialization(self) -> None:
        """RegistrationManifest serializes with pod_id and tools list."""
        manifest = RegistrationManifest(
            pod_id="pod-abc",
            tools=[
                ToolManifestEntry(
                    name="test.stub",
                    version="1.0",
                    description="test tool",
                    input_schema={"type": "object"},
                ),
            ],
        )
        data = json.loads(manifest.model_dump_json())
        assert data["pod_id"] == "pod-abc"
        assert len(data["tools"]) == 1
        assert data["tools"][0]["name"] == "test.stub"

    def test_heartbeat_message_serialization(self) -> None:
        """HeartbeatMessage serializes with pod_id, timestamp, and tools_count."""
        hb = HeartbeatMessage(
            pod_id="pod-xyz",
            timestamp="2026-01-01T00:00:00+00:00",
            tools_count=3,
        )
        data = json.loads(hb.model_dump_json())
        assert data["pod_id"] == "pod-xyz"
        assert data["tools_count"] == 3
        assert data["timestamp"] == "2026-01-01T00:00:00+00:00"


# -- probe and wait_until_ready tests --


class TestToolServerProbe:
    """tests for reachability probe handling and wait_until_ready."""

    @pytest.mark.asyncio
    async def test_serve_subscribes_to_probe_subject(self) -> None:
        """serve subscribes to {namespace}.tools.probe.{pod_id} before publishing registration."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            namespace="testns",
            pod_id="probe-pod-1",
        )
        tool = StubTool()
        server.register(tool)

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        subscribe_calls = mock_nc.subscribe.call_args_list
        subject_paths = [c.kwargs["subject"].path for c in subscribe_calls]
        assert "testns.tools.probe.probe-pod-1" in subject_paths

    @pytest.mark.asyncio
    async def test_serve_subscribes_before_publishing_registration(self) -> None:
        """probe and call subscriptions must be active before registration publish."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            namespace="testns",
            pod_id="order-pod",
        )
        tool = StubTool()
        server.register(tool)

        order: list[str] = []

        async def record_subscribe(*args: Any, **kwargs: Any) -> AsyncMock:
            """capture subscribe call order (kw-only ``subject=Subject(...)``)."""
            subject_arg = kwargs.get("subject")
            path = subject_arg.path if subject_arg is not None else ""
            order.append(f"subscribe:{path}")
            return AsyncMock()

        async def record_publish(*args: Any, **kwargs: Any) -> None:
            """capture publish call order (kw-only ``subject=Subject(...)``)."""
            subject_arg = kwargs.get("subject")
            path = subject_arg.path if subject_arg is not None else ""
            order.append(f"publish:{path}")

        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock(side_effect=record_subscribe)
        mock_nc.publish = AsyncMock(side_effect=record_publish)
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        # serve() now always self-provisions a Hub-JWKS provider (enforce-only); give the mock a
        # JWKS reply so the best-effort initial fetch parses instead of choking on a bare mock.
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        # find first registration publish index and ensure probe subscribe precedes it
        first_register_idx = next(
            (i for i, evt in enumerate(order) if "publish:testns.tools.register" in evt),
            -1,
        )
        assert first_register_idx > 0, "registration publish must happen after subscriptions"
        assert any(evt == "subscribe:testns.tools.probe.order-pod" for evt in order[:first_register_idx]), (
            "probe subscription must be established before registration publish"
        )

    @pytest.mark.asyncio
    async def test_handle_probe_responds_with_ack(self) -> None:
        """handle_probe replies with ProbeAck carrying pod_id and ready=True."""
        server, rec = _recording_tool_server(pod_id="ack-pod")

        msg = IncomingMessage(
            data=b'{"pod_id": "ack-pod"}',
            reply_subject="_INBOX.probe",
            subject="3tears.tools.probe.ack-pod",
        )

        await server.handle_probe(msg)

        assert len(rec.replies) == 1
        reply_subject, response = rec.last_reply
        assert reply_subject == "_INBOX.probe"
        payload = json.loads(response.model_dump_json())
        assert payload["pod_id"] == "ack-pod"
        assert payload["ready"] is True

    @pytest.mark.asyncio
    async def test_handle_probe_does_not_mutate_server_state(self) -> None:
        """handle_probe is a pure responder -- readiness is driven by discovery."""
        server, rec = _recording_tool_server(pod_id="ready-pod")

        msg = IncomingMessage(
            data=b'{"pod_id": "ready-pod"}',
            reply_subject="_INBOX.probe",
            subject="3tears.tools.probe.ready-pod",
        )

        await server.handle_probe(msg)

        # probe handler only responds; it must not flip the serve()-caller
        # ready signal. readiness from the caller's perspective is
        # established by serve() finishing subscription (observable via
        # ``wait_ready`` / ``is_running``) and by polling the registry's
        # discovery subject (see wait_until_ready). we assert here that
        # a bare handle_probe call (no serve() yet) has not caused
        # wait_ready to unblock -- the quickest observable check is that
        # ``wait_ready`` still times out.
        assert len(rec.replies) == 1
        assert server.is_running is False
        with pytest.raises(asyncio.TimeoutError):
            await server.wait_ready(timeout=0.01)

    @pytest.mark.asyncio
    async def test_wait_until_ready_unblocks_when_discovery_reports_available(self) -> None:
        """wait_until_ready returns True once discovery reports this pod's OWN copy of every tool available."""
        from threetears.agent.tools.base_tool import MCPToolDefinition, TearsTool

        class _FakeTool(TearsTool):
            """minimal TearsTool fake for readiness polling tests."""

            def mcp_name(self) -> str:
                """return name."""
                return "test.probe"

            def mcp_version(self) -> str:
                """return version."""
                return "1.0.0"

            def mcp_schema(self) -> MCPToolDefinition:
                """return a trivial manifest entry."""
                return MCPToolDefinition(
                    name="test.probe",
                    version="1.0.0",
                    description="probe fake",
                    input_schema={"type": "object", "properties": {}},
                )

            async def execute(self, **_kwargs: Any) -> ToolResult:
                """no-op execution path."""
                return ToolResult(success=True, content="")

        from threetears.agent.tools.server import (
            DiscoveryProbeResponse,
            DiscoveryProbeResultEntry,
        )

        discovery_response = DiscoveryProbeResponse(
            agent_id="wait-pod",
            tools=[
                DiscoveryProbeResultEntry(
                    name="test.probe", version="1.0.0", status="available", requester_copy_status="available"
                ),
            ],
        )

        from threetears.nats import set_default_namespace

        set_default_namespace("testns")
        nc = MagicMock()
        nc.request = AsyncMock(return_value=discovery_response)
        server = ToolServer(
            nats_client=nc,
            pod_id="wait-pod",
        )
        server.register(_FakeTool())

        ready = await server.wait_until_ready(timeout=1.0)
        assert ready is True
        nc.request.assert_called()

    @pytest.mark.asyncio
    async def test_wait_until_ready_returns_false_on_timeout(self) -> None:
        """wait_until_ready returns False when discovery never reports available."""
        from threetears.agent.tools.base_tool import MCPToolDefinition, TearsTool

        class _FakeTool(TearsTool):
            """minimal TearsTool fake that stays unavailable."""

            def mcp_name(self) -> str:
                """return name."""
                return "test.slow"

            def mcp_version(self) -> str:
                """return version."""
                return "1.0.0"

            def mcp_schema(self) -> MCPToolDefinition:
                """return a trivial manifest entry."""
                return MCPToolDefinition(
                    name="test.slow",
                    version="1.0.0",
                    description="slow fake",
                    input_schema={"type": "object", "properties": {}},
                )

            async def execute(self, **_kwargs: Any) -> ToolResult:
                """no-op execution path."""
                return ToolResult(success=True, content="")

        from threetears.agent.tools.server import (
            DiscoveryProbeResponse,
            DiscoveryProbeResultEntry,
        )

        discovery_response = DiscoveryProbeResponse(
            agent_id="slow-pod",
            tools=[
                DiscoveryProbeResultEntry(name="test.slow", version="1.0.0", status="unavailable"),
            ],
        )

        nc = MagicMock()
        nc.request = AsyncMock(return_value=discovery_response)
        server = ToolServer(
            nats_client=nc,
            pod_id="slow-pod",
        )
        server.register(_FakeTool())

        ready = await server.wait_until_ready(timeout=0.05)
        assert ready is False

    @pytest.mark.asyncio
    async def test_wait_until_ready_polls_through_a_failed_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """a poll the bus could not answer, or whose reply did not decode, is tried again."""
        from threetears.agent.tools.server import DiscoveryProbeResponse, DiscoveryProbeResultEntry
        from threetears.nats import RequestError, RequestTimeoutError

        monkeypatch.setenv("THREETEARS_TOOLSERVER_READY_POLL_INTERVAL", "0.001")
        available = DiscoveryProbeResponse(
            agent_id="flaky-pod",
            tools=[
                DiscoveryProbeResultEntry(
                    name="test.stub", version="1.0", status="available", requester_copy_status="available"
                ),
            ],
        )
        nc = MagicMock()
        nc.request = AsyncMock(
            side_effect=[RequestTimeoutError("no reply"), RequestError("response decode failed"), available]
        )
        server = ToolServer(nats_client=nc, pod_id="flaky-pod")
        server.register(StubTool())

        assert await server.wait_until_ready(timeout=5.0) is True
        assert nc.request.await_count == 3

    @pytest.mark.asyncio
    async def test_wait_until_ready_propagates_a_bug_rather_than_polling_through_it(self) -> None:
        """it used to be contained on every poll, so a bug read as a registry that never answered."""
        nc = MagicMock()
        nc.request = AsyncMock(side_effect=TypeError("a bug in the poll"))
        server = ToolServer(nats_client=nc, pod_id="buggy-pod")
        server.register(StubTool())

        with pytest.raises(TypeError, match="a bug in the poll"):
            await server.wait_until_ready(timeout=5.0)


# -- public-surface promotions for hub cross-class collaboration --


class TestToolsCountProperty:
    """``tools_count`` exposes ``len(self._tools)`` as a public read."""

    def test_tools_count_zero_on_fresh_server(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        assert server.tools_count == 0

    def test_tools_count_reflects_registrations(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        server.register(StubTool(name="a", version="1.0"))
        server.register(StubTool(name="b", version="1.0"))
        assert server.tools_count == 2

    def test_tools_count_decreases_on_unregister(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        server.register(StubTool(name="a", version="1.0"))
        server.register(StubTool(name="b", version="1.0"))
        server.unregister("a")
        assert server.tools_count == 1


class TestToolNamesProperty:
    """``tool_names`` returns an immutable snapshot of registration keys."""

    def test_tool_names_empty_on_fresh_server(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        assert server.tool_names == ()

    def test_tool_names_contains_registered_keys(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        server.register(StubTool(name="a", version="1.0"))
        server.register(StubTool(name="b", version="2.0"))
        names = server.tool_names
        assert set(names) == {"a@1.0", "b@2.0"}

    def test_tool_names_returns_tuple_not_dict_keys(self) -> None:
        """snapshot is a tuple so callers cannot mutate server state."""
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        server.register(StubTool(name="a", version="1.0"))
        names = server.tool_names
        assert isinstance(names, tuple)
        # tuples have no ``add``/``pop``; this assertion pins the contract
        # against a regression that returned ``self._tools.keys()``.
        assert not hasattr(names, "pop")

    def test_tool_names_snapshot_is_stable_across_mutations(self) -> None:
        """snapshot reflects state at call time; later mutations do not echo."""
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        server.register(StubTool(name="a", version="1.0"))
        snapshot = server.tool_names
        server.register(StubTool(name="b", version="1.0"))
        assert snapshot == ("a@1.0",)


class TestIsConnectedProperty:
    """``is_connected`` reflects whether NATS client is live."""

    def test_is_connected_false_before_serve(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        assert server.is_connected is False

    def test_is_connected_true_when_nc_set(self) -> None:
        server = ToolServer(
            nats_client=MagicMock(),
        )
        assert server.is_connected is True


class TestPublishRegistrationPublicMethod:
    """``publish_registration`` is the public name for the manifest publish."""

    @pytest.mark.asyncio
    async def test_publish_registration_raises_when_not_connected(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        with pytest.raises(RuntimeError, match="publish_registration"):
            await server.publish_registration()

    @pytest.mark.asyncio
    async def test_publish_registration_publishes_on_configured_subject(self) -> None:
        from threetears.nats import set_default_namespace

        set_default_namespace("testns")
        nc = AsyncMock()
        server = ToolServer(
            nats_client=nc,
            namespace="testns",
            pod_id="pod-7",
        )
        server.register(StubTool(name="alpha", version="1.0"))
        await server.publish_registration()
        nc.publish.assert_awaited_once()
        subject_arg = nc.publish.await_args.kwargs["subject"]
        message = nc.publish.await_args.kwargs["message"]
        assert subject_arg.path == "testns.tools.register"
        parsed = json.loads(message.model_dump_json())
        assert parsed["pod_id"] == "pod-7"
        assert parsed["tools"][0]["name"] == "alpha"


class TestRegisterToolDeregisterTool:
    """``register_tool`` / ``deregister_tool`` are the dynamic-lifecycle
    public methods: mutate the registration set AND publish the updated
    manifest when NATS is connected.
    """

    @pytest.mark.asyncio
    async def test_register_tool_adds_and_publishes(self) -> None:
        nc = AsyncMock()
        server = ToolServer(
            nats_client=nc,
        )
        await server.register_tool(StubTool(name="x", version="1.0"))
        assert server.tools_count == 1
        nc.publish.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_register_tool_skips_publish_when_not_connected(self) -> None:
        # no nats_client injected: pre-serve() registration path
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        await server.register_tool(StubTool(name="x", version="1.0"))
        assert server.tools_count == 1  # tool still registered

    @pytest.mark.asyncio
    async def test_deregister_tool_removes_and_publishes(self) -> None:
        nc = AsyncMock()
        server = ToolServer(
            nats_client=nc,
        )
        server.register(StubTool(name="x", version="1.0"))
        removed = await server.deregister_tool("x")
        assert removed is True
        assert server.tools_count == 0
        nc.publish.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_deregister_tool_returns_false_when_missing(self) -> None:
        nc = AsyncMock()
        server = ToolServer(
            nats_client=nc,
        )
        removed = await server.deregister_tool("never-registered")
        assert removed is False
        nc.publish.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deregister_tool_no_publish_when_not_connected(self) -> None:
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        server.register(StubTool(name="x", version="1.0"))
        removed = await server.deregister_tool("x")
        assert removed is True
        assert server.tools_count == 0


class TestToolServerInjectedNatsClient:
    """``nats_client`` ctor parameter supports shared-connection callers
    (agent bootstrap) without competing with the owner's lifecycle.
    """

    def test_constructor_without_either_raises(self) -> None:
        """omitting both ``nats_url`` and ``nats_client`` is a config error."""
        with pytest.raises(ValueError, match="nats_url or nats_client"):
            ToolServer()

    def test_constructor_with_injected_client_records_non_ownership(
        self,
    ) -> None:
        """supplying ``nats_client`` flips the ownership flag.

        the injected client is already live from the caller's
        perspective, so ``is_connected`` is ``True`` at construction
        time and ``owns_nats_connection`` is ``False`` (shutdown will
        not close it).
        """
        nc = AsyncMock()
        server = ToolServer(
            nats_client=nc,
        )
        assert server.is_connected is True
        assert server.owns_nats_connection is False

    def test_constructor_with_url_records_ownership(self) -> None:
        """supplying only ``nats_url`` means the server owns the connection.

        ``is_connected`` stays ``False`` until :meth:`serve` opens the
        connection; ``owns_nats_connection`` is ``True`` so shutdown
        will drain + close it.
        """
        server = ToolServer(
            nats_url="nats://localhost:4222",
        )
        assert server.is_connected is False
        assert server.owns_nats_connection is True

    @pytest.mark.asyncio
    async def test_serve_skips_connect_when_client_injected(self) -> None:
        """``serve()`` reuses the injected client rather than opening a new one.

        identity of the injected client is observed behaviorally: the
        mock's ``subscribe`` + ``publish`` receive the calls that serve
        would otherwise dispatch to a freshly-opened client, and
        ``nats_connect`` is never awaited.
        """
        nc = AsyncMock()
        # serve() self-provisions a Hub-JWKS provider over the injected client (enforce-only); feed
        # the mock a JWKS reply so the best-effort initial fetch parses.
        nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))
        server = ToolServer(
            nats_client=nc,
            heartbeat_interval=3600.0,
        )
        with patch(
            "threetears.agent.tools.server.nats_connect",
            new=AsyncMock(),
        ) as connect_mock:
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0)
            try:
                await server.wait_ready(timeout=1.0)
            finally:
                await server.shutdown()
                await asyncio.wait_for(serve_task, timeout=1.0)
        connect_mock.assert_not_awaited()
        assert server.is_connected is True
        assert server.owns_nats_connection is False
        nc.subscribe.assert_awaited()

    @pytest.mark.asyncio
    async def test_shutdown_does_not_close_injected_client(self) -> None:
        """caller-owned connection stays open after ``shutdown()``."""
        nc = AsyncMock()
        # serve() self-provisions a Hub-JWKS provider over the injected client (enforce-only); feed
        # the mock a JWKS reply so the best-effort initial fetch parses.
        nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))
        server = ToolServer(
            nats_client=nc,
            heartbeat_interval=3600.0,
        )
        serve_task = asyncio.create_task(server.serve())
        await asyncio.sleep(0)
        await server.wait_ready(timeout=1.0)
        await server.shutdown()
        await asyncio.wait_for(serve_task, timeout=1.0)
        # the wrapper exposes ``shutdown()``, not the legacy
        # ``drain()`` + ``close()`` pair; injected clients must be
        # left open for the owning caller to dispose.
        nc.shutdown.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_shutdown_closes_self_owned_client(self) -> None:
        """server-owned connection is shut down (drain + close) on ``shutdown()``."""
        nc = AsyncMock()
        nc.renew_credential = MagicMock()  # synchronous on the real client
        # serve() self-provisions a Hub-JWKS provider over the opened client (enforce-only); feed
        # the mock a JWKS reply so the best-effort initial fetch parses.
        nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))
        server = ToolServer(
            nats_url="nats://localhost:4222",
            heartbeat_interval=3600.0,
        )
        with patch(
            "threetears.agent.tools.server.nats_connect",
            new=AsyncMock(return_value=nc),
        ):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0)
            await server.wait_ready(timeout=1.0)
            await server.shutdown()
            await asyncio.wait_for(serve_task, timeout=1.0)
        # the wrapper's ``shutdown()`` internally drains + closes the
        # underlying nats-py connection.
        nc.shutdown.assert_awaited_once()


class TestToolServerIdentityVerification:
    """v0.13.9 enforce-only: the pod re-verifies the Hub identity token (defense in depth).

    closes the direct-internal-subject bypass -- a publisher straight to the pod without a valid
    Hub-signed token (or one that forged a different identity onto a captured token) is rejected.
    verification is UNCONDITIONAL; there is no off/warn path. the pod ALSO verifies the proxy's
    body-bound assertion on every call (its own class below), so the cases that assert the tool
    RAN carry a valid assertion too; the identity-gate REJECTION cases short-circuit at the
    identity gate (the first gate) and need none.
    """

    @staticmethod
    def _hub_and_proxy() -> tuple[Any, Any, dict[str, Any]]:
        """a Hub identity keypair + a proxy-assertion signer + the COMBINED JWKS the pod verifies
        BOTH the identity token and the proxy assertion against (one ``jwks_provider`` feeds both
        gates, so the document carries both public keys under distinct kids)."""
        import base64

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from pydantic import SecretStr

        priv, pub = generate_signing_keypair()
        seed = base64.urlsafe_b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode("ascii")
        signer = ProxyAssertionSigner.from_secret(SecretStr(seed))
        combined = {"keys": [*build_jwks({"kid-1": pub})["keys"], *signer.public_jwks()["keys"]]}
        return priv, signer, combined

    @staticmethod
    def _token(priv: Any, *, sub: Any, customer_id: Any) -> str:
        now = int(time.time())
        claims = IdentityClaims(
            sub=str(sub),
            customer_id=str(customer_id),
            sid="sid-1",
            pod_id="pod-1",
            iss="hub",
            iat=now,
            exp=now + 600,
        )
        return sign_identity_token(claims, signing_key=priv, kid="kid-1")

    @staticmethod
    def _server(*, jwks_provider: Any) -> tuple[ToolServer, Any]:
        server, rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=jwks_provider,
            assertion_replay_guard=FakeReplayGuard(),
        )
        server.register(StubTool(name="test.stub", version="1.0"))
        return server, rec

    @staticmethod
    def _assertion(signer: ProxyAssertionSigner, *, body_hash: str) -> str:
        return signer.mint(
            pod_id="test-pod",
            agent_id=str(uuid4()),
            customer_id=str(uuid4()),
            body_hash=body_hash,
            nonce=str(uuid4()),
            now=int(time.time()),
        )

    @staticmethod
    def _msg(
        *,
        agent_id: Any = None,
        customer_id: Any = None,
        token: str | None = None,
        assertion: str | None = None,
        correlation_id: str | None = None,
    ) -> IncomingMessage:
        context: dict[str, Any] = {"correlation_id": correlation_id or str(uuid4())}
        if agent_id is not None:
            context["agent_id"] = str(agent_id)
        if customer_id is not None:
            context["customer_id"] = str(customer_id)
        if token is not None:
            context["identity_token"] = token
        envelope: dict[str, Any] = {
            "tool_name": "test.stub",
            "tool_version": "1.0",
            "arguments": {"key": "value"},
            "context": context,
        }
        if assertion is not None:
            envelope["proxy_assertion"] = assertion
        return _make_nats_msg(envelope)

    @classmethod
    def _signed_msg(
        cls,
        priv: Any,
        signer: Any,
        *,
        envelope_agent_id: Any,
        envelope_customer_id: Any,
        token_sub: Any,
        token_customer: Any,
    ) -> IncomingMessage:
        """a full happy-path message: a valid identity token + a valid proxy assertion bound to the
        exact call body, with the ENVELOPE free to claim a different (or absent) identity so the
        re-stamp behaviour is observable through the public dispatch surface."""
        from threetears.core.security import canonical_call_hash

        correlation_id = str(uuid4())
        token = cls._token(priv, sub=token_sub, customer_id=token_customer)
        body_hash = canonical_call_hash("test.stub", {"key": "value"}, correlation_id)
        assertion = cls._assertion(signer, body_hash=body_hash)
        return cls._msg(
            agent_id=envelope_agent_id,
            customer_id=envelope_customer_id,
            token=token,
            assertion=assertion,
            correlation_id=correlation_id,
        )

    @staticmethod
    def _response(rec: Any) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(rec.last_reply[1].model_dump_json())
        return result

    @pytest.mark.asyncio
    async def test_enforce_rejects_missing_token(self) -> None:
        _priv, _signer, jwks = self._hub_and_proxy()
        server, rec = self._server(jwks_provider=lambda: jwks)
        await server.handle_call(self._msg(agent_id=uuid4(), token=None))
        response = self._response(rec)
        assert response["success"] is False
        assert response["error_code"] == IDENTITY_REFUSED
        assert response["error"] == IDENTITY_REFUSED_MESSAGE

    @pytest.mark.asyncio
    async def test_enforce_accepts_valid_matching_token(self) -> None:
        priv, signer, jwks = self._hub_and_proxy()
        agent, cust = uuid4(), uuid4()
        server, rec = self._server(jwks_provider=lambda: jwks)
        await server.handle_call(
            self._signed_msg(
                priv,
                signer,
                envelope_agent_id=agent,
                envelope_customer_id=cust,
                token_sub=agent,
                token_customer=cust,
            )
        )
        response = self._response(rec)
        assert response["success"] is True  # verified -> the tool ran
        # the dispatched call carries the verified identity (here identical to the envelope's claim).
        assert response["context"]["agent_id"] == str(agent)
        assert response["context"]["customer_id"] == str(cust)

    @pytest.mark.asyncio
    async def test_enforce_restamps_a_forged_identity_to_the_token(self) -> None:
        # a captured token re-pointed at a forged agent/customer runs under the TOKEN's true
        # identity -- the forged envelope claim is discarded, not honoured (and not merely rejected).
        priv, signer, jwks = self._hub_and_proxy()
        true_agent, true_cust = uuid4(), uuid4()  # token minted for agent A
        server, rec = self._server(jwks_provider=lambda: jwks)
        await server.handle_call(  # envelope forges agent/customer B
            self._signed_msg(
                priv,
                signer,
                envelope_agent_id=uuid4(),
                envelope_customer_id=uuid4(),
                token_sub=true_agent,
                token_customer=true_cust,
            )
        )
        response = self._response(rec)
        assert response["success"] is True  # verified -> the tool ran under the re-stamped identity
        assert response["context"]["agent_id"] == str(true_agent)  # B was overwritten with A
        assert response["context"]["customer_id"] == str(true_cust)

    @pytest.mark.asyncio
    async def test_enforce_restamps_when_envelope_identity_is_absent(self) -> None:
        # the bypass guard: a valid token presented with NO claimed agent/customer (stripped to
        # skip any comparison) must NOT dispatch under a null identity -- it is re-stamped from the
        # verified token, so the tool runs under the authenticated identity, never an unbound one.
        priv, signer, jwks = self._hub_and_proxy()
        true_agent, true_cust = uuid4(), uuid4()
        server, rec = self._server(jwks_provider=lambda: jwks)
        await server.handle_call(
            self._signed_msg(
                priv,
                signer,
                envelope_agent_id=None,
                envelope_customer_id=None,
                token_sub=true_agent,
                token_customer=true_cust,
            )
        )
        response = self._response(rec)
        assert response["success"] is True
        assert response["context"]["agent_id"] == str(true_agent)  # null -> verified identity
        assert response["context"]["customer_id"] == str(true_cust)

    @pytest.mark.asyncio
    async def test_enforce_rejects_when_jwks_provider_raises(self) -> None:
        # a flaky provider must become a fail-closed rejection at the identity gate, never an
        # escaped exception that hangs the dispatch with no reply.
        priv, _signer, _jwks = self._hub_and_proxy()
        token = self._token(priv, sub=uuid4(), customer_id=uuid4())

        def _boom() -> dict[str, Any]:
            raise RuntimeError("provider down")

        server, rec = self._server(jwks_provider=_boom)
        await server.handle_call(self._msg(agent_id=uuid4(), customer_id=uuid4(), token=token))
        response = self._response(rec)
        assert response["success"] is False
        assert response["error_code"] == IDENTITY_REFUSED
        assert response["error"] == IDENTITY_REFUSED_MESSAGE


class TestToolServerProxyAssertionVerification:
    """v0.13.9 enforce-only: the pod verifies the proxy's body-bound assertion (the pod's PRIMARY
    gate).

    a direct publisher to the internal subject -- without a valid proxy assertion for THIS call
    body -- is rejected. verification is unconditional. because the pod verifies the identity token
    FIRST, every message here also carries a valid token so the ASSERTION gate is the one under
    test (a tokenless message would short-circuit at the identity gate instead).
    """

    @staticmethod
    def _hub_and_proxy() -> tuple[Any, Any, dict[str, Any]]:
        """a Hub identity keypair + a proxy-assertion signer + the COMBINED JWKS the pod verifies
        the identity token AND the proxy assertion against."""
        import base64

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from pydantic import SecretStr

        priv, pub = generate_signing_keypair()
        seed = base64.urlsafe_b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode("ascii")
        signer = ProxyAssertionSigner.from_secret(SecretStr(seed))
        combined = {"keys": [*build_jwks({"kid-1": pub})["keys"], *signer.public_jwks()["keys"]]}
        return priv, signer, combined

    @staticmethod
    def _token(priv: Any) -> str:
        now = int(time.time())
        claims = IdentityClaims(
            sub=str(uuid4()),
            customer_id=str(uuid4()),
            sid="sid-1",
            pod_id="pod-1",
            iss="hub",
            iat=now,
            exp=now + 600,
        )
        return sign_identity_token(claims, signing_key=priv, kid="kid-1")

    @staticmethod
    def _server(jwks: dict[str, Any], *, assertion_replay_guard: Any = None) -> tuple[ToolServer, Any]:
        server, rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=lambda: jwks,
            assertion_replay_guard=assertion_replay_guard if assertion_replay_guard is not None else FakeReplayGuard(),
        )
        server.register(StubTool(name="test.stub", version="1.0"))
        return server, rec

    @staticmethod
    def _msg(*, token: str, assertion: str | None, correlation_id: str) -> IncomingMessage:
        context: dict[str, Any] = {"correlation_id": correlation_id, "identity_token": token}
        envelope: dict[str, Any] = {
            "tool_name": "test.stub",
            "tool_version": "1.0",
            "arguments": {"key": "value"},
            "context": context,
        }
        if assertion is not None:
            envelope["proxy_assertion"] = assertion
        return _make_nats_msg(envelope)

    @staticmethod
    def _response(rec: RecordingNatsClient) -> dict[str, Any]:
        response: dict[str, Any] = json.loads(rec.last_reply[1].model_dump_json())
        return response

    @staticmethod
    def _assertion_for(signer: ProxyAssertionSigner, *, body_hash: str) -> str:
        return signer.mint(
            pod_id="test-pod",
            agent_id=str(uuid4()),
            customer_id=str(uuid4()),
            body_hash=body_hash,
            nonce=str(uuid4()),
            now=int(time.time()),
        )

    @pytest.mark.asyncio
    async def test_enforce_accepts_a_valid_assertion(self) -> None:
        from threetears.core.security import canonical_call_hash

        priv, signer, jwks = self._hub_and_proxy()
        server, rec = self._server(jwks)
        corr = str(uuid4())
        body_hash = canonical_call_hash("test.stub", {"key": "value"}, corr)
        await server.handle_call(
            self._msg(
                token=self._token(priv),
                assertion=self._assertion_for(signer, body_hash=body_hash),
                correlation_id=corr,
            )
        )
        assert self._response(rec)["success"] is True

    @pytest.mark.asyncio
    async def test_enforce_rejects_a_missing_assertion(self) -> None:
        priv, _signer, jwks = self._hub_and_proxy()
        server, rec = self._server(jwks)
        # a valid token clears the identity gate; the absent assertion is what the assertion gate
        # must reject (proving the two gates are both live).
        await server.handle_call(self._msg(token=self._token(priv), assertion=None, correlation_id=str(uuid4())))
        response = self._response(rec)
        assert response["success"] is False
        assert response["error_code"] == TOOL_PROXY_ASSERTION_UNVERIFIED
        assert response["error"] == TOOL_PROXY_ASSERTION_UNVERIFIED_MESSAGE

    @pytest.mark.asyncio
    async def test_enforce_rejects_an_assertion_for_a_different_body(self) -> None:
        priv, signer, jwks = self._hub_and_proxy()
        server, rec = self._server(jwks)
        # an assertion bound to a DIFFERENT body than the actual call -> splice rejected.
        await server.handle_call(
            self._msg(
                token=self._token(priv),
                assertion=self._assertion_for(signer, body_hash="WRONG-BODY"),
                correlation_id=str(uuid4()),
            )
        )
        assert self._response(rec)["success"] is False

    @pytest.mark.asyncio
    async def test_enforce_requires_an_assertion_replay_guard(self) -> None:
        # mirror the registry's required pop replay guard: a pod with NO assertion replay guard must
        # NOT silently skip single-use enforcement -- even a VALID token + VALID assertion is
        # rejected (fail closed). serve() always provisions the guard; this pins the verify-site
        # guard so a regression that drops it surfaces as a rejection, not a silent replay window.
        from threetears.core.security import canonical_call_hash

        priv, signer, jwks = self._hub_and_proxy()
        server, rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=lambda: jwks,
            # NOTE: assertion_replay_guard omitted -> None -> the verify site must fail closed.
        )
        server.register(StubTool(name="test.stub", version="1.0"))
        corr = str(uuid4())
        body_hash = canonical_call_hash("test.stub", {"key": "value"}, corr)
        await server.handle_call(
            self._msg(
                token=self._token(priv),
                assertion=self._assertion_for(signer, body_hash=body_hash),
                correlation_id=corr,
            )
        )
        response = self._response(rec)
        # the call is rejected at the proxy-assertion gate (the missing guard makes it fail closed);
        # the wire error is the gate's one code and message; which check refused stays in the log.
        assert response["success"] is False
        assert response["error_code"] == TOOL_PROXY_ASSERTION_UNVERIFIED
        assert response["error"] == TOOL_PROXY_ASSERTION_UNVERIFIED_MESSAGE


class _PodRekeyingProvider:
    """models a tool-pod JWKS cache that is STALE for the Hub identity key until ONE reactive refresh
    brings it current (a Hub re-key the cache had not caught up to). counts reactive refreshes so a
    test can assert "exactly one, never a stampede"."""

    def __init__(self, *, stale: dict[str, Any], fresh: dict[str, Any]) -> None:
        self._jwks = stale
        self._fresh = fresh
        self.refresh_calls = 0

    def __call__(self) -> dict[str, Any]:
        return self._jwks

    async def refresh_now(self) -> bool:
        self.refresh_calls += 1
        self._jwks = self._fresh
        return True


def _pod_jwks_without_hub_kid() -> dict[str, Any]:
    """the combined pod JWKS with the Hub identity key (kid-1) REMOVED.

    leaves the proxy-assertion signer key(s) intact, so the proxy-assertion gate still verifies; only
    the Hub identity-token gate sees a kid-miss -- exactly the stale-after-re-key shape B5 self-heals.
    """
    fresh = _pod_jwks_provider()
    return {"keys": [k for k in fresh["keys"] if k.get("kid") != "kid-1"]}


class TestToolServerJwksWarmedReadiness:
    """B5: ``jwks_warmed`` is the readiness signal the tool-pod gates its k8s readiness on -- it must
    report NOT-READY until the JWKS provider can actually verify a token."""

    def test_not_warmed_before_serve_provisions_a_provider(self) -> None:
        # no provider yet (serve() self-provisions it) -> the pod must report NOT-READY.
        server = ToolServer(
            nats_url="nats://localhost:9999",
        )
        assert server.jwks_warmed is False

    def test_reflects_an_injected_providers_warmth(self) -> None:
        class _Provider:
            def __init__(self) -> None:
                self.is_warmed = False

            def __call__(self) -> dict[str, Any]:
                return {"keys": []}

        provider = _Provider()
        server = ToolServer(nats_url="nats://localhost:9999", jwks_provider=provider)
        assert server.jwks_warmed is False  # unwarmed cache -> NOT-READY
        provider.is_warmed = True
        assert server.jwks_warmed is True  # first successful fetch -> READY

    def test_static_injected_provider_with_no_warmth_signal_is_ready(self) -> None:
        # a static JWKS callable (tests) has no warm-up phase: it returns keys synchronously, so the
        # readiness gate treats it as ready rather than wedging NOT-READY forever.
        server = ToolServer(nats_url="nats://localhost:9999", jwks_provider=_pod_jwks_provider)
        assert server.jwks_warmed is True


class TestToolServerReactiveJwksRefresh:
    """B5: pod-side reactive self-heal mirrors the proxy -- a kid-not-in-cache miss triggers exactly
    ONE reactive refresh + re-verify; an expired token does NOT trigger a refresh."""

    def _server(self, provider: Any) -> tuple[ToolServer, RecordingNatsClient]:
        return _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=provider,
            jwks_refresh=provider.refresh_now,
            assertion_replay_guard=FakeReplayGuard(),
        )

    @pytest.mark.asyncio
    async def test_kid_miss_triggers_one_reactive_refresh_then_dispatches(self) -> None:
        # the cache lacks the Hub identity key after a re-key; the FIRST reactive refresh brings it,
        # so a valid call self-heals and dispatches rather than being rejected for a steady interval.
        provider = _PodRekeyingProvider(stale=_pod_jwks_without_hub_kid(), fresh=_pod_jwks_provider())
        server, rec = self._server(provider)
        server.register(StubTool(name="test.stub", version="1.0"))
        msg = _make_nats_msg(_signed_call_payload(pod_id="test-pod", tool_name="test.stub", tool_version="1.0"))

        await server.handle_call(msg)

        assert provider.refresh_calls == 1  # EXACTLY one reactive refresh
        response = json.loads(rec.last_reply[1].model_dump_json())
        assert response["success"] is True  # re-verify succeeded -> the tool ran

    @pytest.mark.asyncio
    async def test_expired_token_does_not_trigger_refresh(self) -> None:
        # an expired handshake token is signed under a key the cache HOLDS -> the failure is expiry,
        # not a kid-miss, so it must NOT provoke a Hub refresh (else every bad token hits the Hub).
        provider = _PodRekeyingProvider(stale=_pod_jwks_provider(), fresh=_pod_jwks_provider())
        server, rec = self._server(provider)
        server.register(StubTool(name="test.stub", version="1.0"))
        # swap the payload's handshake token for an EXPIRED one signed by the same Hub key the cache
        # holds (mint_user_assertion signs with the pod's Hub key under kid-1, so its kid IS present).
        payload = _signed_call_payload(pod_id="test-pod", tool_name="test.stub", tool_version="1.0")
        payload["context"]["identity_token"] = _pod_mint_hub_token(
            sub=uuid4(), customer_id=uuid4(), user_id=None, exp_delta=-3600
        )

        await server.handle_call(_make_nats_msg(payload))

        assert provider.refresh_calls == 0  # NO reactive refresh on an expired token
        response = json.loads(rec.last_reply[1].model_dump_json())
        assert response["success"] is False
        assert response["error_code"] == IDENTITY_REFUSED
        assert response["error"] == IDENTITY_REFUSED_MESSAGE


class TestToolServerVerificationObservability:
    """B8: the pod's verify-failure log carries the exception MESSAGE so a stale-JWKS (kid-miss)
    failure is distinguishable from an absent/expired-token failure (the gap that masked the
    datasource failure). The message is the STRUCTURAL reason, never token or key material."""

    def _server(self, provider: Any) -> ToolServer:
        server, _rec = _recording_tool_server(
            pod_id="test-pod",
            jwks_provider=provider,
            assertion_replay_guard=FakeReplayGuard(),
        )
        return server

    @staticmethod
    def _detail(caplog: pytest.LogCaptureFixture) -> str:
        rec = next(r for r in caplog.records if r.getMessage() == "pod identity verification failed; rejecting call")
        extra = getattr(rec, "extra_data", None)
        assert extra is not None, "the pod identity-verification-failed log must carry structured extra_data"
        detail: str = extra["detail"]
        return detail

    @pytest.mark.asyncio
    async def test_kid_miss_vs_absent_logs_are_distinguishable(self, caplog: pytest.LogCaptureFixture) -> None:
        # (1) kid-MISS: the cache lacks the Hub identity key (stale after a re-key), no reactive
        # refresh wired -> the failure logs "no JWKS key matches the token kid".
        stale = _pod_jwks_without_hub_kid()
        server = self._server(lambda: stale)
        server.register(StubTool(name="test.stub", version="1.0"))
        msg = _make_nats_msg(_signed_call_payload(pod_id="test-pod", tool_name="test.stub", tool_version="1.0"))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="threetears.agent.tools.server"):
            await server.handle_call(msg)
        kid_miss_detail = self._detail(caplog)

        # (2) token ABSENT: a different, distinct reason.
        server2 = self._server(_pod_jwks_provider)
        server2.register(StubTool(name="test.stub", version="1.0"))
        bad = _signed_call_payload(pod_id="test-pod", tool_name="test.stub", tool_version="1.0")
        bad["context"].pop("identity_token", None)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="threetears.agent.tools.server"):
            await server2.handle_call(_make_nats_msg(bad))
        absent_detail = self._detail(caplog)

        assert "no JWKS key matches the token kid" in kid_miss_detail
        assert "no identity token" in absent_detail
        assert kid_miss_detail != absent_detail  # the two failure modes are distinguishable


class TestToolServerAuthToken:
    """per-key-identity connect: the self-minted ``auth_token`` provider drives BOTH the NATS
    connect credential and a FRESH registration-manifest token on every publish."""

    @staticmethod
    def _mock_nc() -> AsyncMock:
        """a mock NatsClient wired enough for serve()'s JWKS warm-up + publishes."""
        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.subscribe = AsyncMock()
        mock_nc.publish = AsyncMock()
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))
        return mock_nc

    @staticmethod
    async def _run_serve(server: ToolServer, mock_nc: AsyncMock) -> None:
        """drive serve() to first-publish then shut down."""
        serve_task = asyncio.create_task(server.serve())
        await asyncio.sleep(0.05)
        await server.shutdown()
        await asyncio.sleep(0.05)
        serve_task.cancel()
        try:
            await serve_task
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _manifest_token(mock_nc: AsyncMock) -> str:
        """extract the bootstrap_token from the MOST RECENT published registration manifest."""
        for call in reversed(mock_nc.publish.call_args_list):
            subj = call.kwargs.get("subject")
            if subj is not None and "tools.register" in subj.path:
                payload = json.loads(call.kwargs["message"].model_dump_json())
                token: str = payload["bootstrap_token"]
                return token
        raise AssertionError("no registration manifest was published")

    @pytest.mark.asyncio
    async def test_auth_token_provider_passed_to_nats_connect(self) -> None:
        """the auth_token provider is threaded into nats_connect (presented INSTEAD of creds)."""
        provider = lambda: "minted-token-abc"  # noqa: E731 -- terse test provider
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="pod-authtoken",
            auth_token=provider,
        )
        server.register(StubTool(name="test.stub", version="1.0"))
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc) as connect_spy:
            await self._run_serve(server, mock_nc)
        connect_spy.assert_called_once()
        assert connect_spy.call_args.kwargs["auth_token"] is provider
        # user/password are NOT set on the identity path -> they thread through as None
        assert connect_spy.call_args.kwargs["user"] is None
        assert connect_spy.call_args.kwargs["password"] is None

    @pytest.mark.asyncio
    async def test_manifest_carries_freshly_minted_token(self) -> None:
        """each publish mints a FRESH manifest token from the same provider (not a cached string)."""
        counter = {"n": 0}

        def provider() -> str:
            counter["n"] += 1
            return f"minted-{counter['n']}"

        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="pod-fresh",
            auth_token=provider,
        )
        server.register(StubTool(name="test.stub", version="1.0"))
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc):
            await self._run_serve(server, mock_nc)
        token = self._manifest_token(mock_nc)
        # the manifest carried a provider-minted token (not the None/static fallback)
        assert token.startswith("minted-")
        # a subsequent republish re-invokes the provider -> a DIFFERENT fresh token
        await server.publish_registration()
        second = self._manifest_token(mock_nc)
        assert second.startswith("minted-")
        assert second != token

    @pytest.mark.asyncio
    async def test_static_bootstrap_token_fallback_when_no_provider(self) -> None:
        """with no auth_token provider, the manifest carries the static bootstrap_token (dev)."""
        server = ToolServer(
            nats_url="nats://localhost:9999",
            pod_id="pod-static",
            bootstrap_token="static-dev-token",
        )
        server.register(StubTool(name="test.stub", version="1.0"))
        mock_nc = self._mock_nc()
        with patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc) as connect_spy:
            await self._run_serve(server, mock_nc)
        assert connect_spy.call_args.kwargs["auth_token"] is None
        assert self._manifest_token(mock_nc) == "static-dev-token"


class TestNatsConnectAuthToken:
    """``nats_connect`` presents the ``auth_token`` provider INSTEAD of static user/password."""

    @pytest.mark.asyncio
    async def test_auth_token_presented_without_creds(self) -> None:
        """when auth_token is set, connect is called with it and WITHOUT user/password."""
        from threetears.agent.tools.server import nats_connect

        provider = lambda: "tok"  # noqa: E731 -- terse test provider
        sentinel = object()
        with patch(
            "threetears.agent.tools.server.NatsClient.connect",
            new=AsyncMock(return_value=sentinel),
        ) as connect_mock:
            result = await nats_connect(
                "nats://localhost:4222",
                namespace="ns",
                user="ignored",
                password="ignored",
                auth_token=provider,
            )
        assert result is sentinel
        kwargs = connect_mock.call_args.kwargs
        assert kwargs["auth_token"] is provider
        assert "user" not in kwargs
        assert "password" not in kwargs

    @pytest.mark.asyncio
    async def test_falls_back_to_user_password_when_no_token(self) -> None:
        """with no auth_token, connect is called with the static user/password (legacy/dev)."""
        from threetears.agent.tools.server import nats_connect

        sentinel = object()
        with patch(
            "threetears.agent.tools.server.NatsClient.connect",
            new=AsyncMock(return_value=sentinel),
        ) as connect_mock:
            await nats_connect(
                "nats://localhost:4222",
                namespace="ns",
                user="u",
                password="p",
            )
        kwargs = connect_mock.call_args.kwargs
        assert kwargs["user"] == "u"
        assert kwargs["password"] == "p"
        assert "auth_token" not in kwargs


class TestAssertionNoncesAreOwnerScoped:
    """the self-provisioned nonce guard keys every nonce under the pod's own scope.

    ``proxy_assertion_nonces`` is one bucket every pod binds, and each pod is granted only the keys
    under its own scope -- the owning agent's for an in-process server, the ``tool_pods.id``'s for a
    tool pod. A guard keyed any other way has every record refused by the grant.
    """

    _AGENT = UUID("019470a8-b5c3-7def-8123-0000000000aa")
    _TOOL_POD = "01947100-0000-7000-8000-0000000000aa"

    def test_an_in_process_server_scopes_by_its_owning_agent(self) -> None:
        from threetears.nats import Principal, Subjects, kv_key_scope_for

        server = ToolServer(nats_url="nats://x", pod_id=Subjects.agent_inprocess_pod_id(self._AGENT, "i1"))
        assert server.assertion_nonce_key_scope == kv_key_scope_for(Principal.AGENT_POD, agent_id=self._AGENT)

    def test_a_tool_pod_scopes_by_its_pod_id(self) -> None:
        from threetears.nats import Principal, kv_key_scope_for

        server = ToolServer(nats_url="nats://x", pod_id=self._TOOL_POD)
        assert server.assertion_nonce_key_scope == kv_key_scope_for(Principal.TOOL_POD, pod_id=self._TOOL_POD)

    def test_a_pod_id_no_platform_principal_carries_keys_its_nonces_unscoped(self) -> None:
        # a non-uuid pod id cannot be minted a platform grant at all, so it runs on a bus of its own
        server = ToolServer(nats_url="nats://x", pod_id="test-pod-slug")
        assert server.assertion_nonce_key_scope is None

    @pytest.mark.asyncio
    async def test_the_guard_serve_builds_carries_the_scope(self) -> None:
        from threetears.nats import Principal, kv_key_scope_for

        built: list[dict[str, Any]] = []

        class _SpyGuard(FakeReplayGuard):
            def __init__(self, _client: Any, **kwargs: Any) -> None:
                built.append(kwargs)
                super().__init__()

        server = ToolServer(nats_url="nats://localhost:9999", pod_id=self._TOOL_POD)
        server.register(StubTool())
        mock_nc = AsyncMock()
        mock_nc.renew_credential = MagicMock()  # synchronous on the real client
        mock_nc.is_connected = True
        mock_nc.drain = AsyncMock()
        mock_nc.close = AsyncMock()
        mock_nc.request_raw = AsyncMock(return_value=json.dumps({"keys": []}).encode("utf-8"))

        with (
            patch("threetears.agent.tools.server.nats_connect", return_value=mock_nc),
            patch("threetears.agent.tools.server.ReplayGuard", _SpyGuard),
        ):
            serve_task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.05)
            await server.shutdown()
            await asyncio.sleep(0.05)
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass

        assert [kwargs["key_scope"] for kwargs in built] == [
            kv_key_scope_for(Principal.TOOL_POD, pod_id=self._TOOL_POD)
        ]
        assert built[0]["bucket_name"] == "proxy_assertion_nonces"


class _NamedStub(StubTool):
    """a stub whose calls are counted."""

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        self.runs = 0

    async def execute(self, **kwargs: Any) -> ToolResult:
        self.runs += 1
        return await super().execute(**kwargs)


class TestAHeldReplicaAnswersOnlyItsControlTools:
    """a held replica (its copy loading) answers the tools named for it and no other; a call it and a member of the
    call group were both handed is run and answered once."""

    _POD = "held-pod"

    def _replica(self, guard: FakeReplayGuard) -> tuple[ToolServer, RecordingNatsClient, _NamedStub, _NamedStub]:
        server, rec = _recording_tool_server(
            pod_id=self._POD, jwks_provider=_pod_jwks_provider, assertion_replay_guard=guard
        )
        control, reader = _NamedStub("test.reset"), _NamedStub("test.rows")
        server.register(control)
        server.register(reader)
        server.hold_calls(answering=["test.reset"])
        return server, rec, control, reader

    def _msg(self, tool_name: str) -> IncomingMessage:
        payload = _signed_call_payload(pod_id=self._POD, tool_name=tool_name, agent_id=uuid4(), customer_id=uuid4())
        return IncomingMessage(
            data=json.dumps(payload).encode("utf-8"),
            reply_subject="_INBOX.test",
            subject=f"testns.tools.internal.{self._POD}",
        )

    async def test_a_control_call_is_answered_and_a_readers_call_is_left_to_the_siblings(self) -> None:
        server, rec, control, reader = self._replica(FakeReplayGuard())

        await server.handle_held_call(self._msg("test.reset"))
        await server.handle_held_call(self._msg("test.rows"))

        assert control.runs == 1 and reader.runs == 0
        assert len(rec.replies) == 1, "the reader's call got an answer from the held replica"
        assert rec.replies[0][1].success is True

    async def test_a_call_handed_to_a_held_replica_and_to_the_call_group_is_run_and_answered_once(self) -> None:
        guard = FakeReplayGuard()  # one ledger: the pod's replicas share its nonce bucket
        held, held_rec, held_control, _ = self._replica(guard)
        serving, serving_rec, serving_control, _ = self._replica(guard)
        serving.open_calls()
        msg = self._msg("test.reset")

        await asyncio.gather(held.handle_held_call(msg), serving.handle_call(msg))

        assert held_control.runs + serving_control.runs == 1
        replies = held_rec.replies + serving_rec.replies
        assert len(replies) == 1 and replies[0][1].success is True, replies

    async def test_a_replayed_call_to_a_tool_not_answered_while_held_is_still_refused(self) -> None:
        guard = FakeReplayGuard()
        server, rec, _, reader = self._replica(guard)
        msg = self._msg("test.rows")

        await server.handle_call(msg)
        await server.handle_call(msg)

        assert reader.runs == 1
        assert len(rec.replies) == 2 and rec.replies[1][1].error_code == "TOOL_PROXY_ASSERTION_UNVERIFIED"

    async def test_control_calls_claimed_at_once_on_one_replica_are_each_answered_once(self) -> None:
        """Flips if the per-group claim misjudges calls that run side by side on one replica (up to
        max_calls_in_flight at once): distinct calls are each answered, and one publish this replica is handed by
        both groups while it moves from the held group to the call group is answered once."""
        server, rec, control, _ = self._replica(FakeReplayGuard())
        server.open_calls()
        distinct = [self._msg("test.reset") for _ in range(8)]
        both = self._msg("test.reset")

        await asyncio.gather(
            *(server.handle_call(msg) for msg in distinct), server.handle_held_call(both), server.handle_call(both)
        )

        assert control.runs == 9
        assert len(rec.replies) == 9 and all(reply.success for _, reply in rec.replies)
        outcomes = [
            json.loads(payload)["outcome"]
            for subject, payload in rec.published
            if str(subject).endswith(".audit.tool.call")
        ]
        assert outcomes == ["success"] * 9, "the second delivery of one publish is the sibling's, never audited"

    async def test_a_replayed_control_call_is_refused_and_audited(self) -> None:
        """Flips if a control tool's replayed assertion is taken for a sibling's duplicate: the second publish of
        one assertion is refused and audited as a failure, never counted answered_by_sibling."""
        server, rec, control, _ = self._replica(FakeReplayGuard())
        msg = self._msg("test.reset")

        await server.handle_call(msg)
        await server.handle_call(msg)

        assert control.runs == 1
        assert len(rec.replies) == 2 and rec.replies[1][1].error_code == "TOOL_PROXY_ASSERTION_UNVERIFIED"
        audits = [
            json.loads(payload)["outcome"]
            for subject, payload in rec.published
            if str(subject).endswith(".audit.tool.call")
        ]
        assert audits == ["success", "failure"]

    async def test_a_replayed_control_call_handed_to_both_groups_is_refused_by_both(self) -> None:
        """Flips if a replay that reaches a held replica and the call group again is silent: one publish is answered
        once, and its second publish is refused and audited by each replica it is handed to."""
        guard = FakeReplayGuard()
        held, held_rec, held_control, _ = self._replica(guard)
        serving, serving_rec, serving_control, _ = self._replica(guard)
        serving.open_calls()
        msg = self._msg("test.reset")

        await held.handle_held_call(msg)
        await serving.handle_call(msg)
        await held.handle_held_call(msg)
        await serving.handle_call(msg)

        assert held_control.runs + serving_control.runs == 1
        refused = [reply for _, reply in held_rec.replies + serving_rec.replies if not reply.success]
        assert len(refused) == 2 and {r.error_code for r in refused} == {"TOOL_PROXY_ASSERTION_UNVERIFIED"}

    async def test_the_replica_that_finds_the_nonce_used_counts_it_answered_by_a_sibling_not_failed(self) -> None:
        """Flips if the silent replica of a call handed to a held replica and the call group counts or audits it as a
        failure: the call ran once, on the sibling, and a failure there is noise on every held control call."""
        guard = FakeReplayGuard()
        held, held_rec, _, _ = self._replica(guard)
        serving, serving_rec, _, _ = self._replica(guard)
        serving.open_calls()
        msg = self._msg("test.reset")

        await held.handle_held_call(msg)
        await serving.handle_call(msg)

        def outcomes(server: ToolServer) -> dict[str, float]:
            _content_type, body = server.render_metrics()
            found: dict[str, float] = {}
            for line in body.decode("utf-8").splitlines():
                if line.startswith("threetears_tools_calls_total{"):
                    sample, _, value = line.rpartition(" ")
                    found[sample.split('outcome="')[1].split('"')[0]] = float(value)
            return found

        assert outcomes(held) == {"success": 1.0}
        assert outcomes(serving) == {"answered_by_sibling": 1.0}, "the sibling's silence is counted apart"

        def audits(rec: RecordingNatsClient) -> list[str]:
            return [
                json.loads(payload)["outcome"]
                for subject, payload in rec.published
                if str(subject).endswith(".audit.tool.call")
            ]

        assert audits(held_rec) == ["success"]
        assert audits(serving_rec) == [], "the call is audited once, by the replica that answered it"


class TestAReplicaThatLeftTheControlCallsAnswersNone:
    """a replica whose owner stood down (a newer owner holds what the control tools answer from) stays in the call
    group for its readers' calls but answers no control call: the held replica beside it answers every one, and with
    none, the call goes unanswered (the caller's deadline refuses it), never answered from the stood-down replica.

    reports' dev, 2026-12-14: a stood-down replica stayed in the call group, won control calls and refused them
    ``TOOL_NOT_READY`` while a held replica beside it could answer."""

    _POD = "held-pod"

    def _replica(self, guard: FakeReplayGuard) -> tuple[ToolServer, RecordingNatsClient, _NamedStub, _NamedStub]:
        server, rec = _recording_tool_server(
            pod_id=self._POD, jwks_provider=_pod_jwks_provider, assertion_replay_guard=guard
        )
        control, reader = _NamedStub("test.reset"), _NamedStub("test.rows")
        server.register(control)
        server.register(reader)
        server.hold_calls(answering=["test.reset"])
        return server, rec, control, reader

    def _msg(self, tool_name: str) -> IncomingMessage:
        payload = _signed_call_payload(pod_id=self._POD, tool_name=tool_name, agent_id=uuid4(), customer_id=uuid4())
        return IncomingMessage(
            data=json.dumps(payload).encode("utf-8"),
            reply_subject="_INBOX.test",
            subject=f"testns.tools.internal.{self._POD}",
        )

    async def _stood_down(
        self, guard: FakeReplayGuard
    ) -> tuple[ToolServer, RecordingNatsClient, _NamedStub, _NamedStub]:
        replica = self._replica(guard)
        server = replica[0]
        server.open_calls()
        assert server.answers_control_calls is True
        assert await server.leave_control_calls() is True
        assert server.answers_control_calls is False
        return replica

    async def test_every_control_call_is_answered_by_the_held_replica_and_none_refused(self) -> None:
        """Flips if the stood-down replica claims a control call: it would answer (on its owner, refuse) the calls
        whose call-group delivery reaches it first."""
        guard = FakeReplayGuard()  # one ledger: the pod's replicas share its nonce bucket
        held, held_rec, held_control, _ = self._replica(guard)
        stood, stood_rec, stood_control, _ = await self._stood_down(guard)
        for index in range(50):
            msg = self._msg("test.reset")
            if index % 3 == 0:
                await stood.handle_call(msg)
                await held.handle_held_call(msg)
            elif index % 3 == 1:
                await held.handle_held_call(msg)
                await stood.handle_call(msg)
            else:
                await asyncio.gather(stood.handle_call(msg), held.handle_held_call(msg))

        assert (held_control.runs, stood_control.runs) == (50, 0)
        assert stood_rec.replies == [], "the stood-down replica answered a control call"
        assert len(held_rec.replies) == 50 and all(reply.success for _, reply in held_rec.replies)
        assert not [nonce for nonce in guard.seen if nonce.endswith(":delivered-by:call")], "a claim was taken"

    async def test_with_no_other_replica_a_control_call_goes_unanswered_and_unclaimed(self) -> None:
        """Flips if the stood-down replica answers when it is the only one handed the call: the caller's deadline
        refuses it loudly, never an answer from a replica that cannot give a true one."""
        guard = FakeReplayGuard()
        stood, stood_rec, stood_control, _ = await self._stood_down(guard)

        await stood.handle_call(self._msg("test.reset"))

        assert stood_control.runs == 0 and stood_rec.replies == []
        assert guard.seen == [], "the nonce was recorded or a claim taken: a held replica's delivery would be refused"
        # told again: nothing more happens
        assert await stood.leave_control_calls() is True
        await stood.handle_call(self._msg("test.reset"))
        assert stood_control.runs == 0 and stood_rec.replies == []

    async def test_a_held_replica_that_left_the_control_calls_answers_none_from_the_held_group(self) -> None:
        guard = FakeReplayGuard()
        held, held_rec, held_control, _ = self._replica(guard)
        await held.leave_control_calls()

        await held.handle_held_call(self._msg("test.reset"))

        assert held_control.runs == 0 and held_rec.replies == [] and guard.seen == []

    async def test_its_readers_calls_are_answered_as_before(self) -> None:
        guard = FakeReplayGuard()
        stood, stood_rec, _, reader = await self._stood_down(guard)
        msg = self._msg("test.rows")

        await stood.handle_call(msg)
        await stood.handle_call(msg)

        assert reader.runs == 1
        assert len(stood_rec.replies) == 2 and stood_rec.replies[0][1].success is True
        assert stood_rec.replies[1][1].error_code == "TOOL_PROXY_ASSERTION_UNVERIFIED", "a replay is still refused"


# -- calls in flight together --


class _GatedTool(StubTool):
    """a tool whose calls wait on a gate until the test opens it, counting how many wait at once."""

    def __init__(self, name: str, gate: asyncio.Event) -> None:
        super().__init__(name=name, version="1.0")
        self.gate = gate
        self.waiting = 0
        self.peak = 0

    async def execute(self, **kwargs: Any) -> ToolResult:
        self.waiting += 1
        self.peak = max(self.peak, self.waiting)
        try:
            await self.gate.wait()
        finally:
            self.waiting -= 1
        return await super().execute(**kwargs)


class _RawSubscription:
    """the nats-py subscription the real client reads its messages from: a queue the test feeds."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()

    @property
    def messages(self) -> Any:
        async def _gen() -> Any:
            while (msg := await self.queue.get()) is not None:
                yield msg

        return _gen()

    async def unsubscribe(self) -> None:
        await self.queue.put(None)


class _RawMsg:
    def __init__(self, data: bytes, reply: str) -> None:
        self.data, self.reply, self.subject, self.headers = data, reply, "testns.tools.internal.test-pod", None


class _RawTransport:
    """answers every PING the subscribe's round trip writes with its PONG."""

    def __init__(self, owner: _RawNats) -> None:
        self._owner = owner

    def writelines(self, payload: list[bytes]) -> None:
        del payload

    def write(self, payload: bytes) -> None:
        del payload
        self._owner.pongs.pop(0).set_result(True)


class _RawNats:
    """just enough of nats-py for :class:`NatsClient` to subscribe and deliver."""

    is_closed = False
    is_connected = True

    def __init__(self) -> None:
        self.subscription = _RawSubscription()
        self._pending: list[bytes] = []
        self._pending_data_size = 0
        self._pongs: list[asyncio.Future[bool]] = []
        self._transport = _RawTransport(self)
        self._flush_queue: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()

    @property
    def pongs(self) -> list[asyncio.Future[bool]]:
        """the PONG futures still waiting, oldest first (nats-py's own field, which the round trip fills)."""
        return self._pongs

    async def _send_unsubscribe(self, sid: int, limit: int = 0) -> None:
        del sid, limit

    async def subscribe(self, subject: str, queue: str = "") -> _RawSubscription:
        return self.subscription


@pytest.mark.asyncio
async def test_a_slow_call_never_holds_the_calls_behind_it() -> None:
    """through the real client's subscription, as the server binds it (max_in_flight): two slow calls run
    together, and a reader's fast call is answered while both still run. Serial, as the server once
    subscribed, the fast call waited until the slow ones answered."""
    server, rec = _recording_tool_server(
        pod_id="test-pod", jwks_provider=_pod_jwks_provider, assertion_replay_guard=FakeReplayGuard()
    )
    gate = asyncio.Event()
    slow = _GatedTool("test.slow", gate)
    server.register(slow)
    server.register(StubTool(name="test.fast", version="1.0"))
    raw = _RawNats()
    client = NatsClient(raw=raw, namespace="testns", client_name="test")  # type: ignore[arg-type]
    subscription = await client.subscribe(
        subject=Subjects.tools_internal("test-pod"), cb=server.handle_call, max_in_flight=CALLS_IN_FLIGHT
    )

    def call(tool: str, reply: str) -> _RawMsg:
        payload = _signed_call_payload(pod_id="test-pod", tool_name=tool, tool_version="1.0")
        return _RawMsg(json.dumps(payload).encode(), reply)

    await raw.subscription.queue.put(call("test.slow", "_INBOX.slow1"))
    await raw.subscription.queue.put(call("test.slow", "_INBOX.slow2"))
    await raw.subscription.queue.put(call("test.fast", "_INBOX.fast"))
    began = time.monotonic()
    while not any(subject == "_INBOX.fast" for subject, _ in rec.replies):
        assert time.monotonic() - began < 2.0, "the fast call waited behind the slow ones"
        await asyncio.sleep(0.01)
    assert slow.peak == 2, "the two slow calls did not run together"
    assert [subject for subject, _ in rec.replies] == ["_INBOX.fast"]
    gate.set()
    while len(rec.replies) < 3:
        assert time.monotonic() - began < 4.0, "the slow calls never answered"
        await asyncio.sleep(0.01)
    await client.unsubscribe(subscription)
