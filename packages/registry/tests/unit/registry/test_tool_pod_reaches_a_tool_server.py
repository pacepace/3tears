"""the composed path: a tool pod's call through the real proxy, with a signer, into a real tool server.

Every gate on this path was unit-correct on its own and the composition still
refused every pod-originated call: the registry admitted the pod, then minted no
proxy assertion for a caller with no customer, and the serving pod's mirror gate
parsed the forwarded sentinel as a UUID. A test that fakes the pod with a raw
subscriber and builds the proxy with no signer cannot see either. This one runs
the real :class:`CallProxy` WITH a :class:`ProxyAssertionSigner` and forwards --
over an in-process transport that delivers bytes and nothing else -- into the
real :class:`ToolServer` WITH the JWKS that verifies both the hub's token and the
proxy's assertion, and asserts the tool actually ran under the pod's identity.

The A/B is the signer: the same path with no proxy signer is refused by the pod
for the missing assertion, which is the shipped failure named by its cause.
"""

from __future__ import annotations

from threetears.core.testing.replay_guard import FakeReplayGuard

import asyncio
import base64
import json
import itertools
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

import pytest
from pydantic import BaseModel
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import SecretStr
from threetears.agent.tools.base_tool import CONFLICT, MCPToolDefinition, TearsTool, ToolResult
from threetears.agent.tools.call_scope import current_scope
from threetears.core.tool_wire import CallRequest
from threetears.agent.tools.server import ToolServer
from threetears.core.security import (
    PLATFORM_CUSTOMER_SENTINEL,
    TOOL_PROXY_ASSERTION_UNVERIFIED,
    IdentityClaims,
    ProxyAssertionSigner,
    access_token_hash,
    build_jwks,
    canonical_call_hash,
    generate_signing_keypair,
    jwk_thumbprint,
    make_pop_proof,
    sign_identity_token,
)
from threetears.nats import IncomingMessage, Subject, set_default_namespace

from threetears.registry.auth import AllowAllAuthorizer, AllowAllLimitGuard
from threetears.registry.catalog import ToolCatalog, ToolEndpoint
from threetears.registry.client import ToolCallClient, ToolCallError
from threetears.registry.proxy import CallProxy, ProxyCallResponse

from .copy_entries import uniform_entry

_NS = "test"
_SERVING_POD = "serving-pod"
_TOOL = "probe.echo"
_VERSION = "1.0"


@pytest.fixture(autouse=True)
def _bind_namespace() -> None:
    set_default_namespace(_NS)


class _Signer:
    """the SDK ``PopSigner`` shape over a holder key."""

    def __init__(self, holder_key: Ed25519PrivateKey) -> None:
        self._holder_key = holder_key

    def sign(self, *, access_token: str, tool_name: str, arguments: dict[str, Any], correlation_id: str | None) -> str:
        return make_pop_proof(
            holder_key=self._holder_key,
            access_token_hash=access_token_hash(access_token),
            body_hash=canonical_call_hash(tool_name, arguments, correlation_id),
            nonce=str(uuid7()),
            iat=int(time.time()),
        )


class _ScopeRecordingTool(TearsTool):
    """echoes its arguments and records the call scope's context it ran under."""

    def __init__(self) -> None:
        self.contexts: list[Any] = []
        self.pod_marks: list[bool] = []

    async def execute(self, **kwargs: Any) -> ToolResult:
        scope = current_scope()
        self.contexts.append(scope.context if scope is not None else None)
        self.pod_marks.append(scope.principal_is_tool_pod if scope is not None else False)
        return ToolResult(success=True, content=json.dumps(kwargs))

    def mcp_schema(self) -> MCPToolDefinition:
        return MCPToolDefinition(name=_TOOL, version=_VERSION, description="echo", input_schema={"type": "object"})

    def mcp_name(self) -> str:
        return _TOOL

    def mcp_version(self) -> str:
        return _VERSION


class _RefusingTool(TearsTool):
    """answers every call with the failure it was built with."""

    def __init__(self, error_code: str | None, *, content: str = "", metadata: dict[str, Any] | None = None) -> None:
        self.error_code = error_code
        self.content = content
        self.metadata = metadata

    async def execute(self, **kwargs: Any) -> ToolResult:
        del kwargs
        return ToolResult(
            success=False,
            content=self.content,
            metadata=self.metadata,
            error="what this call changes was changed by someone else",
            error_code=self.error_code,
        )

    def mcp_schema(self) -> MCPToolDefinition:
        return MCPToolDefinition(name=_TOOL, version=_VERSION, description="refuses", input_schema={"type": "object"})

    def mcp_name(self) -> str:
        return _TOOL

    def mcp_version(self) -> str:
        return _VERSION


# parity-exempt: subset stand-in for NatsClient exposing only the publish_reply the pod's handler answers on
class _PodNats:
    #: the broker's message cap the pod checks a reply against (16 MiB, the platform's)
    max_payload = 16 * 1024 * 1024

    def __init__(self) -> None:
        self.replies: list[Any] = []
        #: audit events the pod persists to JetStream; its own list, apart from the replies tests assert on
        self.jetstream_published: list[tuple[Any, bytes]] = []

    async def publish_reply(self, *, reply_subject: str, message: Any) -> None:
        self.replies.append(message)

    async def jetstream_publish(
        self, *, subject: Any, payload: bytes, timeout: Any = None, headers: Any = None
    ) -> None:
        del timeout, headers
        self.jetstream_published.append((subject, payload))


# parity-exempt: subset stand-in for NatsClient: the proxy's forward hop delivered in-process to a real ToolServer
class _ProxyNats:
    """delivers the proxy's forwarded bytes to the real pod and hands its reply bytes back."""

    def __init__(self, server: ToolServer, pod_nats: _PodNats) -> None:
        self._server = server
        self._pod_nats = pod_nats
        self.forwarded: list[CallRequest] = []
        self.replies: list[Any] = []

    async def subscribe(self, **_kwargs: Any) -> Any:
        return object()

    async def unsubscribe(self, _sub: Any) -> None:
        return None

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta) -> bytes:
        del timeout
        self.forwarded.append(CallRequest.model_validate_json(payload))
        before = len(self._pod_nats.replies)
        await self._server.handle_call(
            IncomingMessage(data=payload, reply_subject="_INBOX.proxy", subject=subject.path)
        )
        reply: BaseModel = self._pod_nats.replies[before]
        return reply.model_dump_json().encode("utf-8")

    async def publish_reply(self, *, reply_subject: str, message: Any) -> None:
        del reply_subject
        self.replies.append(message)


# parity-exempt: subset stand-in for NatsClient: the caller's typed request delivered in-process to the real proxy
class _CallerNats:
    def __init__(self, proxy: CallProxy, proxy_nats: _ProxyNats, *, conversation_id: UUID | None = None) -> None:
        self._proxy = proxy
        self._proxy_nats = proxy_nats
        self._conversation_id = conversation_id

    async def request(self, *, subject: Subject, message: Any, response_type: Any, timeout: timedelta) -> Any:
        del timeout
        if self._conversation_id is not None:
            # an agent's call carries its conversation; the proof covers the body, not the context
            message = message.model_copy(
                update={"context": message.context.model_copy(update={"conversation_id": self._conversation_id})}
            )
        before = len(self._proxy_nats.replies)
        await self._proxy.handle_call(
            IncomingMessage(
                data=message.model_dump_json().encode("utf-8"), reply_subject="_INBOX.caller", subject=subject.path
            )
        )
        # ``handle_call`` spawns the dispatch as a task; let it run to its reply.
        for _ in range(100):
            if len(self._proxy_nats.replies) > before:
                break
            await asyncio.sleep(0)
        reply = self._proxy_nats.replies[before]
        return response_type.model_validate_json(reply.model_dump_json())


def _pod_token(priv: Any, *, pod_id: UUID, holder_key: Ed25519PrivateKey, customer_claim: str) -> str:
    now = int(time.time())
    return sign_identity_token(
        IdentityClaims(
            sub=str(pod_id),
            customer_id=customer_claim,
            sid="sid-1",
            pod_id="pod-1",
            iss="hub",
            iat=now,
            exp=now + 600,
            cnf=jwk_thumbprint(holder_key.public_key()),
        ),
        signing_key=priv,
        kid="kid-1",
    )


async def _catalog() -> ToolCatalog:
    catalog = ToolCatalog()
    await catalog.register(
        uniform_entry(
            tool_name=_TOOL,
            tool_version=_VERSION,
            full_name=f"{_TOOL}@{_VERSION}",
            description="echo",
            input_schema={"type": "object", "properties": {}},
            endpoints=[ToolEndpoint(pod_id=_SERVING_POD, status="available")],
            timeout_seconds=5.0,
        )
    )
    return catalog


async def _composed[T: TearsTool](*, with_signer: bool, tool: T) -> tuple[ToolCallClient, T, _ProxyNats, UUID]:
    """wire caller -> real proxy -> real pod serving ``tool`` in process; returns the client, the tool, the hop, the pod id."""
    hub_priv, hub_pub = generate_signing_keypair()
    seed = base64.urlsafe_b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode("ascii")
    proxy_signer = ProxyAssertionSigner.from_secret(SecretStr(seed))
    # the pod verifies BOTH the hub's token and the proxy's assertion off one JWKS carrying both keys
    combined = {"keys": [*build_jwks({"kid-1": hub_pub})["keys"], *proxy_signer.public_jwks()["keys"]]}

    pod_nats = _PodNats()
    server = ToolServer(
        nats_client=pod_nats,  # type: ignore[arg-type]
        pod_id=_SERVING_POD,
        jwks_provider=lambda: combined,
        assertion_replay_guard=FakeReplayGuard(),
    )
    server.register(tool)

    proxy = CallProxy(
        await _catalog(),
        AllowAllAuthorizer(),
        FakeReplayGuard(),
        limit_guard=AllowAllLimitGuard(),
        namespace=_NS,
        jwks_provider=lambda: {"keys": build_jwks({"kid-1": hub_pub})["keys"]},
        proxy_signer=proxy_signer if with_signer else None,
    )
    proxy_nats = _ProxyNats(server, pod_nats)
    await proxy.start(proxy_nats)  # type: ignore[arg-type]

    pod_id = uuid7()
    holder_key = Ed25519PrivateKey.generate()
    token = _pod_token(hub_priv, pod_id=pod_id, holder_key=holder_key, customer_claim=PLATFORM_CUSTOMER_SENTINEL)
    client = ToolCallClient(
        _CallerNats(proxy, proxy_nats),
        principal_id=pod_id,
        identity_token=lambda: token,
        pop_signer=_Signer(holder_key),
    )
    return client, tool, proxy_nats, pod_id


class TestTheComposedPath:
    @pytest.mark.asyncio
    async def test_a_tool_pods_call_is_signed_by_the_proxy_and_runs_on_the_real_pod(self) -> None:
        client, tool, hop, pod_id = await _composed(with_signer=True, tool=_ScopeRecordingTool())

        reply = await client.call(_TOOL, _VERSION, {"text": "hi"})

        assert isinstance(reply, ProxyCallResponse)
        assert reply.success is True
        assert json.loads(reply.content) == {"text": "hi"}
        # the forward hop carried a proxy assertion for a caller with no customer
        assert len(hop.forwarded) == 1
        assert hop.forwarded[0].proxy_assertion is not None
        forwarded_context = hop.forwarded[0].context
        assert forwarded_context is not None
        assert forwarded_context.agent_id == pod_id
        assert forwarded_context.customer_id is None
        # and the tool ran under the pod's identity, with no customer and no user
        assert len(tool.contexts) == 1
        assert tool.contexts[0].agent_id == pod_id
        assert tool.contexts[0].customer_id is None
        assert tool.contexts[0].user_id is None

    @pytest.mark.asyncio
    async def test_without_the_proxy_signer_the_pod_refuses_the_same_call(self) -> None:
        """the A/B: the shipped failure was an unsigned forward, and the pod is bound to refuse one."""
        client, tool, hop, _pod_id = await _composed(with_signer=False, tool=_ScopeRecordingTool())

        with pytest.raises(ToolCallError) as excinfo:
            await client.call(_TOOL, _VERSION, {"text": "hi"})

        assert excinfo.value.error_code == TOOL_PROXY_ASSERTION_UNVERIFIED
        assert hop.forwarded[0].proxy_assertion is None
        assert tool.contexts == []  # the tool never ran


class TestAToolsOwnRefusalCode:
    """the code a tool names on its ``ToolResult`` reaches the caller through the real pod and proxy."""

    @pytest.mark.asyncio
    async def test_the_code_rides_from_the_tool_result_to_the_caller_unchanged(self) -> None:
        client, _tool, hop, _pod_id = await _composed(with_signer=True, tool=_RefusingTool(CONFLICT))

        with pytest.raises(ToolCallError) as excinfo:
            await client.call(_TOOL, _VERSION, {})

        assert excinfo.value.error_code == "CONFLICT"
        assert "changed by someone else" in str(excinfo.value)
        # the proxy forwarded to the pod: the code is the pod's, not a refusal of the registry's own
        assert len(hop.forwarded) == 1

    @pytest.mark.asyncio
    async def test_a_failure_that_names_no_code_still_arrives_with_none(self) -> None:
        """the A/B: without a code the caller sees no code, so the code above came from the tool."""
        client, _tool, _hop, _pod_id = await _composed(with_signer=True, tool=_RefusingTool(None))

        with pytest.raises(ToolCallError) as excinfo:
            await client.call(_TOOL, _VERSION, {})

        # the client's own placeholder for a failure the answer did not name
        assert excinfo.value.error_code == "UNKNOWN"
        # and a failure that carried no detail carries none to the caller
        assert excinfo.value.content == ""
        assert excinfo.value.metadata is None


class TestAToolsOwnFailureDetail:
    """a failed call's content and metadata reach the caller through the real pod and proxy, as a success's do.

    a tool's own code is outside the platform's closed vocabulary, so it cannot ride on ``ToolResult.error_code``;
    the tool puts it in its metadata and its structure in its content, and the caller reads both off the error.
    """

    _BODY = json.dumps({"reason": "stale", "expected_version": 3, "found_version": 4})

    @pytest.mark.asyncio
    async def test_a_tools_own_code_and_json_content_reach_the_caller_intact(self) -> None:
        tool = _RefusingTool(None, content=self._BODY, metadata={"error_code": "x"})
        client, _tool, hop, _pod_id = await _composed(with_signer=True, tool=tool)

        with pytest.raises(ToolCallError) as excinfo:
            await client.call(_TOOL, _VERSION, {})

        error = excinfo.value
        assert error.metadata == {"error_code": "x"}
        assert json.loads(error.content) == {"reason": "stale", "expected_version": 3, "found_version": 4}
        # the platform code is unchanged: the tool named none, so the caller sees the client's placeholder
        assert error.error_code == "UNKNOWN"
        assert "changed by someone else" in str(error)
        assert len(hop.forwarded) == 1

    @pytest.mark.asyncio
    async def test_a_platform_code_still_sets_the_error_code_beside_the_detail(self) -> None:
        tool = _RefusingTool(CONFLICT, content=self._BODY, metadata={"error_code": "x"})
        client, _tool, _hop, _pod_id = await _composed(with_signer=True, tool=tool)

        with pytest.raises(ToolCallError) as excinfo:
            await client.call(_TOOL, _VERSION, {})

        assert excinfo.value.error_code == "CONFLICT"
        assert excinfo.value.metadata == {"error_code": "x"}
        assert json.loads(excinfo.value.content)["reason"] == "stale"

    @pytest.mark.asyncio
    async def test_a_success_still_returns_the_reply_and_raises_nothing(self) -> None:
        """the A/B: the same path answering success hands back the reply, its content as the tool returned it."""
        client, _tool, _hop, _pod_id = await _composed(with_signer=True, tool=_ScopeRecordingTool())

        reply = await client.call(_TOOL, _VERSION, {"text": "hi"})

        assert reply.success is True
        assert json.loads(reply.content) == {"text": "hi"}
        assert reply.error_code is None


class TestTheForwardedCallCarriesADelegatedToken:
    """the tool pod gets a call-scoped token bound to its own key, not just the caller's."""

    @staticmethod
    async def _forward(
        *,
        pod_key: Ed25519PrivateKey | None,
        declares: bool = False,
        hub_publishes_key: bool = True,
        conversation: UUID | None = None,
        proxy_jwks: Callable[[dict[str, Any]], Callable[[], dict[str, Any]]] | None = None,
        calls: int = 1,
    ) -> tuple[_ProxyNats, Any, Any, _ScopeRecordingTool]:
        from threetears.core.security import DelegatedTokenSigner, RegistrationKey  # noqa: PLC0415

        hub_priv, hub_pub = generate_signing_keypair()
        seed = base64.urlsafe_b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode("ascii")
        proxy_signer = ProxyAssertionSigner.from_secret(SecretStr(seed))
        delegated_key = Ed25519PrivateKey.generate()
        delegated = DelegatedTokenSigner(signing_key=delegated_key, kid=jwk_thumbprint(delegated_key.public_key()))
        jwks = {
            "keys": [
                *build_jwks({"kid-1": hub_pub})["keys"],
                *proxy_signer.public_jwks()["keys"],
                *build_jwks({delegated.kid: delegated_key.public_key()})["keys"],
            ]
        }
        catalog = ToolCatalog()
        await catalog.register(
            uniform_entry(
                tool_name=_TOOL,
                tool_version=_VERSION,
                full_name=f"{_TOOL}@{_VERSION}",
                description="echo",
                input_schema={"type": "object", "properties": {}},
                endpoints=[
                    ToolEndpoint(
                        pod_id=_SERVING_POD,
                        status="available",
                        holder_jkt=jwk_thumbprint(pod_key.public_key()) if pod_key is not None else None,
                        # a pod whose every replica declares was heard for longer than one window
                        last_undeclared=datetime.now(UTC) - timedelta(days=1 if declares else 0),
                    )
                ],
                timeout_seconds=5.0,
            )
        )
        pod_nats = _PodNats()
        tool = _ScopeRecordingTool()
        server = ToolServer(
            nats_client=pod_nats,  # type: ignore[arg-type]
            pod_id=_SERVING_POD,
            jwks_provider=lambda: jwks,
            assertion_replay_guard=FakeReplayGuard(),
            registration_key=(lambda: RegistrationKey(pod_key)) if declares and pod_key is not None else None,
        )
        server.register(tool)
        proxy = CallProxy(
            catalog,
            AllowAllAuthorizer(),
            FakeReplayGuard(),
            limit_guard=AllowAllLimitGuard(),
            namespace=_NS,
            jwks_provider=(
                proxy_jwks(jwks)
                if proxy_jwks is not None
                else lambda: jwks if hub_publishes_key else {"keys": build_jwks({"kid-1": hub_pub})["keys"]}
            ),
            proxy_signer=proxy_signer,
            delegated_signer=delegated,
        )
        hop = _ProxyNats(server, pod_nats)
        await proxy.start(hop)  # type: ignore[arg-type]
        caller_key = Ed25519PrivateKey.generate()
        caller = uuid7()
        token = _pod_token(hub_priv, pod_id=caller, holder_key=caller_key, customer_claim=PLATFORM_CUSTOMER_SENTINEL)
        client = ToolCallClient(
            _CallerNats(proxy, hop, conversation_id=conversation),
            principal_id=caller,
            identity_token=lambda: token,
            pop_signer=_Signer(caller_key),
        )
        for _ in range(calls):
            await client.call(_TOOL, _VERSION, {"text": "hi"})
        return hop, jwks, caller, tool

    @pytest.mark.asyncio
    async def test_the_pod_can_act_as_its_caller_only_with_its_own_key(self) -> None:
        from threetears.core.security import (  # noqa: PLC0415
            DelegatedTokenError,
            canonical_call_hash,
            make_pop_proof,
            verify_door_caller,
        )
        from threetears.core.security.pop import access_token_hash  # noqa: PLC0415

        pod_key = Ed25519PrivateKey.generate()
        hop, jwks, caller, _tool = await self._forward(pod_key=pod_key)
        delegated = hop.forwarded[0].context.delegated_token  # type: ignore[union-attr]
        assert delegated
        body = canonical_call_hash("l3.query", {"sql": "select 1"}, None)

        def _proof(key: Ed25519PrivateKey) -> str:
            return make_pop_proof(
                holder_key=key,
                access_token_hash=access_token_hash(delegated),
                body_hash=body,
                nonce="n",
                iat=int(time.time()),
            )

        door = verify_door_caller(
            delegated, _proof(pod_key), jwks=jwks, hub_issuer="hub", door="hub.object.resolve", body_hash=body
        )
        assert (door.agent_id, door.pod_id) == (f"{caller}", _SERVING_POD)
        with pytest.raises(DelegatedTokenError):
            verify_door_caller(
                delegated,
                _proof(Ed25519PrivateKey.generate()),
                jwks=jwks,
                hub_issuer="hub",
                door="hub.object.resolve",
                body_hash=body,
            )

    @pytest.mark.asyncio
    async def test_a_pod_whose_key_the_registry_does_not_know_gets_no_delegated_token(self) -> None:
        hop, _jwks, _caller, _tool = await self._forward(pod_key=None)
        assert hop.forwarded[0].context.delegated_token is None  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_a_declaring_pod_runs_the_call_as_its_caller_without_the_token(self) -> None:
        """a pod that declares it proves gets the delegation in place of the agent's token."""
        pod_key = Ed25519PrivateKey.generate()
        hop, _jwks, caller, tool = await self._forward(pod_key=pod_key, declares=True)
        forwarded = hop.forwarded[0].context
        assert forwarded is not None
        assert forwarded.delegated_token
        assert forwarded.identity_token is None
        assert forwarded.user_identity_token is None
        (context,) = tool.contexts
        assert context.agent_id == caller
        assert context.identity_token is None
        # the caller is a tool pod (the platform sentinel): it keeps its mark without its own token
        assert tool.pod_marks == [True]
        assert context.customer_id is None

    @pytest.mark.asyncio
    async def test_a_pod_that_does_not_declare_is_unchanged(self) -> None:
        pod_key = Ed25519PrivateKey.generate()
        hop, _jwks, _caller, tool = await self._forward(pod_key=pod_key)
        forwarded = hop.forwarded[0].context
        assert forwarded is not None
        assert forwarded.delegated_token
        assert forwarded.identity_token
        (context,) = tool.contexts
        assert context.identity_token

    @pytest.mark.asyncio
    async def test_a_declaring_pod_keeps_the_token_while_the_hub_does_not_publish_the_key(self) -> None:
        """a registry whose delegation key the hub does not publish yet sends the agent's token beside it."""
        pod_key = Ed25519PrivateKey.generate()
        hop, _jwks, _caller, tool = await self._forward(pod_key=pod_key, declares=True, hub_publishes_key=False)
        forwarded = hop.forwarded[0].context
        assert forwarded is not None
        assert forwarded.delegated_token
        assert forwarded.identity_token
        (context,) = tool.contexts
        assert context.identity_token

    @pytest.mark.asyncio
    async def test_the_delegation_signs_the_calls_conversation_and_the_pod_runs_it_there(self) -> None:
        """an agent's call in a conversation reaches a declaring pod with that conversation signed in."""
        from threetears.core.security import verify_delegation_at_pod  # noqa: PLC0415

        conversation = UUID("06ac4016-baf3-7422-8000-000000000c01")
        pod_key = Ed25519PrivateKey.generate()
        hop, jwks, _caller, tool = await self._forward(pod_key=pod_key, declares=True, conversation=conversation)
        forwarded = hop.forwarded[0].context
        assert forwarded is not None
        assert forwarded.identity_token is None
        assert forwarded.delegated_token
        claims = verify_delegation_at_pod(
            forwarded.delegated_token, jwks=jwks, pod_id=_SERVING_POD, correlation_id=f"{forwarded.correlation_id}"
        )
        assert claims.conversation_id == f"{conversation}"
        (context,) = tool.contexts
        assert context.conversation_id == conversation

    @pytest.mark.asyncio
    async def test_an_unreadable_hub_jwks_withholds_the_token_from_a_declaring_pod_and_says_so_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the registry cannot tell whether the hub publishes its key, so it does not hand over the token.

        it used to keep the agent's token on the call, giving a pod that declared it needs none the
        agent's own credential on the strength of a failed read.
        """

        def _flaky_hub(jwks: dict[str, Any]) -> Callable[[], dict[str, Any]]:
            # a hub that fails every third fetch: a forwarded call reads the key set twice to verify
            # its caller (the token, then its proof), and a third time to learn whether the hub
            # publishes the delegation key, which is the read that fails
            fetches = itertools.count(1)

            def _provider() -> dict[str, Any]:
                if next(fetches) % 3 == 0:
                    raise RuntimeError("the hub is unreachable")
                return jwks

            return _provider

        pod_key = Ed25519PrivateKey.generate()
        with caplog.at_level("WARNING"):
            hop, _jwks, _caller, tool = await self._forward(
                pod_key=pod_key, declares=True, proxy_jwks=_flaky_hub, calls=2
            )
        assert len(hop.forwarded) == 2
        for forwarded in hop.forwarded:
            assert forwarded.context is not None
            assert forwarded.context.delegated_token
            assert forwarded.context.identity_token is None
            assert forwarded.context.user_identity_token is None
        assert not any(context.identity_token for context in tool.contexts)
        assert len(tool.contexts) == 2
        assert sum("hub JWKS unreadable" in record.getMessage() for record in caplog.records) == 1

    @pytest.mark.asyncio
    async def test_an_empty_hub_jwks_withholds_the_token_from_a_declaring_pod_like_an_unreadable_one(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a key set with no keys is no reading of whether the hub publishes the key, so the token stays back."""

        def _empty_hub(jwks: dict[str, Any]) -> Callable[[], dict[str, Any]]:
            # the same cadence as the unreadable case: the third read of each call, the one that asks
            # whether the hub publishes the delegation key, comes back with no keys at all
            fetches = itertools.count(1)

            def _provider() -> dict[str, Any]:
                return {"keys": []} if next(fetches) % 3 == 0 else jwks

            return _provider

        pod_key = Ed25519PrivateKey.generate()
        with caplog.at_level("WARNING"):
            hop, _jwks, _caller, tool = await self._forward(
                pod_key=pod_key, declares=True, proxy_jwks=_empty_hub, calls=2
            )
        assert len(hop.forwarded) == 2
        for forwarded in hop.forwarded:
            assert forwarded.context is not None
            assert forwarded.context.delegated_token
            assert forwarded.context.identity_token is None
            assert forwarded.context.user_identity_token is None
        assert not any(context.identity_token for context in tool.contexts)
        empty = [record for record in caplog.records if "hub JWKS read empty" in record.getMessage()]
        assert len(empty) == 1, "the empty key set was not reported, or was reported per call"
        assert empty[0].levelname == "ERROR"

    @pytest.mark.asyncio
    async def test_a_delegated_signer_without_a_jwks_provider_warns_that_its_allowance_ends(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the rollout allowance is deprecated, and says so at construction rather than silently.

        a warning a deployment filters out still reaches an operator: the same text is logged.
        """
        from threetears.core.security import DelegatedTokenSigner  # noqa: PLC0415

        delegated_key = Ed25519PrivateKey.generate()
        delegated = DelegatedTokenSigner(signing_key=delegated_key, kid=jwk_thumbprint(delegated_key.public_key()))
        with caplog.at_level("WARNING"), pytest.warns(DeprecationWarning, match=r"removed in a future minor release"):
            CallProxy(
                ToolCatalog(),
                AllowAllAuthorizer(),
                FakeReplayGuard(),
                limit_guard=AllowAllLimitGuard(),
                namespace=_NS,
                delegated_signer=delegated,
            )
        assert any("removed in a future minor release" in record.getMessage() for record in caplog.records)
