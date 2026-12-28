"""call proxy for routing tool calls to tool pods.

subscribes to NATS call subject, validates tool availability
in catalog, selects endpoint via pluggable routing strategy,
tracks in-flight calls, and forwards to tool pod via
NATS request-reply.
"""

from __future__ import annotations

import asyncio
import functools
import json
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid7

from threetears.core.frozen_state import frozen, with_entry
from threetears.core.task_registry import KeyedTaskRegistry
from threetears.core.wire import TolerantWireModel
from pydantic import (
    BaseModel,
    SerializerFunctionWrapHandler,
    ValidationError,
    model_serializer,
    model_validator,
)

from threetears.core.tool_wire import CallAccepted, CallContext, CallRequest, CallUpdate, CallUpdates, bind_log_context
from threetears.core.tool_wire import CallResponse as ProxyCallResponse
from threetears.core.security.freshness import DEFAULT_PROOF_MAX_AGE, ISSUE_TIME_FUTURE_TOLERANCE
from threetears.core.security.identity_token import (
    IDENTITY_REFUSED,
    IDENTITY_REFUSED_MESSAGE,
    IdentityClaims,
    IdentityKeyNotFoundError,
    IdentityTokenError,
    VerifiedPrincipal,
    canonical_call_hash,
    principal_from_claims,
    verify_identity_token,
)
from threetears.core.security.pop import access_token_hash, verify_pop_proof
from threetears.core.security.proxy_assertion import TOOL_POP_LEDGER_UNAVAILABLE, TOOL_POP_LEDGER_UNAVAILABLE_MESSAGE
from threetears.nats import (
    MAX_UPDATE_BYTES,
    RELAY_UPDATE_BURST,
    RELAY_UPDATES_PER_SECOND,
    RESULT_ACK_TIMEOUT_SECONDS,
    IncomingMessage,
    NatsClientError,
    PublishError,
    RequestBusyError,
    RequestError,
    RequestFailedError,
    RawMessageCallback,
    RequestTimeoutError,
    Subject,
    Subjects,
    SubscriptionHandle,
    UpdateBudget,
    UpdateDrain,
    reply_subject_is_owned_by_agent,
    reply_subject_prefix_for_agent,
    requires_async_result,
    result_stream_name,
    updates_subject_is_owned_by_caller,
)
from threetears.observe import InflightRequestsGauge, clear_context, contain, counter, get_logger
from threetears.registry.auth import AgentToolAuthorizer, EndpointUsageEmitter, LimitGuard
from threetears.registry.catalog import ToolCatalog, ToolDefinition
from threetears.registry.config import get_call_timeout
from threetears.registry.routing import LeastConnectionsStrategy, RoutingStrategy

# the issuer the Hub stamps on identity tokens, and the clock-skew tolerance the proxy allows
# on the identity token's exp/iat. a constant for now; promote to config if operations need to
# tune it. the identity token is not single-use and feeds no replay guard.
#
# the POP proof's freshness window is not set here: how old a proof may be is
# `DEFAULT_PROOF_MAX_AGE`, and how far ahead of the proxy's clock its `iat` may be is
# `ISSUE_TIME_FUTURE_TOLERANCE`, both owned by `threetears.core.security.freshness`. whoever
# constructs the pop replay guard sizes it for that future tolerance, and :class:`CallProxy`
# refuses a guard that does not cover it.
_IDENTITY_ISSUER = "hub"
_IDENTITY_LEEWAY_SECONDS = 60

# how many times a durable result publish to the caller is retried before the answer is declared
# lost. by that point the tool has already run, so a transport blip must not cost the work; the
# caller has a deadline, so the retrying cannot be unbounded either. mirrors the pod-side pair.
_RESULT_DELIVERY_ATTEMPTS = 3
_RESULT_DELIVERY_RETRY_SECONDS = 2.0

if TYPE_CHECKING:
    from threetears.core.coordination.replay_guard import ReplayLedger
    from threetears.core.security import DelegatedTokenSigner, ProxyAssertionSigner

__all__ = [
    "CallProxy",
    "ProxyCallAccepted",
    "ProxyCallRequest",
    # RE-EXPORTED: ``threetears.core.tool_wire.CallResponse``, the pod's reply, under the name
    # this module has always published. the proxy forwards the reply in the shape the pod sent
    # it, so both hops share one class rather than two copies of one shape.
    "ProxyCallResponse",
]

log = get_logger(__name__)

#: tool calls served with no spend limit checked because the limit guard raised (Fork-2 fail-open).
#: any non-zero rate is a billing-store outage letting traffic run unmetered; alert on it.
_SPEND_LIMIT_UNCHECKED = counter(
    "threetears_registry_spend_limit_unchecked_total",
    description="tool calls served with no spend limit checked because the limit guard raised, by exception type",
    label_names=("exc_type",),
)


# ---------------------------------------------------------------------------
# Wire-format Pydantic models
# ---------------------------------------------------------------------------


_LEGACY_FLAT_IDENTITY_FIELDS: frozenset[str] = frozenset(
    {"conversation_id", "user_id", "customer_id", "correlation_id", "agent_id"}
)

#: the optional ``ProxyCallRequest`` fields the model omits from its serialized form when unset, so no sender --
#: whichever serializer it calls -- puts one on the wire as an explicit null. A registry released while the model still
#: forbade unknown keys refused a call carrying one outright; a tolerant reader ignores it.
_OMITTED_WHEN_UNSET: tuple[str, ...] = ("deadline_seconds", "input_schema_digest", "updates")


class ProxyCallRequest(TolerantWireModel):
    """incoming tool call request from a caller: an agent, a tool pod, or the hub.

    all per-call identity dimensions (conversation_id, user_id,
    customer_id, correlation_id, agent_id) ride as a single nested
    :class:`CallContext` under ``context`` and are forwarded to the
    target tool pod untouched. :class:`CallContext.agent_id` is the
    single source of truth for the originating agent identity -- the
    proxy reads it for authorization + routing decisions after
    deserialization, which happens at the same moment the context
    becomes available, so a separate top-level ``agent_id`` field was a
    duplicate representation and has been removed.

    :param tool_name: namespaced name of tool to invoke
    :ptype tool_name: str
    :param tool_version: version of tool to invoke
    :ptype tool_version: str
    :param arguments: tool input parameters
    :ptype arguments: dict[str, Any]
    :param context: unified identity + trace envelope forwarded
        verbatim to the tool pod. must be present and carry
        ``agent_id`` for the proxy to route the call; stateless
        utility calls still populate :class:`CallContext` even if only
        with ``agent_id`` + ``correlation_id``
    :ptype context: CallContext | None
    :param pop: proof-of-possession for THIS request on the agent→proxy
        hop (the caller signs over the request so a leaked identity
        token alone is unusable). the proxy verifies it on every call
        (enforce-only); a request without a valid pop is rejected
    :ptype pop: str | None
    :param result_subject: where to DELIVER the answer, for a call the
        agent has decided is too long to answer on the reply inbox.
        ``allow_responses`` belongs to the connection that received the
        request, and the credential refresh that keeps the registry
        authenticated is a reconnect, so a call spanning one connection
        lifetime cannot be answered on the inbox at all. when set, the
        proxy acknowledges immediately and publishes the
        :class:`ProxyCallResponse` here instead. it must name the
        caller's VERIFIED agent id -- the proxy refuses any other, which
        is what keeps its two-token wildcard publish grant from being a
        way to redirect one agent's result onto another's in-flight call
    :ptype result_subject: str | None
    :param deadline_seconds: how much time the AGENT has left for this
        call (§10.10, SR-G2). The one quantity in the chain no other
        party can compute: the tool's declared ``timeout_seconds`` and
        the pod's ``max_call_seconds`` are both static and already known
        downstream, while this is *this* caller's remaining patience.
        The proxy forwards it onto :attr:`CallRequest.deadline_seconds`
        clamped to its own wait, so a caller can shorten a call but never
        buy itself more time than the tool allows.

        The model is a tolerant reader (:class:`~threetears.core.wire.TolerantWireModel`), so a
        registry predating a field ignores it rather than refusing the call. An unset
        ``deadline_seconds`` is still omitted from every serialized form, whichever serializer
        the sender calls
    :ptype deadline_seconds: float | None
    :param input_schema_digest: the :attr:`DiscoverResultEntry.input_schema_digest`
        the caller was shown. When set, the call is routed ONLY to copies
        still serving that input schema, and refused
        ``TOOL_DEFINITION_CHANGED`` when copies are visible but none
        serves it -- the caller's view is stale and it should
        re-discover rather than send arguments shaped for a schema nobody
        serves. ``None`` routes exactly where discovery would show.
        Checked here and NEVER forwarded to the pod.

        A registry older than this field ignores it, so the call routes as discovery would
        show. The model omits it from every serialized form when unset
    :ptype input_schema_digest: str | None
    :param updates: the caller's request for the call's updates (progress and log entries) while it runs: its OWN
        updates subject (:meth:`threetears.nats.Subjects.tools_updates`, named with its verified id; any other is
        refused) and what it takes. The proxy relays the pod's updates there, bounded per call. ``None`` asks for
        none. A registry older than the field ignores it and the call runs with no updates; the model omits it from
        every serialized form when unset
    :ptype updates: CallUpdates | None
    """

    tool_name: str
    tool_version: str
    arguments: dict[str, Any]
    context: CallContext | None = None
    pop: str | None = None
    result_subject: str | None = None
    deadline_seconds: float | None = None
    input_schema_digest: str | None = None
    updates: CallUpdates | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_rollout_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """drop each :data:`_OMITTED_WHEN_UNSET` field from the serialized form when it is ``None``.

        :param handler: pydantic's default serializer
        :ptype handler: SerializerFunctionWrapHandler
        :return: the serialized fields
        :rtype: dict[str, Any]
        """
        data: dict[str, Any] = handler(self)
        for name in _OMITTED_WHEN_UNSET:
            if data.get(name) is None:
                data.pop(name, None)
        return data

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_flat_identity_fields(cls, data: Any) -> Any:
        """reject removed flat identity fields with a migration pointer.

        all legacy flat identity fields -- ``conversation_id``,
        ``user_id``, ``customer_id``, ``correlation_id``, and
        ``agent_id`` -- have moved onto :class:`CallContext`. callers
        sending any of them as top-level wire fields hit this rejector
        with a message naming the offender so the migration point is
        obvious.

        :param data: raw input dict (mode='before' runs pre-coercion)
        :ptype data: Any
        :return: unchanged input when no legacy fields are present
        :rtype: Any
        :raises ValueError: when any legacy flat identity field is
            present on the wire
        """
        if isinstance(data, dict):
            offending = sorted(_LEGACY_FLAT_IDENTITY_FIELDS & data.keys())
            if offending:
                fields_list = ", ".join(offending)
                raise ValueError(
                    f"legacy flat identity field(s) {fields_list} rejected on "
                    f"ProxyCallRequest; migrated to CallContext, see "
                    f"threetears.core.tool_wire.CallContext"
                )
        return data


class ProxyCallAccepted(BaseModel):
    """the immediate answer to a call the proxy will DELIVER rather than reply to.

    Mirrors the pod-side :class:`threetears.core.tool_wire.messages.CallAccepted` one hop up. Published on
    the agent's reply inbox before routing begins, while that publish is still guaranteed to work,
    so the agent can distinguish "the registry has your long call" from "no registry answered" -- a
    distinction its own retry and error handling depends on and that a silent long wait destroys.

    :param accepted: whether the proxy took the call and will publish to the delivery subject
    :ptype accepted: bool
    :param result_subject: the subject the answer will be published to; echoed so the caller can
        assert it matches the one it is waiting on
    :ptype result_subject: str | None
    :param error: why the call was refused, when ``accepted`` is false
    :ptype error: str | None
    """

    accepted: bool
    result_subject: str | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# CallProxy
# ---------------------------------------------------------------------------


class _CallRoute:
    """where one call's answer goes, as the dispatch learns it.

    the inbox until the call is accepted for durable delivery, the delivery subject after, so a
    fault the dispatch did not answer is answered where the agent is listening.

    :ivar delivery_subject: the durable subject the call was accepted for, or ``None`` while the
        agent still waits on its inbox
    :ivar context: the call's envelope once the request parses, echoed on a fault answer
    """

    def __init__(self) -> None:
        self.delivery_subject: Subject | None = None
        self.context: CallContext | None = None


class ProxyResultWaiter(Protocol):
    """what the proxy uses of a durable result waiter: one answer awaited, then closed.

    :class:`~threetears.nats.JetStreamResultWaiter` is one.
    """

    async def wait(self, *, timeout: timedelta) -> bytes:
        """the one answer, within ``timeout``."""
        ...

    async def close(self) -> None:
        """give up the waiter's consumer."""
        ...


class CallProxyTransport(Protocol):
    """what :class:`CallProxy` uses of its NATS client: the call subscription, the forward to a tool pod, the
    replies, and the durable result path. :class:`~threetears.nats.NatsClient` satisfies it, and so does an
    in-memory test double.
    """

    async def subscribe(
        self,
        *,
        subject: Subject | str | None = None,
        cb: RawMessageCallback | None = None,
        queue: str | None = None,
    ) -> SubscriptionHandle:
        """subscribe ``cb`` to ``subject`` in ``queue``."""
        ...

    async def unsubscribe(self, sub: SubscriptionHandle) -> None:
        """end a subscription."""
        ...

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta) -> bytes:
        """send raw bytes and await the raw reply."""
        ...

    async def publish_reply(self, *, reply_subject: str, message: BaseModel) -> None:
        """answer a request's reply subject with a model."""
        ...

    async def publish_raw(self, *, subject: Subject, payload: bytes) -> None:
        """publish raw bytes: a pod's update relayed to its caller."""
        ...

    async def jetstream_publish(self, *, subject: Subject, payload: bytes) -> None:
        """publish a durable result."""
        ...

    async def jetstream_result_waiter(
        self, *, subject: Subject, stream: str, wait_budget: timedelta
    ) -> ProxyResultWaiter:
        """open a waiter for the one answer on ``subject``."""
        ...


class CallProxy:
    """proxies tool calls from callers -- agents, tool pods, the hub -- to tool pods.

    subscribes to call subject with queue group for HA,
    validates tool availability in catalog, selects endpoint
    via configurable routing strategy, tracks in-flight call
    counts, and forwards calls via NATS request-reply.
    """

    def __init__(
        self,
        catalog: ToolCatalog,
        authorizer: AgentToolAuthorizer,
        pop_replay_guard: "ReplayLedger",
        limit_guard: LimitGuard,
        namespace: str = "3tears",
        timeout: float | None = None,
        routing_strategy: RoutingStrategy | None = None,
        jwks_provider: Callable[[], dict[str, Any]] | None = None,
        jwks_refresh: Callable[[], Awaitable[bool]] | None = None,
        proxy_signer: "ProxyAssertionSigner | None" = None,
        usage_emitter: EndpointUsageEmitter | None = None,
        inflight_gauge: InflightRequestsGauge | None = None,
        delegated_signer: DelegatedTokenSigner | None = None,
    ) -> None:
        """initialize call proxy.

        platform-auth is now ENFORCE-ONLY: every dispatch verifies the Hub-issued identity
        token and the per-call proof-of-possession unconditionally and re-stamps the verified
        identity onto the request; a call that fails either gate is rejected (fail-closed). There
        is no off/warn ladder and no inert path.

        :param catalog: tool catalog for tool lookup
        :ptype catalog: ToolCatalog
        :param authorizer: agent tool authorizer for access control;
            REQUIRED. every tool dispatch is gated through the
            authorizer — no silent-bypass path. dev/test callers pass
            :class:`AllowAllAuthorizer` /
            :class:`DenyAllAuthorizer`; production wires
            :class:`RbacEvaluatorAuthorizer`
        :ptype authorizer: AgentToolAuthorizer
        :param pop_replay_guard: records each pop nonce for single-use enforcement; REQUIRED.
            without it a captured pop could be replayed verbatim for the same call body within the
            iat freshness window, so the enforce-only proxy must always carry one. It must be
            sized for a verifier future tolerance of at least
            :data:`~threetears.core.security.ISSUE_TIME_FUTURE_TOLERANCE`, which is how far ahead
            of its clock the proxy accepts a pop ``iat``
        :ptype pop_replay_guard: ReplayLedger
        :param limit_guard: pre-call spend gate; REQUIRED. every tool dispatch is
            gated through the limit guard after the pop check and before catalog
            routing -- no silent-bypass path, same discipline as ``authorizer``. the
            money path FAILS OPEN (Fork-2): the proxy denies only on a returned
            :class:`LimitDecision(allowed=False)`; a guard that RAISES or is
            unreachable makes the proxy SERVE the call with no spend limit checked,
            so a billing-infra outage never bricks tool traffic. each such call is
            counted on ``threetears_registry_spend_limit_unchecked_total`` and logged
            at ERROR, so the outage is visible. dev/test callers pass
            :class:`AllowAllLimitGuard` / :class:`DenyAllLimitGuard`; production wires
            the counter-backed ``KvCallLimitGuard`` (gu-task-15a)
        :ptype limit_guard: LimitGuard
        :param namespace: NATS subject namespace prefix
        :ptype namespace: str
        :param timeout: default timeout in seconds for forwarded NATS requests.
            sourced from THREETEARS_REGISTRY_CALL_TIMEOUT env var if not provided.
        :ptype timeout: float | None
        :param routing_strategy: endpoint selection strategy (defaults to least-connections)
        :ptype routing_strategy: RoutingStrategy | None
        :param jwks_provider: zero-arg callable returning the current Hub
            JWKS (the public keys the identity token is verified against).
            ``None`` makes every verification fail-closed (the call is rejected). The
            provider's contract is to return a JWKS dict
        :ptype jwks_provider: Callable[[], dict[str, Any]] | None
        :param jwks_refresh: optional zero-arg coroutine that triggers ONE
            immediate, debounced + rate-limited Hub JWKS refresh and returns
            whether it ran (typically :meth:`CachedHubJwksProvider.refresh_now`).
            When a token verification fails because the cached JWKS holds no key
            for the token's ``kid`` (a Hub re-key the cache has not caught up to),
            ``_verify_identity`` calls this ONCE and re-verifies, so a valid token
            signed under a freshly-rotated key self-heals on the first such failure
            rather than after a full steady refresh interval. ``None`` (the only
            shape dev/test callers wire, with a static JWKS) disables the reactive
            path -- verification stays fail-closed against the supplied JWKS
        :ptype jwks_refresh: Callable[[], Awaitable[bool]] | None
        :param proxy_signer: signs a proxy->pod assertion onto each forwarded call so the pod can
            verify the call came from the proxy, for this body, once; ``None`` leaves the call
            unsigned (the binding is inert until the proxy key is provisioned)
        :ptype proxy_signer: ProxyAssertionSigner | None
        :param delegated_signer: mints each forwarded call a delegated token for its pod, bound to
            the pod's key, the call's deadline and the doors a call may reach; ``None`` mints none,
            and the pod keeps acting with the caller's own tokens until the doors' windows close.
            Wired without a ``jwks_provider``, a declaring pod keeps the agent's token beside the
            delegation; that allowance is deprecated (a ``DeprecationWarning`` at construction) and
            is removed in a future minor release, after which the token is withheld as for an unreadable JWKS
        :ptype delegated_signer: DelegatedTokenSigner | None
        :param usage_emitter: post-call usage-emit seam; ``None`` (the safe default)
            emits nothing. when present, the proxy calls
            :meth:`EndpointUsageEmitter.emit` fire-and-forget after the tool pod
            replies (both request args + response content in hand) -- an emit failure
            is caught and logged and NEVER affects the reply. this is the slot the hub
            fills with its concrete SDK-typed emitter (gu-task-16); 3tears holds only
            the protocol + the slot
        :ptype usage_emitter: EndpointUsageEmitter | None
        :param inflight_gauge: leak-safe prometheus in-flight-requests gauge
            bracketed around every :meth:`_process_call` so KEDA's prometheus
            scaler can autoscale registry replicas on aggregate in-flight tool-
            call load. the registry server owns the one gauge (on the registry
            it serves through the HealthServer's ``/metrics`` route) and passes
            it here; ``None`` (tests / standalone) self-provisions a private
            gauge so the bracket is always live
        :ptype inflight_gauge: InflightRequestsGauge | None
        :raises ValueError: when ``pop_replay_guard`` is sized for a smaller verifier future
            tolerance than :data:`~threetears.core.security.ISSUE_TIME_FUTURE_TOLERANCE`
        """
        self._catalog = catalog
        self._namespace = namespace
        self.timeout = timeout if timeout is not None else get_call_timeout()
        self._authorizer = authorizer
        self._limit_guard = limit_guard
        self._usage_emitter = usage_emitter
        self._routing_strategy: RoutingStrategy = routing_strategy or LeastConnectionsStrategy()
        self._jwks_provider = jwks_provider
        self._jwks_unreadable_logged = False
        self._jwks_refresh = jwks_refresh
        self._proxy_signer = proxy_signer
        self._delegated_signer = delegated_signer
        if delegated_signer is not None and jwks_provider is None:
            message = (
                "CallProxy has a delegated_signer but no jwks_provider, so a pod that declares it proves "
                "the delegation still receives the agent's token; this allowance is removed in a future minor "
                "release, after which the token is withheld as it is for an unreadable or empty JWKS"
            )
            warnings.warn(message, DeprecationWarning, stacklevel=2)
            log.warning(message)
        # a guard sized for a smaller future tolerance than this proxy accepts would let a replayed
        # proof stamped at the edge through its wipe check; refuse it here, at startup.
        pop_replay_guard.require_covers(ISSUE_TIME_FUTURE_TOLERANCE)
        self._pop_replay_guard = pop_replay_guard
        self._inflight_gauge = inflight_gauge or InflightRequestsGauge("threetears_registry_inflight_requests")
        self._nc: CallProxyTransport | None = None
        self._sub: SubscriptionHandle | None = None
        # one strong reference per in-flight call (asyncio holds tasks weakly), keyed by a uuid per call
        self._active_tasks = KeyedTaskRegistry()

    @property
    def subscription_active(self) -> bool:
        """whether the tool-call subscription is currently bound.

        readiness signal: a registry replica not subscribed to
        ``{ns}.tools.call`` routes nothing, so it must leave rotation. a
        restart would not fix an underlying NATS outage, so this is readiness
        rather than liveness.

        ``True`` between a successful :meth:`start` and :meth:`stop`.

        :return: true while the tool-call subject is subscribed
        :rtype: bool
        """
        return self._sub is not None

    async def start(self, nc: CallProxyTransport) -> None:
        """start listening for tool call requests.

        DQ-B7 queue-group note: ``queue="registry"`` makes
        ``{ns}.tools.call`` load-balance across registry replicas so
        each agent call is handled by exactly one replica. each
        replica's local routing strategy then selects an endpoint
        from the shared catalog.

        the pop replay guard is bound first, before the call subject is subscribed. after a
        broker restart the guard refuses every proof issued before its bucket's creation time
        plus its reach, and the bucket is created by whoever opens it first; left to the first
        call, that call creates it and is refused as a replay it is not. binding here puts the
        creation time before any proof this replica can receive.

        :param nc: connected canonical NATS wrapper client, or anything with the surface the proxy uses
        :ptype nc: CallProxyTransport
        :return: nothing
        :rtype: None
        :raises threetears.nats.KvError: when the pop nonce bucket cannot be opened
        """
        self._nc = nc
        await self._pop_replay_guard.bind()
        subject = Subjects.tools_call()
        # sender-posture: verified-token -- hub identity token plus a proof of possession checked against a nonce ledger
        self._sub = await nc.subscribe(
            subject=subject,
            queue="registry",
            cb=self.handle_call,
        )
        log.info(
            "call proxy started",
            extra={"extra_data": {"subject": subject.path, "timeout": self.timeout}},
        )

    async def stop(self) -> None:
        """stop listening and drain in-flight tool call tasks."""
        if self._sub is not None and self._nc is not None:
            await self._nc.unsubscribe(self._sub)
            self._sub = None
        if self._active_tasks:
            log.info(
                "draining in-flight tool call tasks",
                extra={"extra_data": {"count": len(self._active_tasks)}},
            )
            await self._active_tasks.drain()
        log.info("call proxy stopped")

    async def handle_call(self, msg: IncomingMessage) -> None:
        """public NATS-subject handler that dispatches a tool call.

        bound by :meth:`start` as the ``cb`` callback on
        ``{namespace}.tools.call``. tests exercise this surface
        directly; the name + single-``msg`` shape are part of the
        stability contract.

        spawns _process_call as concurrent task so the NATS
        subscription callback returns immediately, allowing
        parallel processing of multiple tool call requests.

        :param msg: incoming wrapper envelope containing call request
        :ptype msg: IncomingMessage
        """
        key = uuid7()
        task = asyncio.create_task(self._process_call(msg))
        self._active_tasks.register(key, task)
        task.add_done_callback(functools.partial(self._call_finished, key))

    def _call_finished(self, key: UUID, task: "asyncio.Task[None]") -> None:
        """forget a finished call task.

        a fault that ended it was recorded by :meth:`_process_call`, with the call's identity, before
        it propagated. nothing awaits a call task while the proxy runs, so the fault is retrieved here
        rather than reported a second time, without that identity, as asyncio's "exception was never
        retrieved".

        :param key: the call's key in the in-flight registry
        :ptype key: UUID
        :param task: the finished call task
        :ptype task: asyncio.Task[None]
        """
        self._active_tasks.discard(key, task)
        if not task.cancelled():
            task.exception()

    async def _process_call(self, msg: IncomingMessage) -> None:
        """process tool call request concurrently.

        validates tool exists, selects endpoint via routing strategy,
        tracks in-flight count, forwards call to tool pod, and
        returns result transparently. :attr:`CallContext.agent_id` is
        the single source of truth for routing / authorization; a
        missing context or missing ``context.agent_id`` surfaces as a
        ``MALFORMED_REQUEST`` response with a pointer to the rename.
        binds the canonical logging context tags (``cid``/``conv``/
        ``user``/``agent``/``customer``) from the inbound
        :class:`CallContext` for the duration of the dispatch so every
        log line in this handler and its callees renders with those
        tags; cleared in ``finally`` to avoid bleeding identifiers
        across concurrently-handled calls on the same asyncio task.
        a fault nothing inside answered is logged with those tags,
        answered ``REGISTRY_INTERNAL_ERROR`` where the agent is
        listening, and re-raised.

        :param msg: incoming NATS message containing call request
        :ptype msg: Any
        :raises RuntimeError: when invoked before ``start`` connects NATS
        """
        route = _CallRoute()
        try:
            if self._nc is None:
                raise RuntimeError("_process_call invoked before NATS connected")
            # bracket the whole dispatch in the in-flight gauge: increment on entry,
            # decrement on exit even when dispatch raises (try/finally inside
            # ``track``), so KEDA's prometheus scaler reads the true concurrent-call
            # count and a failed call never strands the counter above baseline.
            with self._inflight_gauge.track():
                await self._parse_and_dispatch(msg, route)
        except Exception as exc:
            # every failure the dispatch expects is answered inside it, so what reaches here was not
            # answered: a registry bug, or the transport failing as it answered. it is recorded here,
            # while the call's log tags are still bound, the agent is answered rather than left to
            # wait out its own deadline, and it propagates.
            log.error("tool call failed inside the registry (%s)", type(exc).__name__, exc_info=exc)
            await self._answer_fault(msg, route)
            raise
        finally:
            clear_context()

    async def _parse_and_dispatch(self, msg: IncomingMessage, route: _CallRoute) -> None:
        """parse the call, answer one that does not parse, and dispatch one that does.

        :param msg: incoming NATS message containing call request
        :ptype msg: IncomingMessage
        :param route: where the call is answered, filled in as the dispatch learns it
        :ptype route: _CallRoute
        """
        assert self._nc is not None
        try:
            request = ProxyCallRequest.model_validate_json(msg.data)
        except ValidationError as exc:
            contain(exc, log=log, what="malformed call request")
            response = ProxyCallResponse(
                success=False,
                content="",
                error=f"malformed call request: {exc}",
                error_code="MALFORMED_REQUEST",
            )
            if msg.reply_subject is not None:
                await self._nc.publish_reply(
                    reply_subject=msg.reply_subject,
                    message=response,
                )
            return

        bind_log_context(request.context)
        route.context = request.context
        await self._dispatch_call(request, msg, route)

    async def _answer_fault(self, msg: IncomingMessage, route: _CallRoute) -> None:
        """tell the agent the registry failed its call, where the agent is listening.

        the fault being answered propagates whatever happens here, so a failure to answer it is
        recorded, not raised in its place.

        :param msg: incoming NATS message containing call request
        :ptype msg: IncomingMessage
        :param route: where the call is answered
        :ptype route: _CallRoute
        """
        if self._nc is None:
            return
        fault = ProxyCallResponse(
            success=False,
            content="",
            error="the registry failed while handling this call; the tool may or may not have run",
            error_code="REGISTRY_INTERNAL_ERROR",
            context=route.context,
        )
        try:
            await self._answer(msg, fault, route.delivery_subject)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the original fault still propagates; this records that the agent was not told
            contain(exc, log=log, what="the registry could not answer a call it failed", level="error")

    def _load_jwks(self) -> dict[str, Any]:
        """fetch the current Hub JWKS via the injected provider, converting ANY provider

        failure into an :class:`IdentityTokenError`. Once the provider is Hub-backed it may be a
        network fetch and can raise far beyond the verification exceptions (ConnectionError,
        TimeoutError, ...). Converting here keeps a flaky provider from ESCAPING verification
        and hanging the call: it becomes a well-typed verification failure that fails the call
        closed -- always a response, never a silent hang. The failure is logged (not
        swallowed) before being re-raised.
        """
        assert self._jwks_provider is not None  # guarded by the caller
        try:
            return self._jwks_provider()
        except Exception as exc:
            # the provider is external (a network fetch once Hub-wired); we cannot enumerate its
            # failure modes, and any of them means "cannot verify" -> fail to a response. log the
            # exception MESSAGE (str(exc)) alongside its type so a provider-unavailable failure is
            # distinguishable in the log from a token/JWKS-shape failure (the message is a structural
            # reason, never token or key material).
            log.warning(
                "JWKS provider failed during identity verification",
                extra={"extra_data": {"reason": type(exc).__name__, "detail": str(exc)}},
            )
            raise IdentityTokenError(f"JWKS provider unavailable ({type(exc).__name__})") from exc

    async def _verify_token_reactively(self, token: str, *, refreshed: list[bool]) -> "IdentityClaims":
        """verify a Hub token against the cached JWKS; on a kid-not-in-cache miss, refresh once + retry.

        The reactive self-heal for a Hub re-key: :func:`verify_identity_token` raises the distinct
        :class:`IdentityKeyNotFoundError` when the cached JWKS holds no key for the token's ``kid``
        (the Hub rotated, or the cache is stale after a Hub pod move). That -- and ONLY that -- is
        recoverable, so this triggers one immediate :attr:`_jwks_refresh` and re-verifies. An expired
        / bad-signature / malformed token raises the BASE :class:`IdentityTokenError`, which is NOT
        caught here, so it never provokes a Hub fetch -- a flood of bad tokens cannot be turned into a
        Hub stampede. The refresh is fired at most ONCE per verify-path call (``refreshed`` is shared
        across the handshake + user-assertion verifications), and :meth:`refresh_now` is itself
        debounced + rate-limited, so the two layers together bound Hub load.

        :param token: the compact-JWS identity token to verify
        :ptype token: str
        :param refreshed: a single-element mutable flag, shared across this call's verifications, so
            the reactive refresh fires at most once even if both tokens miss the cache
        :ptype refreshed: list[bool]
        :return: the verified identity claims
        :rtype: IdentityClaims
        :raises IdentityTokenError: when the token cannot be verified (after the at-most-one refresh)
        """
        try:
            return verify_identity_token(
                token, jwks=self._load_jwks(), issuer=_IDENTITY_ISSUER, leeway_seconds=_IDENTITY_LEEWAY_SECONDS
            )
        except IdentityKeyNotFoundError:
            if self._jwks_refresh is None or refreshed[0]:
                raise  # no reactive trigger wired, or we already refreshed once this call -> reject
            refreshed[0] = True
            await self._jwks_refresh()
            return verify_identity_token(
                token, jwks=self._load_jwks(), issuer=_IDENTITY_ISSUER, leeway_seconds=_IDENTITY_LEEWAY_SECONDS
            )

    async def _verify_identity(
        self, request: "ProxyCallRequest"
    ) -> tuple["ProxyCallRequest", "ProxyCallResponse | None", VerifiedPrincipal | None]:
        """verify the Hub-issued identity token and re-stamp the VERIFIED identity.

        the heart of the platform-auth fix: authorization + forwarding must act on an
        authenticated identity, not the self-asserted envelope. on success the verified
        ``agent_id`` (``= token.sub``), ``user_id``, and ``customer_id`` overwrite whatever the
        envelope claimed; the envelope's claimed identity is discarded.

        verification is UNCONDITIONAL and fail-closed (caller guarantees ``request.context`` and
        ``context.agent_id`` present): verify; on success return the re-stamped request; on ANY
        failure return ``(request, <IDENTITY_REFUSED response>, None)`` so the dispatcher
        rejects the call without forwarding. there is no off/warn passthrough -- a call the proxy
        cannot authenticate never reaches the tool pod on the self-asserted envelope.

        the third value is the principal the token names, read ONCE through
        :func:`~threetears.core.security.principal_from_claims` and carried whole to the
        authorizer and the assertion mint, so neither reconstructs the principal's kind from the
        re-stamped customer on its own. a tool pod's token carries the platform customer
        sentinel in place of a customer UUID, because a tool pod has no customer; it is read as
        ``customer_id=None`` plus the tool-pod kind. any other non-UUID customer claim still fails
        closed -- the sentinel is the one value the hub mints on purpose, and a garbage claim is
        a malformed token, not a platform principal. a tool pod presenting a user assertion is
        refused outright: a pod acts on nobody's behalf, so an assertion on a pod token is
        malformed by definition, whatever customer it was minted for.

        :param request: the parsed call request (its context carries the identity token)
        :ptype request: ProxyCallRequest
        :return: ``(possibly re-stamped request, error response or None, the verified
            principal or None)``. a non-None response means the caller must reject the call
            without dispatching, and the principal is ``None`` exactly then
        :rtype: tuple[ProxyCallRequest, ProxyCallResponse | None, VerifiedPrincipal | None]
        """
        context = request.context
        assert context is not None  # guaranteed by the caller's agent_id presence check
        # shared across the handshake + user-assertion verifications so the reactive Hub refresh
        # (on a kid-not-in-cache miss) fires at most ONCE per dispatch, not once per token.
        refreshed = [False]
        try:
            token = context.identity_token
            if token is None:
                raise IdentityTokenError("identity token absent from call context")
            if self._jwks_provider is None:
                raise IdentityTokenError("no JWKS provider configured for identity verification")
            claims = await self._verify_token_reactively(token, refreshed=refreshed)
            # the VERIFIED handshake identity. these UUID conversions live INSIDE the try so a
            # malformed-but-signed non-UUID claim fails closed (IDENTITY_REFUSED) rather
            # than escaping as an uncaught ValueError. user_id DEFAULTS to the handshake token's:
            # ``None`` for an agent handshake token (one per pod; it CANNOT carry the per-turn
            # user), the system principal for a hub-originated call. the bound user-assertion below
            # may override it with the per-turn verified user.
            # the ONE reading of who the token names. a tool pod's token carries the platform
            # sentinel where a customer UUID would be, because ``tool_pods`` has no customer: it
            # is read as NO customer plus the tool-pod kind, and a non-UUID claim that is not the
            # sentinel still fails closed on the UUID parse inside this try.
            principal = principal_from_claims(claims)
            agent_id_value = principal.principal_id
            customer_id_value = principal.customer_id
            user_id_value: UUID | None = UUID(claims.user_id) if claims.user_id is not None else None
        except (IdentityTokenError, ValueError, KeyError, TypeError) as exc:
            reason = type(exc).__name__
            extra = {
                "extra_data": {
                    "tool_name": request.tool_name,
                    "reason": reason,
                    # log the exception MESSAGE too (the structural failure reason -- "no JWKS key
                    # matches the token kid" vs "token expired" vs "token absent"), so a stale-JWKS
                    # failure is distinguishable from an expired-token failure in production (the gap
                    # that masked the datasource failure). str(exc) is never token or key material.
                    "detail": str(exc),
                    "correlation_id": _correlation_id_str(request),
                }
            }
            log.warning("identity verification failed; rejecting call", extra=extra)
            return request, _identity_refused(context), None

        if principal.is_tool_pod:
            # the decision tier: a signed claim was read as "platform principal, no customer",
            # and the operator reading a dispatch has to be able to see that from a line rather
            # than from the ABSENCE of a customer tag. never token or key material.
            log.info(
                "identity verified as a platform principal; customer claim read as none",
                extra={
                    "extra_data": {
                        "agent_id": str(principal.principal_id),
                        "tool_name": request.tool_name,
                        "correlation_id": _correlation_id_str(request),
                    }
                },
            )
            if context.user_identity_token:
                # a pod acts on nobody's behalf, so an assertion on a pod token is malformed by
                # definition -- refused here at the sink, not left to the customer-binding check
                # below, which compares claim strings and would admit one minted with the sentinel.
                log.warning(
                    "user-assertion presented on a tool pod token; rejecting call",
                    extra={
                        "extra_data": {
                            "tool_name": request.tool_name,
                            "reason": "IdentityTokenError",
                            "detail": "a tool pod acts on nobody's behalf; a user assertion on a pod token is malformed",
                            "correlation_id": _correlation_id_str(request),
                        }
                    },
                )
                return request, _identity_refused(context), None

        # the verified user identity DEFAULTS to the handshake token's user_id: ``None`` for an
        # agent handshake token (one per pod; it CANNOT carry the per-turn user), the system
        # principal for a hub-originated call. a user-driven turn's tool call ALSO carries a
        # Hub-minted, cnf-LESS user-assertion (``context.user_identity_token``) holding the
        # per-turn VERIFIED user_id. verify it against the SAME issuer/JWKS and BIND it to the
        # handshake token -- the assertion's ``sub`` and ``customer_id`` MUST match the handshake
        # token's -- so a user-assertion minted for agent A (customer X) cannot be replayed under
        # agent B (or customer Y); AND bind it to the conversation -- the assertion's
        # ``conversation_id`` MUST equal the inbound call's -- so a captured assertion cannot be
        # replayed into a DIFFERENT conversation. on ANY failure the call is rejected fail-closed;
        # the verified user_id then re-stamps ``context.user_id`` below, so RBAC evaluates an
        # AUTHENTICATED user.
        #
        # SECURITY (the user-assertion is cnf-LESS, because the Hub cannot know the target pod's
        # holder key at mint time -- a single per-turn token, bound to no pod -- so unlike the
        # handshake token it is NOT proof-of-possession bound). a user-assertion captured off the bus
        # is contained by three bindings: (1) connection auth (only an authenticated pod can reach
        # the tools.call subject at all); (2) the sub+customer binding below (a captured assertion is
        # usable only under its own agent+customer, never to impersonate a user to a DIFFERENT
        # agent); and (3) CONVERSATION-BINDING below (the assertion carries the conversation_id it was
        # minted for, and the call is rejected unless the inbound CallContext.conversation_id matches)
        # -- so a captured assertion cannot be replayed into a DIFFERENT conversation (acting as the
        # user where they are not, or after they have left), only into the SAME conversation it was
        # minted for, where that user legitimately is and this agent legitimately serves. a
        # generous-but-bounded TTL bounds the in-conversation window to roughly one turn.
        #
        # ``user_id_value`` was seeded from the handshake token inside the try above (so a malformed
        # claim fails closed); the bound user-assertion below may override it.
        # a present, NON-EMPTY user-assertion triggers verify + bind. an empty string is treated as
        # ABSENT (the user_id stays the handshake token's) -- a caller that builds the envelope
        # without a user-assertion must never trip a fail-closed deny on the empty value.
        user_assertion = context.user_identity_token
        if user_assertion:
            try:
                user_claims = await self._verify_token_reactively(user_assertion, refreshed=refreshed)
                if user_claims.sub != claims.sub or user_claims.customer_id != claims.customer_id:
                    raise IdentityTokenError(
                        "user-assertion not bound to the handshake identity (sub/customer mismatch)"
                    )
                if user_claims.user_id is None:
                    raise IdentityTokenError("user-assertion carries no user_id")
                # CONVERSATION-BINDING: the assertion must carry the conversation_id it was minted
                # for, and it must equal this call's. a user-driven turn ALWAYS mints with a
                # conversation_id, so an assertion lacking one is a denial -- never a check the
                # caller can skip by omitting it. a mismatch (or a call with no conversation_id at
                # all, when the assertion carries one) is the cross-conversation replay this gate
                # closes. ``context.conversation_id`` is a UUID; stringify to compare against the
                # wire-string claim.
                if user_claims.conversation_id is None:
                    raise IdentityTokenError("user-assertion carries no conversation_id")
                if context.conversation_id is None or str(context.conversation_id) != user_claims.conversation_id:
                    raise IdentityTokenError(
                        "user-assertion conversation_id does not match the call (cross-conversation replay)"
                    )
                user_id_value = UUID(user_claims.user_id)
            except (IdentityTokenError, ValueError, KeyError, TypeError) as exc:
                reason = type(exc).__name__
                extra = {
                    "extra_data": {
                        "tool_name": request.tool_name,
                        "reason": reason,
                        # the structural failure reason (binding mismatch vs cross-conversation
                        # replay vs expired/absent assertion), never token or key material.
                        "detail": str(exc),
                        "correlation_id": _correlation_id_str(request),
                    }
                }
                log.warning("user-assertion verification failed; rejecting call", extra=extra)
                return request, _identity_refused(context), None

        verified_context = context.model_copy(
            update={
                "agent_id": agent_id_value,
                "user_id": user_id_value,
                "customer_id": customer_id_value,
            }
        )
        return request.model_copy(update={"context": verified_context}), None, principal

    async def _verify_pop(self, request: "ProxyCallRequest") -> "ProxyCallResponse | None":
        """verify the per-call proof-of-possession against the token's holder-key binding.

        Self-contained: re-verifies the identity token to obtain a TRUSTED ``cnf`` thumbprint, then
        checks the request's pop proves possession of that key for THIS token (``ath``) + THIS call
        body (``bh``) + is fresh + single-use (the ``jti`` is recorded in the replay guard). So a
        leaked token alone -- without the holder private key -- cannot be replayed.

        verification is UNCONDITIONAL and fail-closed: on ANY failure (absent/invalid token, no
        ``cnf`` holder binding, absent/invalid pop, spliced body, or a nonce the replay guard has
        already seen) the call is rejected with a TOOL_POP_UNVERIFIED response. the replay guard is
        always present (required at construction), so a captured pop can never be replayed verbatim.

        :param request: the identity-verified call request (its context carries the token + pop)
        :ptype request: ProxyCallRequest
        :return: an error response when the call must be rejected, else ``None``
        :rtype: ProxyCallResponse | None
        """
        context = request.context
        assert context is not None  # guaranteed by the caller's agent_id presence check
        try:
            token = context.identity_token
            if token is None:
                raise IdentityTokenError("identity token absent; cannot verify pop")
            if self._jwks_provider is None:
                raise IdentityTokenError("no JWKS provider configured for pop verification")
            claims = verify_identity_token(
                token,
                jwks=self._load_jwks(),
                issuer=_IDENTITY_ISSUER,
                leeway_seconds=_IDENTITY_LEEWAY_SECONDS,
            )
            if claims.cnf is None:
                raise IdentityTokenError("identity token carries no cnf holder binding")
            if request.pop is None:
                raise IdentityTokenError("pop proof absent from request")
            body_hash = canonical_call_hash(
                request.tool_name,
                request.arguments,
                str(context.correlation_id) if context.correlation_id is not None else None,
            )
            proof = verify_pop_proof(
                request.pop,
                expected_jkt=claims.cnf,
                access_token_hash=access_token_hash(token),
                body_hash=body_hash,
                max_age=DEFAULT_PROOF_MAX_AGE,
                # the SAME value the constructor checked the replay guard against: a proof
                # accepted from further ahead than the guard was sized for could be replayed
                # past its wipe check.
                future_tolerance=ISSUE_TIME_FUTURE_TOLERANCE,
            )
        except (IdentityTokenError, ValueError, KeyError, TypeError) as exc:
            return self._pop_unverified(request, exc)
        # outside the verification's catch: the ledger's own failure is a NatsClientError, and
        # anything else it raises (a timezone-naive issue time, a bug) is ours, not a bad proof.
        try:
            fresh = await self._pop_replay_guard.record_unique(proof.jti, issued_at=proof.issued_at)
        except NatsClientError as exc:
            # the ledger failing fails the check closed, with a reply
            contain(
                exc,
                log=log,
                what="tool call refused: the proof-of-possession replay ledger could not be reached, so the "
                "proof could not be checked and the call is denied; check the registry's NATS connection "
                "and its grant on the pop nonce bucket",
                extra={
                    "tool_name": request.tool_name,
                    "correlation_id": _correlation_id_str(request),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                level="error",
            )
            return self._pop_ledger_unavailable(request)
        if not fresh:
            return self._pop_unverified(request, IdentityTokenError("pop nonce replay"))
        return None

    def _pop_unverified(self, request: "ProxyCallRequest", exc: Exception) -> "ProxyCallResponse":
        """log a pop that did not verify and build its ``TOOL_POP_UNVERIFIED`` refusal.

        :param request: the call request whose pop failed
        :ptype request: ProxyCallRequest
        :param exc: why it failed; its type is the reply's reason and its message stays in the log
        :ptype exc: Exception
        :return: the refusal
        :rtype: ProxyCallResponse
        """
        reason = type(exc).__name__
        extra = {
            "extra_data": {
                "tool_name": request.tool_name,
                "reason": reason,
                # the structural pop-failure reason (absent token/pop, no cnf binding, spliced
                # body, replayed nonce), never token or key material.
                "detail": str(exc),
                "correlation_id": _correlation_id_str(request),
            }
        }
        log.warning("pop verification failed; rejecting call", extra=extra)
        return ProxyCallResponse(
            success=False,
            content="",
            error=f"pop verification failed ({reason})",
            error_code="TOOL_POP_UNVERIFIED",
            context=request.context,
        )

    async def _dispatch_call(
        self,
        request: "ProxyCallRequest",
        msg: IncomingMessage,
        route: _CallRoute,
    ) -> None:
        """body of :meth:`_process_call` after the logging-context bind.

        kept separate so the ``try``/``finally`` wrapping the
        :func:`bind_log_context` / :func:`clear_context` pair stays
        shallow; the operational flow lives here untouched. the gate
        order is verify-identity -> verify-pop -> **limit-guard** ->
        authorizer -> catalog -> route: the spend gate sits immediately
        after pop and immediately before the authorizer so a
        spend-denied call never consumes a catalog lookup, while an
        unauthorized-for-the-tool call still gets ``TOOL_NOT_AUTHORIZED``
        rather than a spend error. the limit gate is the ONE fail-OPEN
        gate (a guard that raises serves the call); every other gate is
        fail-CLOSED. routing narrows the entry's endpoints to the ones the
        verified caller may use (an agent's in-process endpoint only for
        that agent, a Tool Pod's for everyone) before the strategy picks
        one, and failover stays inside that set. after a successful
        forward the post-call usage-emit seam fires fire-and-forget.

        :param request: parsed + identity-bound call request
        :ptype request: ProxyCallRequest
        :param msg: incoming wrapper envelope (for reply subject)
        :ptype msg: IncomingMessage
        :param route: set to the delivery subject once the call is accepted for durable delivery,
            so the supervisor answers a fault where the agent is listening
        :ptype route: _CallRoute
        :return: nothing; response is published to ``msg.reply_subject``
            by each branch below
        :rtype: None
        """
        assert self._nc is not None
        if request.context is None or request.context.agent_id is None:
            response = ProxyCallResponse(
                success=False,
                content="",
                error=("ProxyCallRequest received without context.agent_id; cannot route"),
                error_code="MALFORMED_REQUEST",
                context=request.context,
            )
            if msg.reply_subject is not None:
                await self._nc.publish_reply(
                    reply_subject=msg.reply_subject,
                    message=response,
                )
            log.warning(
                "proxy call missing agent_id in context",
                extra={
                    "extra_data": {
                        "tool_name": request.tool_name,
                        "correlation_id": _correlation_id_str(request),
                    }
                },
            )
            return

        # verify the Hub-issued identity token and re-stamp the VERIFIED identity onto the
        # request BEFORE authorization + forwarding, so RBAC and the tool pod act on an
        # authenticated identity rather than the self-asserted envelope. unconditional + fail-closed.
        verified_request, identity_error, principal = await self._verify_identity(request)
        if identity_error is not None or principal is None:
            if msg.reply_subject is not None and identity_error is not None:
                await self._nc.publish_reply(
                    reply_subject=msg.reply_subject,
                    message=identity_error,
                )
            return
        if verified_request is not request:
            request = verified_request
            bind_log_context(request.context)  # refresh log tags with the verified identity
        assert request.context is not None  # held by the agent_id check; re-narrow after re-stamp

        # verify the per-call proof-of-possession: the caller must prove it holds the key the token
        # is bound to (cnf), for THIS token + THIS body, once. self-contained (re-verifies the token
        # for a trusted cnf). unconditional + fail-closed, same as identity verification above.
        pop_error = await self._verify_pop(request)
        if pop_error is not None:
            if msg.reply_subject is not None:
                await self._nc.publish_reply(
                    reply_subject=msg.reply_subject,
                    message=pop_error,
                )
            return

        # log-border stringification of identity dimensions; the
        # ProxyCallResponse echoes the whole context so these string
        # forms are for log records only. user_id rides on the same
        # CallContext envelope (context-task-01) and is plumbed to
        # the authorizer so rbac-evaluator implementations can
        # resolve user-side grants; ``None`` when the dispatch
        # carries no user identity.
        correlation_id_log = _correlation_id_str(request)
        agent_id_log = str(request.context.agent_id)
        user_id_log: str | None = str(request.context.user_id) if request.context.user_id is not None else None
        customer_id_log: str | None = (
            str(request.context.customer_id) if request.context.customer_id is not None else None
        )

        # Where this call's answer goes. Resolved HERE -- after identity verification, before any
        # routing -- because the check that makes it safe is against the VERIFIED agent id that
        # ``_verify_identity`` just re-stamped, never the one the envelope claimed. The registry holds
        # a two-token wildcard publish grant on the reply family (one connection fronts every agent,
        # so there is no per-connection list of literals to mint from); this refusal is what stops
        # that wildcard from being a way to redirect one agent's result onto a peer's in-flight call.
        # The same containment for the subject this call's updates are relayed to, and checked first, so a refusal is
        # answered on the inbox in the shape the caller is waiting for there.
        if request.updates is not None and not updates_subject_is_owned_by_caller(
            request.updates.subject, caller_id=agent_id_log
        ):
            await self._refuse_updates_subject(msg, request, agent_id_log)
            return

        delivery_subject: Subject | None = None
        if request.result_subject is not None:
            if not reply_subject_is_owned_by_agent(request.result_subject, agent_id=agent_id_log):
                expected = reply_subject_prefix_for_agent(agent_id_log)
                log.warning(
                    "rejecting a delivery subject that does not name the verified caller",
                    extra={
                        "extra_data": {
                            "requested_subject": request.result_subject,
                            "expected_prefix": expected,
                            "agent_id": agent_id_log,
                            "tool_name": request.tool_name,
                            "correlation_id": correlation_id_log,
                        }
                    },
                )
                if msg.reply_subject is not None:
                    await self._nc.publish_reply(
                        reply_subject=msg.reply_subject,
                        message=ProxyCallAccepted(
                            accepted=False,
                            result_subject=request.result_subject,
                            error=(
                                f"result subject {request.result_subject!r} does not belong to the "
                                f"verified caller; expected one token under {expected!r}"
                            ),
                        ),
                    )
                return
            delivery_subject = Subject.raw(request.result_subject)
            if msg.reply_subject is not None:
                await self._nc.publish_reply(
                    reply_subject=msg.reply_subject,
                    message=ProxyCallAccepted(accepted=True, result_subject=delivery_subject.path),
                )
            route.delivery_subject = delivery_subject

        # pre-call spend gate (gu-task-06): AFTER pop / BEFORE the authorizer + catalog routing, so a
        # spend-denied call never consumes a catalog lookup. FAIL-OPEN (Fork-2, an owner decision,
        # re-affirmed in #876): a guard that RAISES or is unreachable SERVES the call with no spend
        # limit checked -- a billing-store outage must never brick tool traffic. this inverts the
        # fail-CLOSED identity/pop/authorizer gates ON PURPOSE. what it must not be is silent: every
        # such call is counted on ``_SPEND_LIMIT_UNCHECKED`` and logged at ERROR through `contain`,
        # so an operator sees calls running unmetered instead of discovering it on the invoice.
        # only a returned LimitDecision(allowed=False) hard-denies.
        try:
            limit_decision = await self._limit_guard.check(
                agent_id_log,
                user_id_log,
                customer_id_log,
                request.tool_name,
                request.tool_version,
            )
        except Exception as exc:  # noqa: BLE001 -- fail-open per Fork-2, counted and alerted
            _SPEND_LIMIT_UNCHECKED.labels(exc_type=type(exc).__name__).inc()
            contain(
                exc,
                log=log,
                what="spend-limit guard unreachable; serving the tool call with no spend limit checked (Fork-2)",
                extra={
                    "agent_id": agent_id_log,
                    "customer_id": customer_id_log,
                    "tool_name": request.tool_name,
                    "correlation_id": correlation_id_log,
                    "error_type": type(exc).__name__,
                },
                level="error",
            )
        else:
            if not limit_decision.allowed:
                response = ProxyCallResponse(
                    success=False,
                    content="",
                    error=f"tool call denied by spend limit ({limit_decision.error_code})",
                    error_code=limit_decision.error_code,
                    context=request.context,
                )
                # through `_answer`, like every other branch: a call already acknowledged for
                # durable delivery listens on its result subject, and a denial published on the
                # inbox instead left it waiting out its whole timeout.
                await self._answer(msg, response, delivery_subject)
                log.warning(
                    "tool call denied by limit guard",
                    extra={
                        "extra_data": {
                            "agent_id": agent_id_log,
                            "customer_id": customer_id_log,
                            "tool_name": request.tool_name,
                            "error_code": limit_decision.error_code,
                            "correlation_id": correlation_id_log,
                        }
                    },
                )
                return

        if self._authorizer is not None:
            # the tool-pod mark rides beside the ids because the ids cannot carry it: a pod's
            # principal id and an agent's are both UUIDs, and only the verified token's customer
            # claim says which kind this one is. the authorizer admits a pod on its own grant
            # and refuses an agent with no user; the mark is what tells those two apart.
            try:
                authorized = await self._authorizer.is_authorized(
                    agent_id_log,
                    user_id_log,
                    request.tool_name,
                    request.tool_version,
                    principal_is_tool_pod=principal.is_tool_pod,
                )
            except Exception as exc:  # noqa: BLE001 -- fail closed WITH a reply; never a dropped call
                contain(
                    exc,
                    log=log,
                    what="tool call refused: the authorizer could not reach the store it decides from, so the "
                    "call is denied rather than decided",
                    extra={
                        "agent_id": agent_id_log,
                        "user_id": user_id_log,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                    level="error",
                )
                response = ProxyCallResponse(
                    success=False,
                    content="",
                    error=(
                        f"authorization for tool {request.tool_name} could not be decided: the authorizer's "
                        f"store failed ({type(exc).__name__}); retry"
                    ),
                    error_code="TOOL_AUTHORIZATION_UNAVAILABLE",
                    context=request.context,
                )
                await self._answer(msg, response, delivery_subject)
                return
            if not authorized:
                response = ProxyCallResponse(
                    success=False,
                    content="",
                    error=f"principal not authorized for tool {request.tool_name}",
                    error_code="TOOL_NOT_AUTHORIZED",
                    context=request.context,
                )
                await self._answer(msg, response, delivery_subject)
                log.warning(
                    "tool call denied",
                    extra={
                        "extra_data": {
                            "agent_id": agent_id_log,
                            "user_id": user_id_log,
                            "principal_is_tool_pod": principal.is_tool_pod,
                            "tool_name": request.tool_name,
                            "correlation_id": correlation_id_log,
                        }
                    },
                )
                return

        full_name = f"{request.tool_name}@{request.tool_version}"
        entry = self._catalog.get(full_name)

        if entry is None:
            response = ProxyCallResponse(
                success=False,
                content="",
                error=f"tool {full_name} is not available",
                error_code="TOOL_UNAVAILABLE",
                context=request.context,
            )
            await self._answer(msg, response, delivery_subject)
            log.warning(
                "tool not found for call",
                extra={
                    "extra_data": {
                        "full_name": full_name,
                        "agent_id": agent_id_log,
                        "correlation_id": correlation_id_log,
                    }
                },
            )
            return

        # WHICH copies this caller may reach, decided by the ONE selection discovery also asks, so
        # the copy a call lands on is the copy the caller was shown. an agent's in-process copy is
        # routed only to the agent that serves it, and preferred over the shared copies for that
        # agent; a Tool Pod's copy serves every caller. a caller that names the input schema it was
        # shown is routed only where that schema is still served. decided on the VERIFIED
        # principal, before the strategy sees anything, and reused by the failover below --
        # least-busy with a random tie-break otherwise hands one agent's call to another agent's
        # process as the ordinary case. see ``CatalogEntry.select_copies``.
        selection = entry.select_copies(principal.principal_id, request.input_schema_digest)
        routable = list(selection.routable)
        callable_endpoints = entry.endpoints_for(principal.principal_id)
        endpoint = self._routing_strategy.select(routable)

        if endpoint is None:
            has_pending = any(ep.status == "pending" for ep in callable_endpoints)
            if selection.definition_changed:
                # copies are serving this tool for this caller, but none serves the input schema the
                # caller was shown. its arguments were shaped for a definition that has changed, so
                # the answer is "re-discover", not "unavailable" -- the tool is right there.
                response = ProxyCallResponse(
                    success=False,
                    content="",
                    error=(
                        f"tool {full_name} is no longer served with the input schema this call was built "
                        f"for (digest {request.input_schema_digest}); re-discover the tool and retry"
                    ),
                    error_code="TOOL_DEFINITION_CHANGED",
                    context=request.context,
                )
                await self._answer(msg, response, delivery_subject)
                log.warning(
                    "tool call refused: no visible copy serves the input schema the caller named",
                    extra={
                        "extra_data": {
                            "full_name": full_name,
                            "input_schema_digest": request.input_schema_digest,
                            "visible_copy_count": len(selection.visible),
                            "agent_id": agent_id_log,
                            "correlation_id": correlation_id_log,
                        }
                    },
                )
                return
            # TOOL_NOT_READY takes priority over TOOL_UNAVAILABLE: if ANY
            # endpoint this caller may use is still pending its probe
            # confirmation, the caller should retry shortly rather than give
            # up. a pending endpoint of ANOTHER agent's process does not count:
            # no retry would ever route this caller to it. TOOL_UNAVAILABLE is
            # only reported when no pending endpoints exist either.
            if entry.endpoints and not callable_endpoints:
                # every endpoint belongs to another agent's process. the same answer as "nothing
                # routable for this call" -- because that is what it is -- with the reason named,
                # since "has no available endpoints" would be false here and would send an operator
                # hunting for a dead pod that is in fact healthy and serving its own agent.
                response = ProxyCallResponse(
                    success=False,
                    content="",
                    error=(
                        f"tool {full_name} is served only in-process by other agents, and an agent's in-process "
                        "tool answers from that agent's own state; the calling agent serves no endpoint of it"
                    ),
                    error_code="TOOL_UNAVAILABLE",
                    context=request.context,
                )
                await self._answer(msg, response, delivery_subject)
                log.warning(
                    "tool call refused: every endpoint is another agent's in-process server",
                    extra={
                        "extra_data": {
                            "full_name": full_name,
                            "endpoint_count": len(entry.endpoints),
                            "agent_id": agent_id_log,
                            "principal_is_tool_pod": principal.is_tool_pod,
                            "correlation_id": correlation_id_log,
                        }
                    },
                )
                return
            if has_pending:
                response = ProxyCallResponse(
                    success=False,
                    content="",
                    error=(f"tool {full_name} endpoints have not yet confirmed reachability"),
                    error_code="TOOL_NOT_READY",
                    context=request.context,
                )
                await self._answer(msg, response, delivery_subject)
                log.warning(
                    "tool endpoints still pending probe confirmation",
                    extra={
                        "extra_data": {
                            "full_name": full_name,
                            "endpoint_count": len(entry.endpoints),
                            "callable_endpoint_count": len(callable_endpoints),
                            "agent_id": agent_id_log,
                            "correlation_id": correlation_id_log,
                        }
                    },
                )
                return
            response = ProxyCallResponse(
                success=False,
                content="",
                error=f"tool {full_name} has no available endpoints",
                error_code="TOOL_UNAVAILABLE",
                context=request.context,
            )
            await self._answer(msg, response, delivery_subject)
            log.warning(
                "no available endpoints for call",
                extra={
                    "extra_data": {
                        "full_name": full_name,
                        "endpoint_count": len(entry.endpoints),
                        "callable_endpoint_count": len(callable_endpoints),
                        "agent_id": agent_id_log,
                        "correlation_id": correlation_id_log,
                    }
                },
            )
            return

        # failover loop: forward to the selected endpoint, and on a
        # DEAD-POD transport failure (TOOL_UNAVAILABLE -- the wrapper saw
        # "no responders" / "connection closed", so the call never reached
        # a pod) retry against another available endpoint the routing
        # strategy has not yet handed us. this survives the window between a
        # pod dying and the heartbeat sweep evicting its catalog endpoints:
        # a single call to a not-yet-evicted dead pod no longer fails the
        # whole request when a healthy sibling pod serves the same tool.
        #
        # the sibling comes from ``routable``, never the whole entry:
        # when an agent's own replica is dead, the least-busy survivor is
        # usually ANOTHER agent's process, and failing over to it would answer
        # from the wrong agent's state -- the very misroute the owner rule
        # above exists to prevent.
        #
        # only TOOL_UNAVAILABLE is retried. a TOOL_TIMEOUT may have reached
        # the pod and be executing, so retrying it would risk double-execution
        # of a non-idempotent tool; a tool-level error (success=False from the
        # pod) or a success is the pod's authoritative answer. all three
        # short-circuit the loop.
        #
        # in_flight is read by routing strategies during endpoint selection
        # and incremented/decremented here. the +=/-= pair is safe under
        # asyncio (no preemption between the read and the store within a
        # single bytecode op) but would race under threaded execution. if
        # this proxy is ever moved off a single event loop, wrap these
        # ops in an asyncio.Lock or swap to a threadsafe counter.
        attempted_pod_ids: set[str] = set()
        while True:
            attempted_pod_ids.add(endpoint.pod_id)
            endpoint.in_flight += 1
            try:
                response = await self._forward_call(
                    request,
                    endpoint.pod_id,
                    principal,
                    selection.routed_definitions[endpoint.pod_id],
                )
            finally:
                endpoint.in_flight -= 1
            if response.error_code != "TOOL_UNAVAILABLE":
                break
            remaining = [ep for ep in routable if ep.pod_id not in attempted_pod_ids]
            next_endpoint = self._routing_strategy.select(remaining)
            if next_endpoint is None:
                # NOSILENT: the failover warning below fires only when a SIBLING pod exists, so
                # the single-endpoint case -- the common one, and the total outage -- was the one
                # shape that exited here saying nothing. The call never reached a pod, yet the
                # only account of it was a TOOL_UNAVAILABLE the caller then had to explain. Say
                # which pod did not answer, so "the call never arrived" is distinguishable from
                # "the pod ran it and refused" without correlating two services by timestamp.
                log.warning(
                    "tool endpoint unreachable and no other endpoint to fail over to; the call never reached a pod",
                    extra={
                        "extra_data": {
                            "full_name": full_name,
                            "failed_pod_id": endpoint.pod_id,
                            "endpoint_count": len(entry.endpoints),
                            "callable_endpoint_count": len(routable),
                            "agent_id": agent_id_log,
                            "correlation_id": correlation_id_log,
                        }
                    },
                )
                # TOOL_RESTARTING, not TOOL_UNAVAILABLE: the tool exists and has an endpoint, which
                # did not take this call -- a pod restarting, or too busy to acknowledge inside the
                # accept window. The call never started, so retrying it is safe, and the caller
                # must be told to retry rather than that the tool does not exist (the hub answers
                # TOOL_UNAVAILABLE with 404, and TOOL_RESTARTING with 503). A code of its own, not
                # TOOL_NOT_READY (a tool still loading, for minutes): a timed caller retries this in
                # seconds and waits out that (the hub's scheduled tool calls, RETRIED_CODES).
                response = ProxyCallResponse(
                    success=False,
                    content="",
                    error=(
                        f"tool {full_name} did not take the call and no other endpoint can; "
                        f"the call did not run, retry shortly: {response.error}"
                    ),
                    error_code="TOOL_RESTARTING",
                    context=request.context,
                )
                break
            log.warning(
                "tool endpoint unreachable; failing over to another pod",
                extra={
                    "extra_data": {
                        "full_name": full_name,
                        "failed_pod_id": endpoint.pod_id,
                        "failover_pod_id": next_endpoint.pod_id,
                        "agent_id": agent_id_log,
                        "correlation_id": correlation_id_log,
                    }
                },
            )
            endpoint = next_endpoint
        await self._answer(msg, response, delivery_subject)

        # post-call usage-emit seam (gu-task-16): this is the one place both the inbound request
        # arguments and the outbound response content are local. the reply is already published, so
        # a fire-and-forget emit can never delay or break it; an emit failure is caught + logged and
        # NEVER affects the reply. the hub injects its concrete SDK-typed emitter into this slot.
        if self._usage_emitter is not None:
            try:
                await self._usage_emitter.emit(request, response)
            except Exception as exc:  # noqa: BLE001 -- fire-and-forget: a usage-emit failure never affects the reply
                contain(
                    exc,
                    log=log,
                    what="endpoint usage emit failed",
                    extra={
                        "agent_id": agent_id_log,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                    },
                )

    async def _answer(
        self,
        msg: IncomingMessage,
        response: ProxyCallResponse,
        delivery_subject: "Subject | None",
    ) -> None:
        """route one dispatch's answer to wherever this call agreed it would go.

        one function for every branch -- limit denial, authorization denial, unknown tool, transport
        failure, success -- so a call acknowledged for delivery can never have its answer published
        on the inbox instead. that mistake does not fail loudly: the caller simply waits out its
        whole timeout on a subject nothing ever publishes to.

        :param msg: inbound wrapper envelope (carries the reply inbox)
        :ptype msg: IncomingMessage
        :param response: the answer to send
        :ptype response: ProxyCallResponse
        :param delivery_subject: the durable subject this call was accepted for, or ``None`` for the
            synchronous reply-inbox path
        :ptype delivery_subject: Subject | None
        :return: nothing
        :rtype: None
        """
        assert self._nc is not None
        if delivery_subject is None:
            if msg.reply_subject is not None:
                await self._nc.publish_reply(reply_subject=msg.reply_subject, message=response)
            return
        payload = response.model_dump_json().encode("utf-8")
        for attempt in range(1, _RESULT_DELIVERY_ATTEMPTS + 1):
            try:
                await self._nc.jetstream_publish(subject=delivery_subject, payload=payload)
                return
            except PublishError as exc:  # the tool already ran; retry beats discarding it
                if attempt == _RESULT_DELIVERY_ATTEMPTS:
                    # NOSILENT: the answer is now lost. name it, rather than letting it surface as an
                    # unexplained timeout at the agent.
                    contain(
                        exc,
                        log=log,
                        what=f"tool result could not be delivered to the caller after {_RESULT_DELIVERY_ATTEMPTS} "
                        f"attempts; the answer is lost (subject={delivery_subject.path} bytes={len(payload)}): {exc}",
                        level="error",
                    )
                    return
                log.warning(
                    "tool result delivery to caller failed (attempt %d/%d, subject=%s); retrying: %s",
                    attempt,
                    _RESULT_DELIVERY_ATTEMPTS,
                    delivery_subject.path,
                    exc,
                )
                await asyncio.sleep(_RESULT_DELIVERY_RETRY_SECONDS)

    async def _refuse_updates_subject(self, msg: IncomingMessage, request: ProxyCallRequest, caller_id: str) -> None:
        """refuse a call whose updates subject does not name its verified caller, before anything runs.

        answered on the inbox: as a :class:`ProxyCallAccepted` refusal when the call asked for durable delivery (the
        first thing such a caller reads there), else as a ``MALFORMED_REQUEST`` response.

        :param msg: the inbound envelope
        :ptype msg: IncomingMessage
        :param request: the identity-verified request
        :ptype request: ProxyCallRequest
        :param caller_id: the verified caller's id
        :ptype caller_id: str
        :return: nothing
        :rtype: None
        """
        assert self._nc is not None and request.updates is not None  # held by the caller
        expected = str(Subjects.tools_updates_caller_subtree(caller_id)).removesuffix("*")
        reason = (
            f"updates subject {request.updates.subject!r} does not belong to the verified caller; "
            f"expected one token under {expected!r}"
        )
        log.warning(
            "rejecting an updates subject that does not name the verified caller",
            extra={
                "extra_data": {
                    "requested_subject": request.updates.subject,
                    "expected_prefix": expected,
                    "agent_id": caller_id,
                    "tool_name": request.tool_name,
                    "correlation_id": _correlation_id_str(request),
                }
            },
        )
        if msg.reply_subject is None:
            return
        refusal: BaseModel
        if request.result_subject is not None:
            refusal = ProxyCallAccepted(accepted=False, result_subject=request.result_subject, error=reason)
        else:
            refusal = ProxyCallResponse(
                success=False, content="", error=reason, error_code="MALFORMED_REQUEST", context=request.context
            )
        await self._nc.publish_reply(reply_subject=msg.reply_subject, message=refusal)

    @asynccontextmanager
    async def _relaying_updates(self, request: ProxyCallRequest, pod_id: str) -> AsyncIterator[CallUpdates | None]:
        """relay one forward's updates from the pod to the caller while the forward runs.

        yields what the forward asks the pod for -- the pod's own progress subject, minted for this forward, and what
        the caller takes -- or ``None`` when the caller asked for nothing, or the subscription could not be made (the
        call then runs without updates, which are best effort). A fresh subject per forward keeps a pod that failed
        over from pushing late updates into the call.

        :param request: the identity-verified request
        :ptype request: ProxyCallRequest
        :param pod_id: the pod this forward goes to
        :ptype pod_id: str
        :return: the pod's updates request, or ``None``
        :rtype: AsyncIterator[CallUpdates | None]
        """
        assert self._nc is not None  # guarded by the caller
        if request.updates is None or not request.updates.wants_any():
            yield None
            return
        pod_subject = Subjects.tools_progress(pod_id, uuid7())
        relay = _UpdateRelay(
            self._nc,
            caller_subject=Subject.raw(request.updates.subject),
            tool_name=request.tool_name,
            correlation_id=_correlation_id_str(request),
        )
        try:
            # sender-posture: unauthenticated open N1 -- only the pod is granted the subject, whose per-forward id
            # only the pod and this proxy hold; the relay checks shape, size and rate, and an update acts on nothing
            handle = await self._nc.subscribe(subject=pod_subject, cb=relay.relay)
        except NatsClientError as exc:
            contain(
                exc,
                log=log,
                what="the call's updates could not be subscribed; it runs without them",
                extra={"pod_id": pod_id, "tool_name": request.tool_name, "subject": pod_subject.path},
            )
            yield None
            return
        try:
            yield request.updates.model_copy(update={"subject": pod_subject.path})
        finally:
            # the pod sent its updates before its answer, but they are dispatched apart from it: relay what is still
            # on its way, within a bound, before the call answers
            await relay.settled()
            try:
                await self._nc.unsubscribe(handle)
            except NatsClientError as exc:
                contain(
                    exc,
                    log=log,
                    what="the call's updates subscription could not be ended",
                    extra={"pod_id": pod_id, "subject": pod_subject.path},
                )
            relay.finish()

    def _resolve_timeout(self, definition: ToolDefinition) -> float:
        """resolve the effective timeout for a call routed to one copy.

        the ROUTED copy's declared timeout, when it declares one, else the proxy default (from env
        var or platform default). a different copy of the same tool may declare a different one, and
        the call runs on this one.

        :param definition: the routed copy's definition for this call
        :ptype definition: ToolDefinition
        :return: effective timeout in seconds
        :rtype: float
        """
        result: float = definition.timeout_seconds if definition.timeout_seconds is not None else self.timeout
        return result

    async def _forward_call(
        self,
        request: ProxyCallRequest,
        pod_id: str,
        principal: VerifiedPrincipal,
        definition: ToolDefinition,
    ) -> ProxyCallResponse:
        """forward tool call to target tool pod, on whichever path its declared timeout allows.

        uses the routed copy's declared timeout if it declares one, otherwise
        falls back to proxy default.

        A tool whose timeout exceeds :data:`threetears.nats.SYNC_REPLY_BUDGET_SECONDS` cannot be
        answered on the reply inbox: the pod's right to publish there dies with the connection that
        received the call, and that connection is rebuilt every time its credential is refreshed. Such
        calls go through :meth:`_forward_call_durable` instead. Everything shorter keeps the fast
        request/reply path unchanged.

        :param request: the identity-verified call request
        :ptype request: ProxyCallRequest
        :param pod_id: identifier of target tool pod
        :ptype pod_id: str
        :param principal: the principal the verified token named, for the proxy assertion
        :ptype principal: VerifiedPrincipal
        :param definition: the routed copy's definition this call runs under
        :ptype definition: ToolDefinition
        :return: response from tool pod or error response on timeout
        :rtype: ProxyCallResponse
        :raises RuntimeError: when invoked before ``start`` connects NATS
        """
        if self._nc is None:
            raise RuntimeError("_forward_call invoked before NATS connected")
        effective_timeout = self._resolve_timeout(definition)
        if requires_async_result(effective_timeout):
            async with self._relaying_updates(request, pod_id) as updates:
                return await self._forward_call_durable(request, pod_id, effective_timeout, principal, updates)
        async with self._relaying_updates(request, pod_id) as updates:
            return await self._forward_call_sync(request, pod_id, principal, effective_timeout, updates)

    async def _forward_call_sync(
        self,
        request: ProxyCallRequest,
        pod_id: str,
        principal: VerifiedPrincipal,
        effective_timeout: float,
        updates: CallUpdates | None,
    ) -> ProxyCallResponse:
        """forward a SHORT call on the request/reply path and read the pod's answer.

        :param request: the identity-verified call request
        :ptype request: ProxyCallRequest
        :param pod_id: identifier of target tool pod
        :ptype pod_id: str
        :param principal: the principal the verified token named, for the proxy assertion
        :ptype principal: VerifiedPrincipal
        :param effective_timeout: how long the tool is allowed to take
        :ptype effective_timeout: float
        :param updates: the pod's updates request for this forward, or ``None``
        :ptype updates: CallUpdates | None
        :return: response from tool pod or error response on timeout
        :rtype: ProxyCallResponse
        """
        assert self._nc is not None  # guarded by the caller
        internal_subject = Subjects.tools_internal(pod_id)
        internal_payload = _build_internal_payload(
            self._with_delegation(request, pod_id, principal, effective_timeout),
            self._mint_proxy_assertion(request, pod_id, principal),
            effective_timeout=effective_timeout,
            updates=updates,
        )
        correlation_id_log = _correlation_id_str(request)

        try:
            reply_bytes = await self._nc.request_raw(
                subject=internal_subject,
                payload=internal_payload,
                timeout=timedelta(seconds=effective_timeout),
            )
        except RequestFailedError as exc:
            # the pod's call handler failed and answered so: never failed over (_failure_answer_code). logged on
            # its own line with the answer's reference, as the durable path does, so one search finds the pod's
            # own line; it is not a transport failure.
            error_code, error_msg = _failure_answer_code(exc, pod_id)
            log.warning(
                "tool pod answered a call with a failure",
                extra={
                    "extra_data": {
                        "pod_id": pod_id,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                        "error_code": error_code,
                        "reference": exc.reference,
                    }
                },
            )
            response = ProxyCallResponse(
                success=False,
                content="",
                error=error_msg,
                error_code=error_code,
                context=request.context,
            )
        except (TimeoutError, RequestError) as exc:
            # the wrapper raises RequestError ("timed out" / "no responders" /
            # "connection closed") for transport-level failures; we coalesce
            # the timeout case (which the catalog mapping cares about) and
            # surface anything else as TOOL_UNAVAILABLE so the agent gets a
            # well-typed response rather than a bare TOOL_TIMEOUT for a
            # connectivity blip.
            if isinstance(exc, RequestError) and "timed out" not in str(exc):
                error_code = "TOOL_UNAVAILABLE"
                error_msg = f"tool call transport failure after {effective_timeout}s: {exc}"
            else:
                error_code = "TOOL_TIMEOUT"
                error_msg = f"tool call timed out after {effective_timeout}s"
            log.warning(
                "tool call failed in transport",
                extra={
                    "extra_data": {
                        "pod_id": pod_id,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                        "timeout": effective_timeout,
                        "error_code": error_code,
                    }
                },
            )
            response = ProxyCallResponse(
                success=False,
                content="",
                error=error_msg,
                error_code=error_code,
                context=request.context,
            )
        else:
            response = self._pod_response(reply_bytes, request, pod_id)
        return response

    def _pod_response(self, raw: bytes, request: ProxyCallRequest, pod_id: str) -> ProxyCallResponse:
        """read a tool pod's answer, or a typed refusal when it is not a :class:`ProxyCallResponse`.

        The pod ANSWERED, so it may have run the tool: this is never ``TOOL_UNAVAILABLE`` (which
        the failover loop retries on a sibling) but ``TOOL_RESPONSE_MALFORMED``, which it does not.
        Left to raise, the parse failure killed the dispatch task with the caller unanswered.

        :param raw: the pod's reply bytes
        :ptype raw: bytes
        :param request: the call request, for context echoing and the log
        :ptype request: ProxyCallRequest
        :param pod_id: the pod that answered
        :ptype pod_id: str
        :return: the pod's answer, or the malformed-answer refusal
        :rtype: ProxyCallResponse
        """
        try:
            response = ProxyCallResponse.model_validate_json(raw)
        except ValidationError as exc:
            log.error(
                "tool pod answered with a body that is not a call response; the caller is told so",
                extra={
                    "extra_data": {
                        "pod_id": pod_id,
                        "tool_name": request.tool_name,
                        "correlation_id": _correlation_id_str(request),
                        "error": str(exc),
                    }
                },
            )
            response = ProxyCallResponse(
                success=False,
                content="",
                error=f"tool pod {pod_id} answered with a malformed response; it may have run the tool",
                error_code="TOOL_RESPONSE_MALFORMED",
                context=request.context,
            )
        return response

    def _pop_ledger_unavailable(self, request: ProxyCallRequest) -> ProxyCallResponse:
        """the refusal for a call whose proof could not be checked against the replay ledger.

        The ledger's contract says a failure MUST be a failed check, never fresh, so the call is
        denied -- but not as ``TOOL_POP_UNVERIFIED``, which tells the caller its proof is bad. The
        proof was never judged; the ledger could not be reached. The caller has already logged the cause
        at ERROR; the reply carries the one shared message, the same a tool pod answers its own ledger outage
        with, and never the exception.

        :param request: the call request
        :ptype request: ProxyCallRequest
        :return: the :data:`~threetears.core.security.TOOL_POP_LEDGER_UNAVAILABLE` refusal
        :rtype: ProxyCallResponse
        """
        return ProxyCallResponse(
            success=False,
            content="",
            error=TOOL_POP_LEDGER_UNAVAILABLE_MESSAGE,
            error_code=TOOL_POP_LEDGER_UNAVAILABLE,
            context=request.context,
        )

    async def _forward_call_durable(
        self,
        request: ProxyCallRequest,
        pod_id: str,
        effective_timeout: float,
        principal: VerifiedPrincipal,
        updates: CallUpdates | None = None,
    ) -> ProxyCallResponse:
        """forward a LONG call: subscribe, dispatch, and collect the answer off a durable subject.

        The order is the contract. The waiter is opened BEFORE the call is dispatched, so there is no
        window in which the pod could answer with nothing listening. The dispatch itself is still
        request/reply, but what comes back is only an ACCEPT -- published before the tool starts, so
        it is always inside the window the pod's connection is guaranteed to survive. That accept is
        what preserves the dead-pod signal the failover loop above depends on: without it, an endpoint
        that had vanished would be indistinguishable from one running a 20-minute scan, and the
        failover could not fire until the entire tool budget had elapsed.

        The answer then arrives on ``{ns}.tools.result.{pod_id}.{call_id}``. ``call_id`` is minted
        per CALL, never the per-turn ``correlation_id``: a turn can dispatch several tool calls, and a
        correlation-keyed subject would hand this waiter another call's result.

        :param request: the identity-verified call request
        :ptype request: ProxyCallRequest
        :param pod_id: identifier of target tool pod
        :ptype pod_id: str
        :param effective_timeout: how long the tool is allowed to take
        :ptype effective_timeout: float
        :param principal: the principal the verified token named, for the proxy assertion
        :ptype principal: VerifiedPrincipal
        :param updates: the pod's updates request for this forward, or ``None``
        :ptype updates: CallUpdates | None
        :return: the pod's answer, or a well-typed error response
        :rtype: ProxyCallResponse
        """
        assert self._nc is not None  # guarded by the caller
        correlation_id_log = _correlation_id_str(request)
        result_subject = Subjects.tools_result(pod_id, uuid7())
        internal_payload = _build_internal_payload(
            self._with_delegation(request, pod_id, principal, effective_timeout),
            self._mint_proxy_assertion(request, pod_id, principal),
            result_subject=result_subject.path,
            effective_timeout=effective_timeout,
            updates=updates,
        )
        try:
            # sender-posture: own-consumer -- the waiter takes a result only with its own consumer's ack reply
            waiter = await self._nc.jetstream_result_waiter(
                subject=result_subject,
                stream=result_stream_name(),
                wait_budget=timedelta(seconds=effective_timeout),
            )
        except Exception as exc:  # noqa: BLE001 -- every failure becomes a typed response, never a hang
            # the waiter is opened BEFORE the call is dispatched, so a failure here means the call
            # never reached a pod: TOOL_UNAVAILABLE, the retryable answer. left uncaught it killed
            # the dispatch task with the reply subject unanswered, and the caller learned nothing
            # until its own deadline -- a stream missing from a bus read as a dead tool.
            contain(
                exc,
                log=log,
                what="durable result waiter could not open; the call was never dispatched",
                extra={
                    "pod_id": pod_id,
                    "tool_name": request.tool_name,
                    "correlation_id": correlation_id_log,
                    "stream": result_stream_name(),
                    "detail": str(exc),
                },
            )
            return ProxyCallResponse(
                success=False,
                content="",
                error=f"durable result stream unavailable; the call was not dispatched: {exc}",
                error_code="TOOL_UNAVAILABLE",
                context=request.context,
            )
        try:
            accept_error = await self._await_pod_accept(
                pod_id=pod_id,
                internal_payload=internal_payload,
                result_subject=result_subject,
                request=request,
                correlation_id_log=correlation_id_log,
            )
            if accept_error is not None:
                return accept_error
            try:
                delivered = await waiter.wait(timeout=timedelta(seconds=effective_timeout))
            except RequestTimeoutError as exc:
                # the deadline passing: the waiter rides out every transport failure itself, so anything
                # else it raises is a bug and propagates
                contain(
                    exc,
                    log=log,
                    what="tool result never arrived on its durable subject",
                    extra={
                        "pod_id": pod_id,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                        "subject": result_subject.path,
                        "timeout": effective_timeout,
                        "detail": str(exc),
                    },
                )
                # TOOL_TIMEOUT, not TOOL_UNAVAILABLE: the pod ACCEPTED this call, so it may well be
                # running it. Retrying elsewhere would risk executing a non-idempotent tool twice,
                # which is the same reason the synchronous path never retries a timeout either.
                return ProxyCallResponse(
                    success=False,
                    content="",
                    error=f"tool call timed out after {effective_timeout}s awaiting durable result",
                    error_code="TOOL_TIMEOUT",
                    context=request.context,
                )
        finally:
            await waiter.close()
        return self._pod_response(delivered, request, pod_id)

    async def _await_pod_accept(
        self,
        *,
        pod_id: str,
        internal_payload: bytes,
        result_subject: "Subject",
        request: ProxyCallRequest,
        correlation_id_log: str,
    ) -> ProxyCallResponse | None:
        """dispatch the call and confirm the pod took it; ``None`` means it did.

        A pod may answer this request/reply with something other than an accept, and both cases are
        real. A malformed-request rejection comes back as a full :class:`ProxyCallResponse`-shaped
        body, because the pod could not parse far enough to learn where to deliver. A refusal comes
        back as ``accepted=False`` when the delivery subject was not the pod's own to publish. Either
        way the caller must be told now rather than waiting out the tool's whole budget for an answer
        that will never be published.

        :param pod_id: identifier of target tool pod
        :ptype pod_id: str
        :param internal_payload: serialized :class:`CallRequest` bytes
        :ptype internal_payload: bytes
        :param result_subject: the subject the pod was asked to deliver on
        :ptype result_subject: Subject
        :param request: original call request (for context echoing)
        :ptype request: ProxyCallRequest
        :param correlation_id_log: stringified correlation id for log records
        :ptype correlation_id_log: str
        :return: an error response to return to the caller, or ``None`` when the pod accepted
        :rtype: ProxyCallResponse | None
        """
        assert self._nc is not None  # guarded by the caller
        try:
            accept_bytes = await self._nc.request_raw(
                subject=Subjects.tools_internal(pod_id),
                payload=internal_payload,
                timeout=timedelta(seconds=RESULT_ACK_TIMEOUT_SECONDS),
            )
        except RequestFailedError as exc:
            # the pod's handler failed and said so: answered to the caller at once, never failed over to a
            # sibling (owner ruling 1; _failure_answer_code). the timeout and transport branch below would
            # have made it TOOL_UNAVAILABLE, which the failover loop resends.
            error_code, error_msg = _failure_answer_code(exc, pod_id)
            log.warning(
                "tool pod answered a durably-delivered call with a failure",
                extra={
                    "extra_data": {
                        "pod_id": pod_id,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                        "error_code": error_code,
                        "reference": exc.reference,
                    }
                },
            )
            return ProxyCallResponse(
                success=False, content="", error=error_msg, error_code=error_code, context=request.context
            )
        except (TimeoutError, RequestError) as exc:
            # TOOL_UNAVAILABLE for BOTH shapes here, unlike the synchronous path. There the timeout
            # could mean "the pod is running your tool", so retrying elsewhere risked a double
            # execution. Here the pod had only to acknowledge before starting any work, so a silent
            # accept window means it is not there -- and failing over to a sibling endpoint is right.
            log.warning(
                "tool pod did not acknowledge a durably-delivered call",
                extra={
                    "extra_data": {
                        "pod_id": pod_id,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                        "accept_timeout": RESULT_ACK_TIMEOUT_SECONDS,
                        "detail": str(exc),
                    }
                },
            )
            return ProxyCallResponse(
                success=False,
                content="",
                error=f"tool pod did not accept the call within {RESULT_ACK_TIMEOUT_SECONDS}s: {exc}",
                error_code="TOOL_UNAVAILABLE",
                context=request.context,
            )
        accept = _parse_pod_accept(accept_bytes)
        if accept is None:
            # not an accept envelope: the pod answered the call outright (it could not parse the
            # request far enough to learn where to deliver). that IS the answer; pass it through.
            return self._pod_response(accept_bytes, request, pod_id)
        if not accept.accepted:
            log.error(
                "tool pod refused the delivery subject it was given",
                extra={
                    "extra_data": {
                        "pod_id": pod_id,
                        "tool_name": request.tool_name,
                        "correlation_id": correlation_id_log,
                        "subject": result_subject.path,
                        "reason": accept.error,
                    }
                },
            )
            # NOT retried against a sibling endpoint. A refusal means this proxy and that pod
            # disagree about the pod's own identity, which is a wiring fault rather than a dead
            # endpoint; failing over would paper over it until it applied to every pod at once.
            return ProxyCallResponse(
                success=False,
                content="",
                error=f"tool pod refused the result subject: {accept.error}",
                error_code="TOOL_RESULT_SUBJECT_REFUSED",
                context=request.context,
            )
        return None

    def _mint_proxy_assertion(self, request: ProxyCallRequest, pod_id: str, principal: VerifiedPrincipal) -> str | None:
        """sign a proxy->pod assertion for a forwarded call, or ``None`` when no signer is wired.

        Binds the VERIFIED caller identity + the call body + a single-use nonce + the target pod,
        so the pod can verify the call came from THIS proxy, for THIS body, once. The identity is
        taken from the principal :meth:`_verify_identity` read, never reconstructed from the
        re-stamped context: the assertion's ``customer_id`` claim is required, and a tool pod
        has no customer, so the claim is re-minted VERBATIM from the token -- the platform
        sentinel for a pod, the customer UUID for an agent -- and travels intact to the pod. Under
        the old ``customer_id is not None`` guard a pod's call was forwarded unsigned whenever the
        production signer was wired, and every pod is bound to reject an unsigned call.

        :param request: the forwarded call request
        :ptype request: ProxyCallRequest
        :param pod_id: the target pod id (the assertion ``aud``)
        :ptype pod_id: str
        :param principal: the principal the verified token named
        :ptype principal: VerifiedPrincipal
        :return: a compact JWS assertion, or ``None`` when no signer is configured
        :rtype: str | None
        """
        context = request.context
        result: str | None = None
        if self._proxy_signer is not None and context is not None:
            body_hash = canonical_call_hash(
                request.tool_name,
                request.arguments,
                str(context.correlation_id) if context.correlation_id is not None else None,
            )
            result = self._proxy_signer.mint(
                pod_id=pod_id,
                agent_id=str(principal.principal_id),
                customer_id=principal.customer_claim,
                body_hash=body_hash,
                nonce=str(uuid7()),
                now=int(datetime.now(UTC).timestamp()),
                user_id=str(context.user_id) if context.user_id is not None else None,
            )
        return result

    def _withholds_agent_token(self) -> bool:
        """whether a declaring pod is sent the delegation in place of the agent's token.

        A pod sent the delegation in place of the agent's token verifies it against the hub JWKS; a
        registry whose key the hub does not publish yet (the seed rolled out before the hub's pin)
        keeps sending the agent's token beside it, so no call fails for the order the two roll in.
        That exception is granted only on a JWKS that was READ and lacks the key.

        A JWKS that cannot be read withholds the token, and so does one that reads EMPTY: a key set
        with no keys says nothing about whether the hub publishes this registry's key, so it is no
        more a reading than a failed fetch. Keeping the token there handed the agent's own
        credential to a pod that declared it does not need one, on nothing more than a failed
        read. Withheld, the worst case is a call the pod refuses because it cannot verify the
        delegation: a visible failure, where the other way was a silent credential exposure.

        With no ``jwks_provider`` at all the token is still kept, a rollout allowance that is
        deprecated (the constructor warns) and removed in a future minor release.

        :return: whether the agent's token and user assertion are withheld
        :rtype: bool
        """
        withheld = False
        if self._delegated_signer is not None and self._jwks_provider is not None:
            try:
                published = _published_kids(self._jwks_provider())
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- an unreadable JWKS withholds the agent's token, the closed side; logged with its traceback below
                withheld = True
                if not self._jwks_unreadable_logged:
                    self._jwks_unreadable_logged = True
                    contain(
                        exc,
                        log=log,
                        what="hub JWKS unreadable; declaring pods are sent the delegation without the agent's "
                        "token, and a pod that cannot verify it will refuse the call",
                        extra={"detail": str(exc)},
                        level="error",
                    )
            else:
                if not published:
                    withheld = True
                    if not self._jwks_unreadable_logged:
                        self._jwks_unreadable_logged = True
                        log.error(
                            "hub JWKS read empty; declaring pods are sent the delegation without the agent's "
                            "token, and a pod that cannot verify it will refuse the call"
                        )
                else:
                    withheld = self._delegated_signer.kid in published
                    self._jwks_unreadable_logged = False
        return withheld

    def _with_delegation(
        self, request: ProxyCallRequest, pod_id: str, principal: VerifiedPrincipal, effective_timeout: float
    ) -> ProxyCallRequest:
        """``request`` with a delegated token for ``pod_id`` on its context, when one can be minted.

        Minted only for a call with a context, a signer, and a pod whose key the registry learned
        from its verified registration; otherwise the request goes as it came. A pod whose every live
        replica declares that it proves the delegation
        (:meth:`~threetears.registry.catalog.ToolEndpoint.proves_delegation`) is sent the delegation
        in place of the agent's own token and user assertion, so it never holds either; any other pod
        gets the delegation beside them. The proxy assertion is minted over
        the call body, which the context does not enter, so changing the context changes nothing it
        signs.

        :param request: the verified call request
        :ptype request: ProxyCallRequest
        :param pod_id: the pod the call goes to
        :ptype pod_id: str
        :param principal: the principal the caller's verified token named
        :ptype principal: VerifiedPrincipal
        :param effective_timeout: how long the call may run, the token's life
        :ptype effective_timeout: float
        :return: the request to forward
        :rtype: ProxyCallRequest
        """
        context = request.context
        entry = self._catalog.get(f"{request.tool_name}@{request.tool_version}") if self._delegated_signer else None
        endpoint = entry.get_endpoint(pod_id) if entry is not None else None
        holder = endpoint.holder_jkt if endpoint is not None else None
        result = request
        if context is not None and self._delegated_signer is not None and holder:
            token = self._delegated_signer.mint(
                agent_id=str(principal.principal_id),
                pod_id=pod_id,
                customer_id=principal.customer_claim,
                user_id=str(context.user_id) if context.user_id is not None else None,
                holder_jkt=holder,
                correlation_id=str(context.correlation_id) if context.correlation_id is not None else "",
                lifetime=timedelta(seconds=effective_timeout),
                conversation_id=str(context.conversation_id) if context.conversation_id is not None else None,
            )
            forwarded: dict[str, str | None] = {"delegated_token": token}
            if endpoint is not None and endpoint.proves_delegation() and self._withholds_agent_token():
                forwarded |= {"identity_token": None, "user_identity_token": None}
            result = request.model_copy(update={"context": context.model_copy(update=forwarded)})
        return result


class _UpdateRelay:
    """relays one forward's updates from the pod to the caller, bounded, never raising.

    each update is checked (its size, that it parses) and spent against the call's relay budget before it is
    relayed as the pod sent it, so a newer pod's fields reach a newer caller. What is over the budget, too large or
    unreadable is dropped and counted; :meth:`finish` logs the count once. A pod is a tenant's code, so its own bound
    is not taken on trust.

    :param nc: the proxy's transport
    :ptype nc: CallProxyTransport
    :param caller_subject: the caller's verified updates subject
    :ptype caller_subject: Subject
    :param tool_name: the call's tool, for the log
    :ptype tool_name: str
    :param correlation_id: the call's correlation id, for the log
    :ptype correlation_id: str
    """

    def __init__(self, nc: CallProxyTransport, *, caller_subject: Subject, tool_name: str, correlation_id: str) -> None:
        """bind the relay to one call.

        :param nc: the proxy's transport
        :ptype nc: CallProxyTransport
        :param caller_subject: where updates are relayed
        :ptype caller_subject: Subject
        :param tool_name: the call's tool
        :ptype tool_name: str
        :param correlation_id: the call's correlation id
        :ptype correlation_id: str
        :return: nothing
        :rtype: None
        """
        self._nc = nc
        self._caller_subject = caller_subject
        self._tool_name = tool_name
        self._correlation_id = correlation_id
        self._budget = UpdateBudget(rate=RELAY_UPDATES_PER_SECOND, burst=RELAY_UPDATE_BURST)
        self._dropped: Mapping[str, int] = frozen()
        self._relayed = 0
        self._drain = UpdateDrain()

    def _drop(self, why: str) -> None:
        """count one update not relayed, by why.

        :param why: the reason
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        self._dropped = with_entry(self._dropped, why, self._dropped.get(why, 0) + 1)

    async def relay(self, msg: IncomingMessage) -> None:
        """relay one update, or count why not.

        :param msg: the pod's update
        :ptype msg: IncomingMessage
        :return: nothing
        :rtype: None
        """
        with self._drain:
            await self._relay(msg)

    async def settled(self) -> None:
        """wait, within a bound, until the updates still on their way have been relayed.

        :return: nothing
        :rtype: None
        """
        if not await self._drain.settled():
            self._drop("still_arriving_at_answer")

    async def _relay(self, msg: IncomingMessage) -> None:
        """relay one update, or count why not.

        :param msg: the pod's update
        :ptype msg: IncomingMessage
        :return: nothing
        :rtype: None
        """
        if len(msg.data) > MAX_UPDATE_BYTES:
            self._drop("too_large")
            return
        try:
            CallUpdate.model_validate_json(msg.data)
        except ValidationError:
            # NOSILENT: counted, and the count is logged by finish(); an update is best effort
            self._drop("unreadable")
            return
        if not self._budget.take():
            self._drop("over_rate")
            return
        try:
            await self._nc.publish_raw(subject=self._caller_subject, payload=msg.data)
        except PublishError:
            # NOSILENT: counted, and the count is logged by finish(); a lost update loses only itself
            self._drop("publish_failed")
            return
        self._relayed += 1

    def finish(self) -> None:
        """log what was not relayed, once, when anything was not.

        :return: nothing
        :rtype: None
        """
        if self._dropped:
            log.warning(
                "some of a call's updates were not relayed to its caller",
                extra={
                    "extra_data": {
                        "tool_name": self._tool_name,
                        "correlation_id": self._correlation_id,
                        "relayed": self._relayed,
                        "dropped": dict(self._dropped),
                    }
                },
            )


def _failure_answer_code(failure: RequestFailedError, pod_id: str) -> tuple[str, str]:
    """the code and message a tool call gets when its pod's handler failed and answered so.

    Nothing is sent again for such a call, to a sibling pod or the same one (owner ruling 1 of
    ``design-failed-request-answer.md``): it fails to its caller at once, which alone knows whether
    sending it again is safe. Busy (:class:`~threetears.nats.errors.RequestBusyError`) means the pod ran
    out of a resource it waits for and the step that needed it did not run, though earlier steps of the
    tool may have: ``TOOL_NOT_READY``, the platform's code for "the tool cannot answer right now; the
    same call can succeed shortly" (``threetears.agent.tools.base_tool.TOOL_NOT_READY``, HTTP 503 at
    the hub), which the failover loop never resends and no platform caller resends on its own. Any
    other failure may have run the tool: ``TOOL_FAILED``. Neither is ``TOOL_UNAVAILABLE``, the one code
    the failover loop resends: that stays for a pod that is not there (no responders, a timed-out
    accept).

    :param failure: the failure answer the pod sent
    :ptype failure: RequestFailedError
    :param pod_id: the pod that sent it
    :ptype pod_id: str
    :return: the error code and message for the caller
    :rtype: tuple[str, str]
    """
    answer = ("TOOL_FAILED", f"tool pod {pod_id} failed while handling the call; it may have run the tool: {failure}")
    if isinstance(failure, RequestBusyError):
        answer = (
            "TOOL_NOT_READY",
            f"tool pod {pod_id} ran out of a resource it waits for; the step that needed it did not run, though "
            f"earlier steps of the tool may have; whether sending again is safe is the caller's to know: {failure}",
        )
    return answer


def _published_kids(jwks: Mapping[str, Any]) -> set[str]:
    """the key ids a JWKS publishes.

    :param jwks: the JWKS
    :ptype jwks: Mapping[str, Any]
    :return: its kids
    :rtype: set[str]
    """
    return {str(key.get("kid")) for key in jwks.get("keys", ()) if isinstance(key, Mapping)}


def _identity_refused(context: CallContext) -> ProxyCallResponse:
    """the one answer to a forwarded identity that does not verify.

    every hub door answers this condition :data:`~threetears.core.security.IDENTITY_REFUSED`
    with one undiscriminating message, and the registry's tool-call door answers it the same
    way: a caller learns that it was refused, never which check refused it. which check it was
    -- an absent, expired or foreign token, a malformed claim, an unverified or unbound user
    assertion, an assertion on a tool pod's token -- is logged by the caller of this function,
    beside the correlation id. a proof of possession that fails is a different condition and
    answers ``TOOL_POP_UNVERIFIED``.

    :param context: the call's context, echoed on the reply as every proxy reply echoes it
    :ptype context: CallContext
    :return: the refusal to publish
    :rtype: ProxyCallResponse
    """
    return ProxyCallResponse(
        success=False,
        content="",
        error=IDENTITY_REFUSED_MESSAGE,
        error_code=IDENTITY_REFUSED,
        context=context,
    )


def _correlation_id_str(request: ProxyCallRequest) -> str:
    """stringify the correlation id riding on ``request.context``.

    the wire-level correlation id lives on
    :attr:`CallContext.correlation_id`. log records carry it as a
    string for human consumption; :class:`ProxyCallResponse` itself
    echoes the whole :class:`CallContext` so the response shape stays
    identical to the request. this helper centralizes the log-border
    conversion: returns ``str(request.context.correlation_id)`` when
    present, else the empty string.

    :param request: parsed proxy call request
    :ptype request: ProxyCallRequest
    :return: stringified correlation id or ``""`` when absent
    :rtype: str
    """
    result = ""
    if request.context is not None and request.context.correlation_id is not None:
        result = str(request.context.correlation_id)
    return result


def _forwarded_deadline(caller_deadline: float | None, effective_timeout: float) -> float | None:
    """Clamp the caller's remaining budget to what this proxy will actually wait.

    Three properties, in the order they matter.

    **A caller that says nothing keeps today's wire exactly.** ``None`` in,
    ``None`` out, pruned from the envelope by the caller below -- so every pod
    in the fleet, at any version, sees the bytes it saw before this field
    existed. That is what makes adding this safe to deploy without a fleet
    sweep, and it is deliberate rather than incidental.

    **A caller cannot buy more time than the tool allows.** The proxy stops
    waiting at ``effective_timeout`` whatever the agent hoped for; telling the
    pod otherwise would license work whose answer nobody will read.

    **A caller CAN ask for less**, and that is the whole point of the field
    (SR-G2): an agent with four seconds of patience left should not have a pod
    spend thirty on its behalf.

    :param caller_deadline: the agent's remaining budget, when it declared one
    :ptype caller_deadline: float | None
    :param effective_timeout: this proxy's own wait for the pod, always resolved before a forward
    :ptype effective_timeout: float
    :return: the deadline to forward, or ``None`` to send no deadline at all
    :rtype: float | None
    """
    if caller_deadline is None:
        return None
    return min(caller_deadline, effective_timeout)


def _build_internal_payload(
    request: ProxyCallRequest,
    proxy_assertion: str | None = None,
    *,
    result_subject: str | None = None,
    effective_timeout: float,
    updates: CallUpdates | None = None,
) -> bytes:
    """build internal NATS payload for forwarding to tool pod.

    constructs :class:`CallRequest` from the proxy request, copying
    ``context`` through verbatim so identity dimensions (including
    ``correlation_id`` which now lives exclusively on
    :class:`CallContext`) survive the hop from registry to tool pod.
    ``proxy_assertion`` is the proxy's body-bound signature for the pod
    to verify, or ``None`` when the binding is inert.

    The agent's OWN ``result_subject`` is deliberately not forwarded: the two hops carry independent
    delivery subjects, each naming its own responder, and passing the agent's through would ask the
    pod to publish somewhere it holds no grant.

    :param request: original proxy call request
    :ptype request: ProxyCallRequest
    :param proxy_assertion: the proxy->pod assertion JWS, or ``None``
    :ptype proxy_assertion: str | None
    :param result_subject: the pod-owned subject to deliver the answer on, or ``None`` to keep the
        synchronous reply-inbox path
    :ptype result_subject: str | None
    :param effective_timeout: how long THIS proxy will wait for the pod, used as the ceiling the
        caller's deadline is clamped to
    :ptype effective_timeout: float
    :param updates: the pod's own updates request for this forward (never the caller's, whose subject the pod holds
        no grant on), or ``None``
    :ptype updates: CallUpdates | None
    :return: serialized internal call request bytes
    :rtype: bytes
    """
    internal_request = CallRequest(
        tool_name=request.tool_name,
        tool_version=request.tool_version,
        arguments=request.arguments,
        context=request.context,
        proxy_assertion=proxy_assertion,
        result_subject=result_subject,
        deadline_seconds=_forwarded_deadline(request.deadline_seconds, effective_timeout),
        updates=updates,
    )
    # Dropping unset TOP-LEVEL optionals keeps the envelope to what the caller set.
    # :class:`CallRequest` is a tolerant reader, so a pod predating a field ignores it; a pod
    # released before it was (one whose CallRequest still forbade extras) refused the WHOLE call
    # on an explicit null, and pruning is what keeps a newer registry safe against such a pod
    # until the fleet has moved past it. An absent key and a null key parse identically on a pod
    # new enough to declare the field, so nothing is lost.
    #
    # Scoped to the top level ON PURPOSE, rather than a recursive ``exclude_none``. The nesting
    # that matters here is ``context``, and :class:`CallContext` does NOT forbid extras -- an
    # unknown dimension there is ignored, never fatal -- so it needs no such protection. Pruning
    # it anyway would strip identity dimensions the proxy deliberately stamps as null, including
    # the verified-``user_id``-is-None case that must override a claimed user; those travel as
    # explicit nulls and the tests around them read the wire.
    payload = internal_request.model_dump(mode="json")
    result = json.dumps({key: value for key, value in payload.items() if value is not None}).encode("utf-8")
    return result


def _parse_pod_accept(payload: bytes) -> "CallAccepted | None":
    """read a pod's acknowledgement, or ``None`` when the body is not one.

    Discriminated on the presence of ``accepted`` rather than on a successful parse: both envelopes
    the pod can send here decode without error under a permissive model, so "did it validate" would
    silently classify a real answer as an acknowledgement and then wait for a result that was already
    in hand.

    :param payload: the raw reply bytes from the pod
    :ptype payload: bytes
    :return: the parsed acknowledgement, or ``None`` when the body is a full answer instead
    :rtype: CallAccepted | None
    """
    result: CallAccepted | None = None
    try:
        decoded = json.loads(payload)
    except ValueError, TypeError:
        # NOSILENT: "this is not an acknowledgement" is the answer this function exists to give.
        # the caller then parses the same bytes as a full response, and reports the failure there
        # with the detail, so raising or logging here would double-report one bad payload.
        return None
    if isinstance(decoded, dict) and "accepted" in decoded:
        try:
            result = CallAccepted.model_validate(decoded)
        except ValidationError:
            # NOSILENT: same contract as above -- a body carrying ``accepted`` but not matching the
            # model is handed on as a response and reported there rather than twice.
            result = None
    return result
