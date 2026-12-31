"""the caller, the proxy and the pod of one tool call, joined in one process without a broker.

the real :class:`CallProxy` and the real :class:`ToolServer` hand each other their bytes through these stand-ins of the
connection, so a test sees what each side would have put on the wire.

not a ``test_*`` module, so pytest does not collect it; the registry test package makes it importable as a sibling.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid7

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel
from threetears.agent.tools.base_tool import MCPToolDefinition, TearsTool, ToolResult
from threetears.agent.tools.call_scope import current_scope
from threetears.agent.tools.server import ToolServer
from threetears.core.security import access_token_hash, canonical_call_hash, make_pop_proof
from threetears.core.tool_wire import CallRequest
from threetears.nats import IncomingMessage, Subject

from threetears.registry.proxy import CallProxy

__all__ = [
    "TOOL",
    "VERSION",
    "CallerNats",
    "HolderKeySigner",
    "PodNats",
    "ProxyNats",
    "ScopeRecordingTool",
]

#: the one tool these calls name, and its version.
TOOL = "probe.echo"
VERSION = "1.0"


class HolderKeySigner:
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


class ScopeRecordingTool(TearsTool):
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
        return MCPToolDefinition(name=TOOL, version=VERSION, description="echo", input_schema={"type": "object"})

    def mcp_name(self) -> str:
        return TOOL

    def mcp_version(self) -> str:
        return VERSION


# parity-exempt: subset stand-in for NatsClient exposing only the publish_reply the pod's handler answers on
class PodNats:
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
class ProxyNats:
    """delivers the proxy's forwarded bytes to the real pod and hands its reply bytes back."""

    def __init__(self, server: ToolServer, pod_nats: PodNats) -> None:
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
class CallerNats:
    def __init__(self, proxy: CallProxy, proxy_nats: ProxyNats, *, conversation_id: UUID | None = None) -> None:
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
