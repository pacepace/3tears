"""registry server entry point.

connects to NATS, initializes catalog from KV, starts all
handlers (registration, heartbeat, discovery, call proxy),
and waits for shutdown signal. all handlers subscribe with
queue group for horizontal scaling.

usage: python -m threetears.registry.server
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import inspect
import os
import signal
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, cast

from threetears.core.arrow_pool import use_system_pool_if_installed
from threetears.core.collections import load_declared_collections
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.bucket import (
    bind_collections_bucket,
)
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.coordination.replay_anchor import CollectionReplayAnchor
from threetears.core.coordination.replay_guard import ReplayGuard
from threetears.core.config import DefaultCoreConfig
from threetears.core.security import (
    ISSUE_TIME_FUTURE_TOLERANCE,
    CachedHubJwksProvider,
    DelegatedTokenSigner,
    ProxyAssertionSigner,
    resolve_secret,
)
from threetears.nats import (
    RESULT_RETENTION_SECONDS,
    RESULT_STREAM_SUFFIX,
    NatsClient,
    PersistedCopyBucket,
    Principal,
    Subjects,
    kv_key_scope_for,
)
from threetears.nats.tool_events import TOOL_EVENTS_STREAM_SUFFIX
from threetears.observe import (
    HealthCheck,
    HealthServer,
    HealthTier,
    InflightRequestsGauge,
    cancel_and_wait,
    configure_logging,
    get_logger,
)
from threetears.observe.resilience import retry_with_backoff
from threetears.registry.catalog import ToolCatalog
from threetears.registry.catalog_persistence import catalog_bucket
from threetears.registry.discovery import DiscoveryHandler
from threetears.registry.health import HeartbeatSubscriber
from threetears.registry.heartbeat_collection import HeartbeatCollection
from threetears.registry.l1_cache import create_registry_l1_backend
from threetears.registry.proxy import CallProxy
from threetears.registry.auth import (
    AgentToolAuthorizer,
    AllowAllAuthorizer,
    AllowAllLimitGuard,
    DenyAllAuthorizer,
    EndpointUsageEmitter,
    LimitGuard,
    ProvingRegistryIdentity,
    RegistryIdentity,
    ToolPodAuthenticator,
)
from threetears.registry.config import (
    get_call_timeout,
    get_heartbeat_check_interval,
    get_heartbeat_timeout,
    get_jwks_request_timeout,
    get_delegated_token_signing_key_ref,
    get_proxy_assertion_signing_key_ref,
    get_tool_events_max_age,
    get_tool_events_max_bytes,
)
from threetears.registry.rbac_authorizer import RbacEvaluatorAuthorizer
from threetears.registry.rbac_stack import RegistryRbacStack, build_registry_rbac_stack

if TYPE_CHECKING:
    from threetears.core.security.door_request import PopKey
from threetears.registry.registration import RegistrationHandler

__all__ = [
    "IdentityTokenProvider",
    "RegistryServer",
    "build_heartbeat_collection_registry",
    "nats_connect",
]

#: what every host factory that builds an L3 backend receives beside the connection: the bound
#: :meth:`~threetears.registry.auth.RegistryIdentity.token` of the one identity this process
#: holds, or ``None`` when no host identity is configured. A provider rather than a value because
#: the host re-mints the token in place, and a captured value is expired within the hour.
IdentityTokenProvider = Callable[[], str | None]

#: the usage emitter factory: the connection and the registry's own identity-token provider, so
#: each usage event can prove the registry published it.
UsageEmitterFactory = Callable[["NatsClient", IdentityTokenProvider | None], Awaitable[EndpointUsageEmitter | None]]

#: the usage emitter factory as hosts wrote it before the identity was handed over: the connection
#: alone. Still called, with a warning, so a host need not release in step with this 3tears; its
#: events carry no registry identity, and the hub refuses them from its publisher door's date
#: (2027-01-05). Dropped in the first 3tears release after that date.
LegacyUsageEmitterFactory = Callable[["NatsClient"], Awaitable[EndpointUsageEmitter | None]]

_logger = get_logger(__name__)

# a pop nonce must be remembered at least as long as a proof stays valid. a proof is acceptable
# from `ISSUE_TIME_FUTURE_TOLERANCE` before its iat to `DEFAULT_PROOF_MAX_AGE` after it -- 65s --
# so this covers it with room to spare. it is not the wipe-refusal reach, which follows the
# future tolerance alone.
_POP_NONCE_TTL_SECONDS = 120

#: the pop_nonces bucket's byte bound. One nonce per proof-carrying call, each kept 120 s, so the bucket
#: holds (calls a second) x 120 x (bytes a stored nonce takes) and never grows past it. Measured through
#: ``aibots cluster exec`` reads of ``/jsz`` (NATS2, 2026-11-16): about 155 bytes a nonce, and the busiest
#: rate either cluster has seen is cobalt prod's 5,601 a day since 2026-11-02 (0.065 a second; dev 706 a
#: day; overnight 12 an hour on both), so the bucket holds about 1.2 KB. 1 MiB holds 56 calls a second
#: sustained, 870 times prod's average: a burst that passes it is refused on this bucket alone (the proof
#: is denied, failing closed) rather than filling the NATS servers' shared memory store.
_POP_NONCES_MAX_BYTES = 1 << 20

#: how often a starting replica looks whether the copies its catalog warm-loaded are routable again
_LOADED_COPIES_POLL_SECONDS = 0.25


def build_heartbeat_collection_registry(
    *,
    nats_client: NatsClient,
    l1_backend: SQLiteBackend,
    core_config: DefaultCoreConfig,
) -> tuple[CollectionRegistry, HeartbeatCollection]:
    """build the registry server's own L2-live collection registry and its heartbeat store.

    THE FIRST OF TWO REGISTRIES in this process; :func:`~threetears.registry.rbac_stack.build_registry_rbac_stack`
    builds the second. Both resolve to the same principal and therefore to the same key scope --
    one process, one NATS identity, one scope -- and replicas of the registry share it
    deliberately, because the scope is the SHARING boundary rather than the connection.

    ``HeartbeatCollection`` has **no L3**, so this process's L2 is a SOURCE OF TRUTH and not a
    cache: a key that no longer resolves is a pod liveness record that no longer exists. That is
    also why the scope has to be right rather than merely present -- a wrong one does not miss,
    it loses.

    Extracted from :meth:`RegistryServer._start_handlers` so the scope decision is drivable by a
    test without standing up the whole serve loop, mirroring the reason
    :meth:`RegistryServer.apply_rbac_factory` is a method rather than an inline block.

    :param nats_client: connected canonical NATS wrapper client, used as the L2 tier and as the
        heartbeat collection's own client
    :ptype nats_client: NatsClient
    :param l1_backend: the process-local SQLite L1 tier
    :ptype l1_backend: SQLiteBackend
    :param core_config: collection flush configuration
    :ptype core_config: DefaultCoreConfig
    :return: the configured registry and the heartbeat collection snapped onto it
    :rtype: tuple[CollectionRegistry, HeartbeatCollection]
    :raises L2ScopeNotConfiguredError: never from here -- the scope is supplied in the same call
        that supplies the client, which is what the raise exists to demand
    """
    collection_registry = CollectionRegistry()
    # ``l2_create_if_missing=False``: this process BINDS the shared collections bucket, it never
    # declares it. The hub is the declaring identity, and the registry's own NATS grant carries
    # ``$JS.API.STREAM.INFO.KV_{ns}-collections`` with no ``CREATE`` -- so leaving the default
    # ``True`` would issue a create the broker never answers (a permissions refusal arrives as a
    # deadline, not as an error) before falling through to the bind that was always going to
    # succeed. Binding also RESTORES the config check: the declare path reconciles or falls
    # through silently, while the bind path compares ``allow_direct`` and refuses a bucket this
    # process must not run against.
    collection_registry.configure(
        l1_backend=l1_backend,
        l2_client=nats_client,
        kv_key_scope=kv_key_scope_for(Principal.REGISTRY),
        l2_create_if_missing=False,
    )
    heartbeat_collection = HeartbeatCollection(
        collection_registry,
        core_config,
        nats_client=nats_client,
    )
    return collection_registry, heartbeat_collection


# ---------------------------------------------------------------------------
# NATS connection helper (patched in tests)
# ---------------------------------------------------------------------------


async def nats_connect(
    url: str,
    *,
    namespace: str = "3tears",
    user: str | None = None,
    password: str | None = None,
) -> NatsClient:
    """connect to NATS server via the canonical :class:`NatsClient` wrapper.

    delegates to :meth:`NatsClient.connect` which handles dual-phase
    reconnect, rate-limited error logging, and namespace binding on
    :class:`Subjects`. tests patch this symbol to swap a fake
    transport into :class:`RegistryServer.serve`.

    under enforce-only connection auth (v0.13.9) the registry presents its OWN static
    user/password (NATS ``authorization.users``) so the server applies the registry user's
    coarse subject permissions; the enforcing bus has no ``no_auth_user``, so ``user``/``password``
    are REQUIRED there. ``None`` leaves credential auth off for tests + a non-enforcing bus.

    :param url: NATS server URL
    :ptype url: str
    :param namespace: NATS subject namespace prefix bound on the wrapper
    :ptype namespace: str
    :param user: NATS static username (config-mode ``authorization.users``); ``None`` -> no creds
    :ptype user: str | None
    :param password: NATS static password paired with ``user``; ``None`` -> no creds
    :ptype password: str | None
    :return: connected canonical wrapper client
    :rtype: NatsClient
    """
    return await NatsClient.connect(
        nats_url=url,
        nats_subject_namespace=namespace,
        client_name="registry",
        user=user,
        password=password,
    )


# ---------------------------------------------------------------------------
# RegistryServer
# ---------------------------------------------------------------------------


class RegistryServer:
    """registry server managing all handler lifecycles.

    connects to NATS, initializes tool catalog from KV store,
    starts registration handler, heartbeat monitor, discovery
    handler, and call proxy. handles graceful shutdown on
    SIGINT/SIGTERM signals.
    """

    def __init__(
        self,
        authorizer: AgentToolAuthorizer,
        nats_url: str | None = None,
        namespace: str | None = None,
        heartbeat_check_interval: float | None = None,
        heartbeat_timeout: float | None = None,
        call_timeout: float | None = None,
        kv_bucket: str = "tool_catalog",
        identity_factory: "Callable[[NatsClient], Awaitable[RegistryIdentity]] | None" = None,
        rbac_authorizer_factory: (
            "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[AgentToolAuthorizer]] | None"
        ) = None,
        pod_authenticator: ToolPodAuthenticator | None = None,
        pod_authenticator_factory: (
            "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[ToolPodAuthenticator | None]] | None"
        ) = None,
        health_port: int | None = None,
        limit_guard: "LimitGuard | None" = None,
        limit_guard_factory: (
            "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[LimitGuard | None]] | None"
        ) = None,
        usage_emitter: "EndpointUsageEmitter | None" = None,
        usage_emitter_factory: ("UsageEmitterFactory | LegacyUsageEmitterFactory | None") = None,
        on_shutdown: "Callable[[], Awaitable[None]] | None" = None,
        version: str | None = None,
    ) -> None:
        """initialize registry server.

        :param nats_url: NATS server URL (defaults to THREETEARS_NATS_URL env var)
        :ptype nats_url: str | None
        :param namespace: NATS subject namespace prefix (defaults to THREETEARS_NATS_SUBJECT_NAMESPACE env var)
        :ptype namespace: str | None
        :param heartbeat_check_interval: seconds between heartbeat check sweeps.
            sourced from THREETEARS_REGISTRY_HEARTBEAT_CHECK_INTERVAL env var if not provided.
        :ptype heartbeat_check_interval: float | None
        :param heartbeat_timeout: seconds after which pod is considered dead.
            sourced from THREETEARS_REGISTRY_HEARTBEAT_TIMEOUT env var if not provided.
        :ptype heartbeat_timeout: float | None
        :param call_timeout: timeout in seconds for forwarded tool calls.
            sourced from THREETEARS_REGISTRY_CALL_TIMEOUT env var if not provided.
        :ptype call_timeout: float | None
        :param kv_bucket: NATS KV bucket name for catalog persistence
        :ptype kv_bucket: str
        :param authorizer: initial tool access authorizer; REQUIRED.
            for the standalone production path the caller passes a
            :class:`DenyAllAuthorizer` placeholder + a
            ``rbac_authorizer_factory``; the placeholder denies any
            tool dispatch that races the rbac wiring (a millisecond
            cold-start window) and the server swaps in the factory's
            return value once NATS is connected. fixed-mode callers
            (allow-all dev sandboxes, force-deny kill switches) pass
            the deterministic stub directly with
            ``rbac_authorizer_factory=None`` and the swap step is
            skipped.
        :ptype authorizer: AgentToolAuthorizer
        :param identity_factory: optional async factory taking the connected
            :class:`NatsClient` and returning the host-minted
            :class:`~threetears.registry.auth.RegistryIdentity` this process presents on its L3
            reads. invoked ONCE from :meth:`serve`, before every other factory, which each
            receive its bound ``token``; closed by :meth:`shutdown`. ``None`` (the pure-3tears /
            dev default) hands every factory ``None``, and a factory that needs a token refuses
        :ptype identity_factory: Callable[[NatsClient], Awaitable[RegistryIdentity]] | None
        :param rbac_authorizer_factory: optional async factory taking
            the connected :class:`NatsClient` and the identity token provider
            (:data:`IdentityTokenProvider`, or ``None``) and returning the
            production authorizer. invoked from :meth:`serve` after
            the NATS connection is up + before the catalog handlers
            register their subscriptions, so by the time tool calls
            arrive the authorizer slot already holds the rbac
            implementation. ``None`` keeps the constructor-supplied
            ``authorizer`` for the whole serve loop.
        :ptype rbac_authorizer_factory: Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[AgentToolAuthorizer]] | None
        :param pod_authenticator: tool-pod REGISTRATION authenticator, threaded into the
            :class:`~threetears.registry.registration.RegistrationHandler`. verifies each pod's
            self-minted identity JWT (carried on the manifest) against the pod's stored key and
            returns its allowed namespaces. ``None`` (with ``pod_authenticator_factory`` also
            ``None``) leaves registration in OPEN mode -- every manifest admitted unverified, the
            pure-3tears / dev default. host applications with a pod identity store (the aibots Hub)
            pass this or a factory to CLOSE open mode.
        :ptype pod_authenticator: ToolPodAuthenticator | None
        :param pod_authenticator_factory: optional async factory taking the connected
            :class:`NatsClient` and the identity token provider, and returning the pod
            authenticator (or ``None`` to keep open mode).
            invoked from :meth:`serve` after NATS connects + before the handlers register, mirroring
            ``rbac_authorizer_factory``, so a factory whose authenticator needs a live connection (a
            NATS-proxy-backed tool_pods read) can build against it. takes precedence over
            ``pod_authenticator`` when both are set. ``None`` keeps the constructor-supplied
            ``pod_authenticator`` for the whole serve loop.
        :ptype pod_authenticator_factory: Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[ToolPodAuthenticator | None]] | None
        :param health_port: port the readiness HealthServer binds to;
            defaults to THREETEARS_REGISTRY_HEALTH_PORT env var,
            falling back to 8000. each container in the platform's
            docker stack owns its own port namespace so 8000 is fine
            there; honcho-driven dev runs every Procfile entry in the
            host namespace and the hub uvicorn already binds host:8000,
            so honcho callers MUST set THREETEARS_REGISTRY_HEALTH_PORT
            to a distinct port.
        :ptype health_port: int | None
        :param limit_guard: pre-call spend gate threaded into the
            :class:`~threetears.registry.proxy.CallProxy`. ``None`` (the
            pure-3tears / dev default) wires :class:`AllowAllLimitGuard`
            -- the standalone registry has no counter backend, so it
            does not enforce spend limits. host applications with a
            counter store (the aibots Hub) inject the concrete
            ``KvCallLimitGuard`` (gu-task-15a) here to CLOSE the gate,
            mirroring how ``pod_authenticator`` closes open registration
            mode. the proxy itself REQUIRES a guard (no silent bypass);
            this slot only chooses WHICH guard the standalone server
            wires.
        :ptype limit_guard: LimitGuard | None
        :param limit_guard_factory: optional async factory taking the connected
            :class:`NatsClient` and the identity token provider, and returning the pre-call spend
            gate (or ``None`` to keep the
            constructor-supplied ``limit_guard``). invoked from :meth:`serve` after NATS connects
            + before the handlers register (alongside ``pod_authenticator_factory``), so a guard
            whose counter reads run over the live connection (the aibots Hub's
            NATS-proxy-backed ``KvCallLimitGuard``) can build against it. takes precedence over
            ``limit_guard`` when both are set. ``None`` keeps the constructor-supplied
            ``limit_guard`` (``AllowAllLimitGuard`` by default) for the whole serve loop.
        :ptype limit_guard_factory: Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[LimitGuard | None]] | None
        :param usage_emitter: post-call endpoint-usage emit seam threaded into the
            :class:`~threetears.registry.proxy.CallProxy`. ``None`` (the pure-3tears / dev default)
            means no per-call usage event is published -- the standalone registry has no usage
            pipeline. host applications with a metering bus (the aibots Hub) inject a concrete emitter
            (or a factory) to publish the ``EndpointUsageEvent`` gu-task-16 consumes.
        :ptype usage_emitter: EndpointUsageEmitter | None
        :param usage_emitter_factory: optional async factory taking the connected
            :class:`NatsClient` and the registry's own identity-token provider (``None`` when the
            registry has no identity), and returning the usage emitter (or ``None`` for no emit). invoked
            from :meth:`serve` after NATS connects (alongside ``limit_guard_factory``) so an emitter
            whose publish path needs the live connection can build against it. takes precedence over
            ``usage_emitter`` when both are set. ``None`` keeps the constructor-supplied ``usage_emitter``.
        :ptype usage_emitter_factory: UsageEmitterFactory | LegacyUsageEmitterFactory | None
        :param version: release version the health server echoes on its JSON body and startup
            log. ``python -m threetears.registry`` passes the installed ``3tears-registry``
            distribution's version; ``None`` (an embedding caller that passes none) leaves the
            body's ``version`` null
        :ptype version: str | None
        """
        self._nats_url = nats_url or os.environ.get(
            "THREETEARS_NATS_URL",
            "nats://localhost:4222",
        )
        self._namespace = namespace or os.environ.get(
            "THREETEARS_NATS_SUBJECT_NAMESPACE",
            "3tears",
        )
        # enforce-only connection auth (v0.13.9): the registry connects as its OWN static NATS user
        # (the enforcing dev bus has no ``no_auth_user``). registry is a 3tears-package consumer, so
        # the creds come from the THREETEARS_NATS_ env namespace. unset -> anonymous (tests + a
        # non-enforcing bus); on the enforcing bus the compose / Procfile sets these.
        self._nats_user = os.environ.get("THREETEARS_NATS_USER") or None
        self._nats_password = os.environ.get("THREETEARS_NATS_PASSWORD") or None
        self._heartbeat_check_interval = (
            heartbeat_check_interval if heartbeat_check_interval is not None else get_heartbeat_check_interval()
        )
        self._heartbeat_timeout = heartbeat_timeout if heartbeat_timeout is not None else get_heartbeat_timeout()
        self._call_timeout = call_timeout if call_timeout is not None else get_call_timeout()
        self._tool_events_max_age = get_tool_events_max_age()
        self._tool_events_max_bytes = get_tool_events_max_bytes()
        self._kv_bucket = kv_bucket
        self._authorizer = authorizer
        self._limit_guard: LimitGuard = limit_guard if limit_guard is not None else AllowAllLimitGuard()
        self._identity_factory = identity_factory
        # the one host identity this process holds, built by `apply_identity_factory` and closed
        # by `shutdown`. None until then, and for good when no factory is configured.
        self._identity: RegistryIdentity | None = None
        self._rbac_authorizer_factory = rbac_authorizer_factory
        self._pod_authenticator = pod_authenticator
        self._pod_authenticator_factory = pod_authenticator_factory
        self._limit_guard_factory = limit_guard_factory
        self._usage_emitter: EndpointUsageEmitter | None = usage_emitter
        self._usage_emitter_factory = usage_emitter_factory
        if health_port is not None:
            self._health_port = health_port
        else:
            env_port = os.environ.get("THREETEARS_REGISTRY_HEALTH_PORT")
            self._health_port = int(env_port) if env_port else 8000
        self._nc: "NatsClient | None" = None
        self._catalog = ToolCatalog()
        self._catalog_bucket: PersistedCopyBucket | None = None
        self._collection_registry: CollectionRegistry | None = None
        self._heartbeat_collection: HeartbeatCollection | None = None
        self._registration_handler: RegistrationHandler | None = None
        self._heartbeat_subscriber: HeartbeatSubscriber | None = None
        self._discovery_handler: DiscoveryHandler | None = None
        self._call_proxy: CallProxy | None = None
        self._jwks_provider: CachedHubJwksProvider | None = None
        # a caller-supplied teardown, awaited LAST before the connection closes. It exists
        # because a factory can build something whose lifecycle the server never sees:
        # `_rbac_factory` builds a `RegistryRbacStack`, subscribes its invalidations, and
        # returns only the authorizer -- so `RegistryRbacStack.close()` had no production
        # caller anywhere and its subscriptions outlived the server that made them.
        self._on_shutdown = on_shutdown
        self._version = version
        self._health_server: HealthServer | None = None
        self._inflight_gauge: InflightRequestsGauge | None = None
        self._shutdown_event = asyncio.Event()
        #: the handlers' start-up, which a shutdown stops when it lands first (it can wait a heartbeat timeout)
        self._starting: asyncio.Task[None] | None = None

    async def open_collections_bucket(self, nc: "NatsClient") -> None:
        """bind the shared L2 collections bucket before any collection is wired against it.

        ``coll-task-04a`` KVC-05. Two properties, neither of which survives lazy resolution:

        - **it fails at wiring time, not in a request path.** ``BaseCollection`` resolves the
          bucket in ``_ensure_kv``, on the first read -- so a bucket running a configuration this
          process refuses (``allow_direct`` unset, which puts every KV read back on the
          body-carried form no key-scoped grant can constrain) would surface as a
          ``KvConfigMismatch`` raised under load rather than at startup.
        - **it pins the handle every later opener shares.** ``NatsClient.kv_bucket`` caches by
          full bucket name, so the first open in a process decides the configuration for the
          life of that process. Opening here, before either registry is configured, is what
          makes the two registries' view of the bucket the same one.

        The BIND-not-declare choice, and the two failure classes it distinguishes, belong to
        :func:`threetears.core.collections.bucket.bind_collections_bucket` -- promoted there by
        ``coll-task-07c`` so a tool pod's bootstrap does not become a third hand-written copy of a
        security-relevant startup step. This method stays as the registry's named entry point:
        ``serve()`` calls it, and tests drive it without standing up the serve loop.

        :param nc: connected canonical NATS wrapper client
        :ptype nc: NatsClient
        :return: nothing
        :rtype: None
        :raises KvError: the bucket could not be bound within the attempt budget -- it does not
            exist (nothing has declared it) or this principal is not granted it
        :raises KvConfigMismatch: the live bucket carries a configuration this process refuses
        """
        # component=: several processes bind this same bucket and the interesting failure is
        # an ORDERING one -- which of them reached it before the declaring identity. A bind
        # log that does not say who is speaking cannot answer that.
        await bind_collections_bucket(nc, component="registry")

    async def apply_identity_factory(self, nc: "NatsClient") -> RegistryIdentity | None:
        """build the host identity this process presents on its L3 reads, once.

        Every factory after this one that builds an L3 backend -- the rbac stack's, the pod
        authenticator's, the limit guard's -- receives the SAME identity's bound ``token``, so
        one process performs one host handshake and runs one refresh loop however many backends
        it builds. :meth:`shutdown` closes it. Extracted from :meth:`serve` for the reason the
        other ``apply_*`` methods are: tests drive it without the serve loop.

        no-op when no factory is set.

        :param nc: connected NATS client the host handshakes over
        :ptype nc: NatsClient
        :return: the identity (also held for shutdown), or ``None`` when no factory is set
        :rtype: RegistryIdentity | None
        :raises RegistryIdentityUnavailableError: from the host, when it cannot obtain a token --
            at wiring time, rather than on the first read of a backend that looked built
        """
        if self._identity_factory is not None:
            self._identity = await self._identity_factory(nc)
            _logger.info(
                "registry identity built by the host (L3 requests carry a host-minted token)",
                extra={"extra_data": {"identity": type(self._identity).__name__}},
            )
        return self._identity

    def pop_key_provider(self) -> Callable[[], PopKey | None] | None:
        """the provider of the key the identity's token binds, for an L3 backend to prove the token with.

        The hub's ``l3`` door requires a proof of possession from 2027-01-05. An identity that holds the
        key (:class:`~threetears.registry.auth.ProvingRegistryIdentity`) hands its bound ``pop_key``, read
        per request like the token; any other identity, or none, hands ``None`` and its backends send the
        token alone, which the door accepts until its window closes.

        :return: the identity's bound ``pop_key``, or ``None``
        :rtype: Callable[[], PopKey | None] | None
        """
        identity = self._identity
        return identity.pop_key if isinstance(identity, ProvingRegistryIdentity) else None

    def _identity_token_provider(self) -> IdentityTokenProvider | None:
        """the bound token provider every L3-building factory receives, or ``None``.

        :return: the identity's bound ``token``, or ``None`` when no identity is held
        :rtype: IdentityTokenProvider | None
        """
        result: IdentityTokenProvider | None = None
        if self._identity is not None:
            result = self._identity.token
        return result

    async def apply_rbac_factory(
        self,
        nc: "NatsClient",
    ) -> "AgentToolAuthorizer | None":
        """swap the placeholder authorizer for the live rbac one.

        the constructor receives a ``DenyAllAuthorizer`` placeholder
        while the rbac stack waits for a connected NATS client to back
        its proxy collections + invalidation subscriptions; the
        ``rbac_authorizer_factory`` builds the stack against the live
        connection and returns the live
        :class:`RbacEvaluatorAuthorizer`. extracted from
        :meth:`serve` so tests can exercise the swap without binding
        to private state, and so any other caller assembling the
        server out-of-band (e.g. an integration harness that
        constructs its own NATS connection) can drive the same swap
        through one canonical entry point.

        no-op when the factory is None (fixed-mode authorizers like
        ``AllowAllAuthorizer`` skip the swap because they have no
        live-binding requirement).

        :param nc: connected NATS client the factory needs to back its
            proxy collections + invalidation subscriptions
        :ptype nc: NatsClient
        :return: the new authorizer (also stored on self) when a
            factory was set, ``None`` when the placeholder was kept
        :rtype: AgentToolAuthorizer | None
        """
        result: "AgentToolAuthorizer | None" = None
        if self._rbac_authorizer_factory is not None:
            result = await self._rbac_authorizer_factory(nc, self._identity_token_provider())
            self._authorizer = result
        return result

    async def apply_pod_authenticator_factory(
        self,
        nc: "NatsClient",
    ) -> "ToolPodAuthenticator | None":
        """build the tool-pod registration authenticator from the factory (if one was set).

        mirrors :meth:`apply_rbac_factory`: the constructor may receive a ``pod_authenticator``
        directly (fixed authenticator) OR a ``pod_authenticator_factory`` that needs the live NATS
        connection to back its pod-identity read (e.g. a NATS-proxy-backed tool_pods collection).
        this resolves the factory once NATS is up and stores the result on ``self`` so
        :meth:`_start_handlers` threads it into the :class:`RegistrationHandler`. extracted from
        :meth:`serve` so tests can drive the swap without binding to private state.

        no-op when no factory is set (the constructor-supplied ``pod_authenticator`` -- possibly
        ``None`` for open mode -- is kept).

        :param nc: connected NATS client the factory needs to back its pod-identity read
        :ptype nc: NatsClient
        :return: the resolved authenticator (also stored on self) when a factory was set, else the
            existing ``pod_authenticator``
        :rtype: ToolPodAuthenticator | None
        """
        if self._pod_authenticator_factory is not None:
            self._pod_authenticator = await self._pod_authenticator_factory(nc, self._identity_token_provider())
        return self._pod_authenticator

    async def apply_limit_guard_factory(
        self,
        nc: "NatsClient",
    ) -> "LimitGuard":
        """build the pre-call spend gate from the factory (if one was set).

        mirrors :meth:`apply_pod_authenticator_factory`: the constructor may receive a
        ``limit_guard`` directly OR a ``limit_guard_factory`` that needs the live NATS connection
        to back its counter reads (the aibots Hub's NATS-proxy-backed ``KvCallLimitGuard``). this
        resolves the factory once NATS is up and stores the result on ``self._limit_guard`` so the
        :class:`~threetears.registry.proxy.CallProxy` built later in :meth:`serve` threads in the
        resolved guard. a factory returning ``None`` falls back to :class:`AllowAllLimitGuard` so
        the proxy's no-silent-bypass contract is never violated.

        no-op when no factory is set (the constructor-supplied ``limit_guard`` --
        ``AllowAllLimitGuard`` by default -- is kept).

        :param nc: connected NATS client the factory needs to back its counter reads
        :ptype nc: NatsClient
        :return: the resolved guard (also stored on self) when a factory was set, else the existing
            ``limit_guard``
        :rtype: LimitGuard
        """
        if self._limit_guard_factory is not None:
            self._limit_guard = (
                await self._limit_guard_factory(nc, self._identity_token_provider()) or AllowAllLimitGuard()
            )
        return self._limit_guard

    async def apply_usage_emitter_factory(
        self,
        nc: "NatsClient",
    ) -> "EndpointUsageEmitter | None":
        """build the post-call endpoint-usage emitter from the factory (if one was set).

        mirrors :meth:`apply_limit_guard_factory`: resolves the factory once NATS is up and stores
        the result on ``self._usage_emitter`` so the :class:`~threetears.registry.proxy.CallProxy`
        built later in :meth:`serve` threads in the resolved emitter. a factory returning ``None``
        (or no factory) leaves the emit seam disabled -- the pure-3tears / dev default.

        :param nc: connected NATS client the factory needs to back its publish path
        :ptype nc: NatsClient
        :return: the resolved emitter (also stored on self), or ``None`` when no factory / no emitter
        :rtype: EndpointUsageEmitter | None
        """
        factory = self._usage_emitter_factory
        if factory is not None:
            # the registry's own identity, so each event can prove the registry published it. A
            # host factory written before the identity was handed over takes the client alone, and
            # keeps working: a 3tears upgrade never requires the host to release in lockstep
            if _takes_a_second_argument(factory):
                self._usage_emitter = await cast("UsageEmitterFactory", factory)(nc, self._identity_token_provider())
            else:
                _logger.warning(
                    "usage emitter factory %r takes the connection alone: its usage events carry no registry "
                    "identity, which the hub refuses from its publisher door's date; give it a second "
                    "parameter for the identity-token provider",
                    getattr(factory, "__qualname__", factory),
                )
                self._usage_emitter = await cast("LegacyUsageEmitterFactory", factory)(nc)
        return self._usage_emitter

    async def serve(self) -> None:
        """start registry server and wait for shutdown signal.

        connects to NATS, loads catalog from KV, starts all
        handlers, installs signal handlers, and blocks until
        shutdown is requested.
        """
        self._nc = await nats_connect(
            self._nats_url,
            namespace=self._namespace,
            user=self._nats_user,
            password=self._nats_password,
        )
        _logger.info(
            "connected to NATS",
            extra={"extra_data": {"nats_url": self._nats_url}},
        )

        # open the shared collections bucket EAGERLY, before anything configures an L2 client
        # against it. ``coll-task-04a`` KVC-05: a mismatch resolved lazily lands in a request
        # path under load, and ``NatsClient.kv_bucket`` caches by full bucket name, so whichever
        # call opens the bucket first hands its handle to every collection after it. Both
        # registries in this process are wired downstream of this line.
        await self.open_collections_bucket(self._nc)

        # the host identity FIRST: every factory below that builds an L3 backend receives its
        # bound token, so the host handshakes once for the whole process.
        await self.apply_identity_factory(self._nc)

        # swap in the production rbac authorizer now that NATS is up.
        # extracted to a method so tests can drive the same code path
        # without binding to private state.
        await self.apply_rbac_factory(self._nc)

        # resolve the tool-pod registration authenticator (per-key identity) now that NATS is up,
        # so a factory whose authenticator reads pod identity over the live connection can build
        # against it before the registration handler starts. no-op / open mode when unset.
        await self.apply_pod_authenticator_factory(self._nc)

        # resolve the pre-call spend gate now that NATS is up, so a factory whose counter reads run
        # over the live connection (the Hub's NATS-proxy-backed KvCallLimitGuard) builds against it
        # BEFORE the CallProxy is constructed and captures self._limit_guard. no-op / AllowAll when
        # unset.
        await self.apply_limit_guard_factory(self._nc)

        # resolve the post-call endpoint-usage emitter now that NATS is up, so a host emitter whose
        # publish path needs the live connection builds against it BEFORE the CallProxy captures
        # self._usage_emitter. no-op (emit disabled) when unset.
        await self.apply_usage_emitter_factory(self._nc)

        # the catalog bucket's owner: declares it in the background, warm-loads the catalog once,
        # and writes the catalog back whenever the client creates the bucket again -- a restart
        # that lost the broker's storage takes the bucket, and every registration fails until it
        # is back. the handle it binds follows the client across a renewal or a successor move.
        self._catalog_bucket = catalog_bucket(catalog=self._catalog, client=self._nc, bucket=self._kv_bucket)
        await self._catalog_bucket.start()

        await retry_with_backoff(
            self._ensure_result_stream,
            "registry.result_stream_declare",
        )
        await retry_with_backoff(
            self._ensure_tool_events_stream,
            "registry.tool_events_stream_declare",
        )

        self._starting = asyncio.create_task(self._start_handlers(), name="registry-start-handlers")
        await asyncio.wait({self._starting})
        if self._starting.cancelled():
            # a shutdown landed while the handlers were starting: it stopped them and closes what was started
            await self._shutdown_event.wait()
            return
        self._starting.result()

        self._install_signal_handlers()

        _logger.info(
            "registry server started",
            extra={"extra_data": {"namespace": self._namespace}},
        )

        await self._shutdown_event.wait()

    async def _ensure_result_stream(self) -> None:
        """declare the stream that carries every answer too long to ride the reply inbox.

        Declared HERE, and before the handlers start, because the registry is the one process on both
        sides of that path: it consumes each pod's result and publishes each agent's reply. It is also
        the only participant guaranteed to be running before any call can route at all, so a pod can
        never find itself publishing into a stream that does not exist.

        Both families live on one stream. A subject belongs to exactly one stream on a NATS account,
        the two have identical retention needs, and one name means one JetStream control-plane grant
        per principal rather than two.

        ``max_msgs_per_subject=1`` matters as much as the age bound: each subject is minted for one
        call and answered once, so a retried delivery must replace its predecessor rather than leave a
        stale first answer for the waiter to collect.

        The stream is on memory storage, so a NATS restart deletes it. It is declared once, here,
        through :meth:`threetears.nats.NatsClient.ensure_jetstream_stream`, whose declarations the
        client re-creates with the same config after every reconnect, whatever their storage; before
        it did, every tool call after a broker restart failed with ``stream not found`` until the
        registry was restarted.

        :return: nothing
        :rtype: None
        :raises RuntimeError: when invoked before NATS is connected
        """
        if self._nc is None:
            raise RuntimeError("_ensure_result_stream invoked before NATS connected")
        stream = await self._nc.ensure_jetstream_stream(
            name=RESULT_STREAM_SUFFIX,
            subjects=[
                str(Subjects.tools_result_wildcard()),
                str(Subjects.tools_reply_wildcard()),
            ],
            max_age_seconds=RESULT_RETENTION_SECONDS,
            max_msgs_per_subject=1,
        )
        _logger.info(
            "durable tool-result stream ensured",
            extra={"extra_data": {"stream": stream, "retention_seconds": RESULT_RETENTION_SECONDS}},
        )

    async def _ensure_tool_events_stream(self) -> None:
        """declare the stream that holds every tool pod's own events (:mod:`threetears.nats.tool_events`).

        Declared HERE for the reason the result stream is: the registry is the one platform process every
        deployment runs before a tool pod can register, so a pod never publishes an event into a stream that
        does not exist. The registry reads nothing from it; each event is for the consumers an operator granted
        its pod.

        Limits retention bounded by age (``THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE``, seven days by default) and by
        bytes (``THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES``, 128 MiB by default, the oldest event discarded
        first): an event stays until one bound takes it, read or not, so a consumer that was away catches up
        from the stream, and its durable consumer's acknowledgements keep it from reading an event twice. The
        byte bound is what keeps one pod publishing without limit from filling the servers' memory store. On
        memory storage like every stream the platform declares: a broker restart that takes every copy takes
        the events, and the client re-creates the stream empty.

        :return: nothing
        :rtype: None
        :raises RuntimeError: when invoked before NATS is connected
        """
        if self._nc is None:
            raise RuntimeError("_ensure_tool_events_stream invoked before NATS connected")
        stream = await self._nc.ensure_jetstream_stream(
            name=TOOL_EVENTS_STREAM_SUFFIX,
            subjects=[str(Subjects.tool_pod_events_wildcard())],
            max_age_seconds=self._tool_events_max_age,
            max_bytes=self._tool_events_max_bytes,
        )
        _logger.info(
            "tool pod events stream ensured",
            extra={
                "extra_data": {
                    "stream": stream,
                    "max_age_seconds": self._tool_events_max_age,
                    "max_bytes": self._tool_events_max_bytes,
                }
            },
        )

    async def _start_handlers(self) -> None:
        """initialize and start all registry handlers.

        starts registration handler, heartbeat monitor,
        discovery handler, and call proxy. requires ``serve`` to have
        connected NATS first.

        :raises RuntimeError: when invoked before NATS is connected
        """
        if self._nc is None:
            raise RuntimeError("_start_handlers invoked before NATS connected")
        nc = self._nc
        registration_handler = RegistrationHandler(
            self._catalog,
            namespace=self._namespace,
            authenticator=self._pod_authenticator,
        )
        self._registration_handler = registration_handler
        await retry_with_backoff(
            lambda: registration_handler.start(nc),
            "registry.registration_handler.start",
        )

        # wire the heartbeat collection + subscriber. L1 is a
        # per-process SQLite tier; L2 is the shared NATS connection
        # that also carries the cross-pod invalidation subject.
        l1_backend = create_registry_l1_backend()
        core_config = DefaultCoreConfig(
            collection_flush="ALWAYS",
            collection_flush_tables="",
        )
        collection_registry, heartbeat_collection = build_heartbeat_collection_registry(
            nats_client=nc,
            l1_backend=l1_backend,
            core_config=core_config,
        )
        self._collection_registry = collection_registry
        self._heartbeat_collection = heartbeat_collection
        # log the RESOLVED scope, not just that one was supplied. A wrong-but-present scope
        # reads nothing and writes where no grant names, and its timeout signature is
        # identical to a missing grant -- so without this an operator is told to obtain a
        # grant they already hold.
        _logger.info(
            "registry L2 wired",
            extra={
                "extra_data": {
                    "kv_key_scope": kv_key_scope_for(Principal.REGISTRY),
                    "principal": Principal.REGISTRY.value,
                }
            },
        )
        await collection_registry.start_invalidation_listener(nc)

        heartbeat_subscriber = HeartbeatSubscriber(
            self._catalog,
            heartbeat_collection,
            namespace=self._namespace,
            check_interval=self._heartbeat_check_interval,
            timeout=self._heartbeat_timeout,
        )
        self._heartbeat_subscriber = heartbeat_subscriber
        await retry_with_backoff(
            lambda: heartbeat_subscriber.start(nc),
            "registry.heartbeat_subscriber.start",
        )

        discovery_handler = DiscoveryHandler(
            self._catalog,
            namespace=self._namespace,
        )
        self._discovery_handler = discovery_handler
        await retry_with_backoff(
            lambda: discovery_handler.start(nc),
            "registry.discovery_handler.start",
        )

        # a real JWKS provider that fetches the Hub's published identity-token keys (request/reply)
        # and caches them, so the proxy verifies tokens against live Hub keys before RBAC. fetch is
        # best-effort at start (fail-closed empty cache until the first success); a refresh loop
        # keeps it current through key rotation.
        jwks_provider = CachedHubJwksProvider(nc, request_timeout_seconds=get_jwks_request_timeout())
        await jwks_provider.start()
        self._jwks_provider = jwks_provider

        # the proxy's assertion-signing key (shared secret_ref with the Hub, which publishes its
        # PUBLIC key in the JWKS) is REQUIRED under enforce-only: a registry that cannot sign a
        # proxy->pod assertion would forward unsigned calls every pod is bound to reject. an absent
        # or malformed key must fail startup loudly (the exception propagates out of serve) rather
        # than boot the registry into a silently-broken state.
        proxy_signer = ProxyAssertionSigner.from_secret(resolve_secret(get_proxy_assertion_signing_key_ref()))
        # the delegated-token key: one key for one purpose, optional until the doors' windows close
        delegated_signer = DelegatedTokenSigner.from_secret_ref(get_delegated_token_signing_key_ref())

        # the pop replay guard records each per-call proof nonce for single-use enforcement;
        # always provisioned under enforce-only so a captured pop can never be replayed verbatim
        # for the same call body within the iat freshness window.
        pop_replay_guard = ReplayGuard(
            nc,
            bucket_name="pop_nonces",
            ttl_seconds=_POP_NONCE_TTL_SECONDS,
            max_bytes=_POP_NONCES_MAX_BYTES,
            # the proxy accepts a pop iat up to the platform's future tolerance ahead of its clock;
            # the guard's wipe check is sized for exactly that, and CallProxy refuses a guard that
            # is not. FIVE seconds, so after a broker restart wipes this bucket the guard refuses
            # for ten (the tolerance plus its drift allowance). It was the proof's whole
            # sixty-second leeway once, and a restart cost 65 seconds of refused tool calls.
            verifier_future_tolerance=ISSUE_TIME_FUTURE_TOLERANCE,
            # ANCHORED, and without this EVERY TOOL CALL IS REFUSED for that reach after a FIRST
            # start too, not only after a restart. `pop_nonces` is memory-backed on purpose -- a nonce is burned on
            # every proof-carrying call, so a durable write would sit on the hottest path there
            # is -- which means the bucket dies with the broker. A guard with no anchor cannot
            # tell a bucket it never had from one it lost, so it assumes the worse and applies
            # its creation-time watermark to both: on a FIRST run, where nothing was ever
            # recorded and no replay is possible, every proof issued before the bucket existed
            # is refused as `pop nonce replay`.
            #
            # Observed, not reasoned: a proof issued 0.4s before creation, refused against what
            # was then a 65s reach, surfacing as `pop verification failed (IdentityTokenError)` with the
            # real cause visible only in a log line the default formatter drops. The hub's DPoP
            # guard was given an anchor for exactly this; this one was the twin left behind, and
            # `tests/integration/test_tool_server_registry.py` and `test_timeout_chain.py` in
            # 14-eng-ai-bot have been red on it ever since -- unseen, because that repo's CI
            # runs only `tests/unit/` and `tests/enforcement/`.
            #
            # The anchor is ONE row read once at boot, so it costs the hot path nothing.
            anchor=CollectionReplayAnchor(collection_registry),
        )

        # one in-flight-requests gauge for this registry replica: the CallProxy
        # brackets every dispatch through it, and the HealthServer serves it on
        # ``/metrics`` so KEDA's prometheus scaler can autoscale replicas on
        # aggregate in-flight tool-call load (the queue-group RPC path is not
        # JetStream, so there is no stream backlog for the nats scaler to read).
        inflight_gauge = InflightRequestsGauge("threetears_registry_inflight_requests")
        self._inflight_gauge = inflight_gauge

        call_proxy = CallProxy(
            self._catalog,
            namespace=self._namespace,
            timeout=self._call_timeout,
            authorizer=self._authorizer,
            limit_guard=self._limit_guard,
            usage_emitter=self._usage_emitter,
            inflight_gauge=inflight_gauge,
            jwks_provider=jwks_provider,
            # reactive self-heal on a Hub re-key: a kid-not-in-cache miss triggers ONE immediate,
            # debounced + rate-limited refresh + re-verify, so a valid token signed under a freshly-
            # rotated Hub key heals on the first failed-but-valid call rather than after the steady tick.
            jwks_refresh=jwks_provider.refresh_now,
            proxy_signer=proxy_signer,
            delegated_signer=delegated_signer,
            pop_replay_guard=pop_replay_guard,
        )
        self._call_proxy = call_proxy

        # canonical health endpoints -- consumed by docker compose + k8s probes +
        # the consumer's devx preflight. port 8000 matches the inherited upstream
        # hub Dockerfile HEALTHCHECK so the same probe works whether the container
        # runs as the hub, the registry, or any other consumer of that base. Started before the
        # proxy joins its calls, so the probes are answered (not ready) while it waits.
        health_server = self._build_health_server(inflight_gauge)
        await health_server.start()
        self._health_server = health_server
        # a replica joins the call queue group only once the copies its catalog warm-loaded are routable
        # again: until each pod's next heartbeat they are unavailable, and a call this replica took then
        # was refused TOOL_UNAVAILABLE while every other replica could route it. The other replicas take
        # the calls meanwhile, and a pod that died is waited for no longer than a live pod's heartbeat
        # could take (the heartbeat timeout).
        await self._hold_calls_for_loaded_copies()
        await retry_with_backoff(
            lambda: call_proxy.start(nc),
            "registry.call_proxy.start",
        )

    async def _hold_calls_for_loaded_copies(self) -> None:
        """return once the catalog's warm load has landed, and the copies it brought in are routable again, gone, or
        past waiting for (each wait bounded by the heartbeat timeout).

        Says what it waits on when it starts, and how it ended: settled, or the heartbeat timeout passed with the
        copies still unrouted (named -- their pods never came back), so a replica held not-ready for the whole
        window is explained in its own log.

        :return: nothing
        :rtype: None
        """
        window = self._heartbeat_timeout
        # the warm load runs in the background (catalog_persistence): a replica that looked before it landed
        # would find nothing loaded, nothing to wait for, and join with its copies about to arrive unavailable
        bucket = self._catalog_bucket
        if bucket is not None and not await bucket.wait_loaded(timeout=window):
            _logger.warning(
                "registry joins its call group before its catalog bucket could be loaded",
                extra={"extra_data": {"bucket": bucket.name, "waited_seconds": window}},
            )
            return
        pending = self._catalog.loaded_copies_pending()
        if self._catalog.loaded_copies_settled(window):
            return
        started = time.monotonic()
        _logger.info(
            "registry holds its calls until the copies its catalog warm-loaded are routable again",
            extra={"extra_data": {"copies_waiting": len(pending), "window_seconds": window}},
        )
        while not self._catalog.loaded_copies_settled(window):
            await asyncio.sleep(_LOADED_COPIES_POLL_SECONDS)
        unrouted = sorted(self._catalog.loaded_copies_pending())
        waited = round(time.monotonic() - started, 3)
        if unrouted:
            _logger.warning(
                "registry joins its call group with warm-loaded copies whose pods never announced again",
                extra={
                    "extra_data": {
                        "waited_seconds": waited,
                        "window_seconds": window,
                        "unrouted": [f"{full_name}@{pod_id}" for full_name, pod_id in unrouted],
                    }
                },
            )
        else:
            _logger.info(
                "registry joins its call group: every warm-loaded copy is routable again or gone",
                extra={"extra_data": {"waited_seconds": waited}},
            )

    def _build_health_server(self, inflight_gauge: InflightRequestsGauge) -> HealthServer:
        """build the registry's canonical health server, NOT yet started.

        :param inflight_gauge: the proxy's in-flight gauge served on ``/metrics``
        :ptype inflight_gauge: InflightRequestsGauge
        :return: configured health server carrying this registry's version
        :rtype: HealthServer
        """
        result = HealthServer(
            port=self._health_port,
            service_name="registry",
            metrics_provider=inflight_gauge.render,
            version=self._version,
            checks=[
                # key liveness on REAL NATS health (is_closed / is_healthy), NOT
                # is_connected -- the latter is a stale-socket flag that stays True
                # through a terminal close or a persistent auth / overflow wedge, so
                # a probe on it reports healthy forever with a dead registry (the
                # silent-zombie bug). a transient reconnect keeps this True so
                # forever-reconnect never flaps liveness into a restart loop.
                HealthCheck(
                    name="nats",
                    probe=lambda: self._nc is not None and not self._nc.is_closed and self._nc.is_healthy,
                    tier=HealthTier.LIVE,
                ),
                # a replica whose intake or routing subscription is unbound cannot
                # learn about tool pods or route a call, so it leaves rotation. NOT
                # liveness: the usual cause is a NATS outage, which a restart does
                # not fix and which self-heals on reconnect.
                HealthCheck(
                    name="registration_subscribed",
                    probe=lambda: (
                        self._registration_handler is not None and self._registration_handler.subscription_active
                    ),
                    tier=HealthTier.READY,
                ),
                HealthCheck(
                    name="call_proxy_subscribed",
                    probe=lambda: self._call_proxy is not None and self._call_proxy.subscription_active,
                    tier=HealthTier.READY,
                ),
                # a replica whose catalog writes keep failing answers every registration with
                # CATALOG_UNAVAILABLE, so it leaves rotation after a short streak of failed writes
                # and returns at the next write that lands -- while it is out, every registration
                # writes its entry whether or not it changed, so any pod's next heartbeat brings a
                # write even on an idle platform (a failed delete is never retried itself: its entry
                # is gone from memory). NOT liveness, for the reason the two checks above are
                # not: the usual cause is a NATS outage, which a restart does not fix, and a
                # terminal close is already the `nats` check's to report -- the catalog's bucket
                # writes through the client's current connection, so its writes fail on a closed
                # connection only when the client's own connection is closed.
                # NOT-READY while a warm-loaded copy waits for its pod's heartbeat (at most the heartbeat
                # timeout), so a rollout keeps the replicas that can route until this one can too
                HealthCheck(
                    name="catalog_revived",
                    probe=lambda: self._catalog.loaded_copies_settled(self._heartbeat_timeout),
                    tier=HealthTier.READY,
                ),
                HealthCheck(
                    name="catalog_persisting",
                    probe=lambda: self._catalog.persisting,
                    tier=HealthTier.READY,
                ),
                # readiness gate: report NOT-READY until the Hub JWKS cache has had its first
                # successful fetch. before it warms, the proxy verifies every identity token against
                # an EMPTY keyset and rejects fail-closed (IDENTITY_REFUSED), so a k8s
                # readiness probe that flipped ready too early would route calls the proxy is
                # guaranteed to fail. gating on is_warmed keeps the registry out of rotation until it
                # can actually verify a token.
                HealthCheck(
                    name="jwks_warmed",
                    probe=lambda: self._jwks_provider is not None and self._jwks_provider.is_warmed,
                    tier=HealthTier.READY,
                ),
            ],
        )
        return result

    def _install_signal_handlers(self) -> None:
        """install SIGINT and SIGTERM handlers for graceful shutdown."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._request_shutdown)

    def _request_shutdown(self) -> None:
        """signal shutdown request from signal handler."""
        _logger.info("shutdown signal received")
        asyncio.ensure_future(self.shutdown())

    async def shutdown(self) -> None:
        """gracefully shut down registry server.

        stops all handlers, drains NATS subscriptions, and
        closes NATS connection.
        """
        _logger.info("shutting down registry server")

        # a start-up still under way (holding its calls for the warm-loaded copies, say) is stopped first, or it
        # keeps starting handlers on the connection being closed below
        if self._starting is not None:
            await cancel_and_wait(self._starting)

        if self._health_server is not None:
            await self._health_server.stop()
        if self._call_proxy is not None:
            await self._call_proxy.stop()
        if self._jwks_provider is not None:
            await self._jwks_provider.stop()
        if self._discovery_handler is not None:
            await self._discovery_handler.stop()
        if self._heartbeat_subscriber is not None:
            await self._heartbeat_subscriber.stop()
        if self._registration_handler is not None:
            await self._registration_handler.stop()
        if self._catalog_bucket is not None:
            await self._catalog_bucket.stop()

        # BEFORE the connection closes, and not optional. `startup` calls
        # `start_invalidation_listener`, and every other component it starts is stopped
        # above -- this one was skipped, so the subscription outlived the server that owned
        # it. `stop_invalidation_listener` is a no-op when no listener is live, so this is
        # safe on a partial startup, which is why it is unconditional rather than guarded.
        if self._collection_registry is not None:
            await self._collection_registry.stop_invalidation_listener()
            # the same pairing for work a collection started itself: a write-behind
            # coordination collection's flusher owes one last flush before the loop closes.
            await self._collection_registry.close_collections()
        # whatever a factory built and the server never saw -- today the rbac stack's own
        # invalidation subscriptions.
        if self._on_shutdown is not None:
            await self._on_shutdown()
        # the host identity LAST of the components, because everything above reads through its
        # token, and before the connection closes, because the host's refresh loop handshakes
        # over it. Without this the refresh loop outlived the server that started it.
        if self._identity is not None:
            await self._identity.close()
            self._identity = None

        if self._nc is not None:
            await self._nc.shutdown()

        self._shutdown_event.set()
        _logger.info("registry server stopped")


def _run_server() -> None:
    """create and run registry server in asyncio event loop.

    authorization mode resolution:

    1. ``THREETEARS_REGISTRY_ALLOW_ALL_TOOLS=true`` -> the
       :class:`~threetears.registry.auth.AllowAllAuthorizer`. test
       fixtures and dev sandboxes that intentionally bypass rbac.
    2. otherwise -> the production
       :class:`~threetears.registry.rbac_authorizer.RbacEvaluatorAuthorizer`
       wired against a self-contained
       :class:`~threetears.registry.rbac_stack.RegistryRbacStack`
       (NATS-proxy backed Collections + ACL cache + invalidation
       subscribers). the standalone registry no longer falls back
       to ``DenyAllAuthorizer`` -- the previous fallback existed
       only because the rbac wiring required hub-side loaders we
       could not construct from the standalone entrypoint. now the
       Collections snap a NATS-proxy L3 backend pinned to
       :data:`PLATFORM_RBAC_READ_NAMESPACE` and read through the
       hub broker's read-only carve-out, so the registry can
       authorize tool calls in any deployment that has a reachable
       hub broker (i.e. every real deployment).

    note: the rbac-stack construction is synchronous; the
    invalidation subscriptions are bound asynchronously after the
    registry's NATS connection comes up (see
    :meth:`RegistryServer._start_handlers` -- the rbac stack rides
    the same client). returning ``DenyAllAuthorizer`` only happens
    when the operator explicitly opts in via
    ``THREETEARS_REGISTRY_FORCE_DENY_ALL=true``, which exists
    purely as a panic-button kill switch for misconfigured prod
    deployments.
    """
    configure_logging(level="INFO")
    # Arrow's memory pool: the system allocator in this serving process, before it builds anything (core's
    # arrow_pool; core's keyed reads load pyarrow here when it is installed, and mimalloc held the serving thread
    # 5-15 ms in about a quarter of Arrow builds, arrow_copy 2026-11-15)
    use_system_pool_if_installed()
    # every listed collection module, imported once before serving, so the registry lookups know every declared
    # table (threetears.core.collections.manifest)
    load_declared_collections()

    allow_all = (
        os.environ.get(
            "THREETEARS_REGISTRY_ALLOW_ALL_TOOLS",
            "",
        ).lower()
        == "true"
    )
    force_deny = (
        os.environ.get(
            "THREETEARS_REGISTRY_FORCE_DENY_ALL",
            "",
        ).lower()
        == "true"
    )

    authorizer: AgentToolAuthorizer
    rbac_authorizer_factory: "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[AgentToolAuthorizer]] | None" = None
    # Bound HERE, above the mode branch, and not inside the rbac arm that fills it. The
    # teardown closure below reads it unconditionally, so binding it in one arm made
    # `shutdown()` raise `NameError` under `THREETEARS_REGISTRY_ALLOW_ALL_TOOLS=true` and
    # under `THREETEARS_REGISTRY_FORCE_DENY_ALL=true` -- and forced-deny is the production
    # kill-switch, so the panic button stopped draining cleanly. Empty in those modes, which
    # is exactly right: no factory ran, so there is nothing to close.
    built_rbac_stacks: list["RegistryRbacStack"] = []

    if allow_all:
        authorizer = AllowAllAuthorizer()
        _logger.warning(
            "registry running in allow-all mode (THREETEARS_REGISTRY_ALLOW_ALL_TOOLS=true)",
            extra={"extra_data": {"mode": "allow_all"}},
        )
    elif force_deny:
        authorizer = DenyAllAuthorizer()
        _logger.warning(
            "registry running in forced deny-all mode "
            "(THREETEARS_REGISTRY_FORCE_DENY_ALL=true). every tool "
            "dispatch will be denied -- intentional kill-switch.",
            extra={"extra_data": {"mode": "deny_all_forced"}},
        )
    else:
        # default production path: deny-all placeholder *until* the
        # NATS connection comes up + the rbac stack is constructed
        # against it. the placeholder denies any dispatch that races
        # the wiring (a cold-start window of milliseconds); once the
        # rbac stack is live the server swaps in the real authorizer.
        authorizer = DenyAllAuthorizer()

        async def _rbac_factory(nc: NatsClient, identity_token: IdentityTokenProvider | None) -> AgentToolAuthorizer:
            namespace = os.environ.get(
                "THREETEARS_NATS_SUBJECT_NAMESPACE",
                "3tears",
            )
            # the server built the host identity before calling this, and hands every
            # L3-building factory the same bound token. None means no host identity is
            # configured, which the stack refuses at wiring time.
            l1_backend = create_registry_l1_backend()
            stack = build_registry_rbac_stack(
                nats_client=nc,
                subject_namespace=namespace,
                l1_backend=l1_backend,
                identity_token=identity_token,
                # the same identity's key, so every L3 read proves its token at the l3 door. `server` is
                # bound below; this factory runs only once serve() has built the identity
                pop_key=server.pop_key_provider(),
            )
            await stack.subscribe_invalidations()
            # hand the stack to the server's teardown. Without this the subscriptions this
            # call just made outlive the server: the factory returns only the authorizer, so
            # `RegistryRbacStack.close()` had no production caller in this package at all.
            built_rbac_stacks.append(stack)
            _logger.info(
                "registry running with RbacEvaluatorAuthorizer (rbac stack wired against system.platform.rbac proxy)",
                extra={"extra_data": {"mode": "rbac"}},
            )
            return RbacEvaluatorAuthorizer(
                acl_cache=stack.acl_cache,
                namespace_collection=stack.namespace_collection,
            )

        rbac_authorizer_factory = _rbac_factory

    async def _close_rbac_stacks() -> None:
        """release every rbac stack the factory built.

        ``close`` is idempotent and empties its own handle list, so a stack closed twice
        releases nothing the second time.

        :return: nothing
        :rtype: None
        """
        for stack in built_rbac_stacks:
            await stack.close()

    server = RegistryServer(
        authorizer=authorizer,
        identity_factory=_resolve_identity_factory(),
        rbac_authorizer_factory=rbac_authorizer_factory,
        on_shutdown=_close_rbac_stacks,
        pod_authenticator_factory=_resolve_pod_authenticator_factory(),
        limit_guard_factory=_resolve_limit_guard_factory(),
        usage_emitter_factory=_resolve_usage_emitter_factory(),
        version=importlib.metadata.version("3tears-registry"),
    )
    asyncio.run(server.serve())


def _resolve_identity_factory() -> "Callable[[NatsClient], Awaitable[RegistryIdentity]] | None":
    """resolve the host's identity factory from a configurable plugin path, if one is configured.

    3tears stays host-agnostic, and identity is the sharpest case of that: the token the
    L3 broker demands is minted by the HOST, over a handshake protocol 3tears does not
    define and against a principal store 3tears cannot read. So the factory is supplied
    out-of-band via ``THREETEARS_REGISTRY_IDENTITY_TOKEN_PROVIDER_FACTORY``, a
    ``module:callable`` dotted path pointing at a host-provided async factory --
    ``Callable[[NatsClient], Awaitable[RegistryIdentity]]`` -- which
    :meth:`RegistryServer.serve` invokes ONCE when the connection is up and
    :meth:`RegistryServer.shutdown` closes. The aibots Hub points it at
    ``aibots.hub.tools.registry_identity:identity_token_provider_factory``, which signs a
    connect JWT with the registry's own key, performs the Hub handshake and starts the
    refresh loop that keeps the token fresh until the server closes it.

    UNSET -> ``None``: every factory receives no token provider, and
    :func:`~threetears.registry.rbac_stack.build_registry_rbac_stack` turns that into a
    wiring-time refusal. That is deliberate rather than a degraded mode: unlike the other
    three hooks there is no weaker-but-working fallback, because a broker that refuses an
    unidentified request leaves nothing to fall back TO.

    :return: the resolved factory, or ``None`` when the env var is unset
    :rtype: Callable[[NatsClient], Awaitable[RegistryIdentity]] | None
    :raises ValueError: when the env var is set but not a ``module:callable`` dotted path
    :raises ImportError / AttributeError: when the path does not resolve (fail loud -- a
        misconfigured identity plugin must crash startup, never silently drop to unidentified)
    """
    spec = os.environ.get("THREETEARS_REGISTRY_IDENTITY_TOKEN_PROVIDER_FACTORY", "").strip()
    result: "Callable[[NatsClient], Awaitable[RegistryIdentity]] | None" = None
    if spec:
        module_name, sep, attr = spec.partition(":")
        if not module_name or not sep or not attr:
            raise ValueError(
                "THREETEARS_REGISTRY_IDENTITY_TOKEN_PROVIDER_FACTORY must be a "
                f"'module:callable' dotted path; got {spec!r}"
            )
        module = importlib.import_module(module_name)
        result = getattr(module, attr)
        _logger.info(
            "registry identity factory wired (L3 requests will carry a host-minted token)",
            extra={"extra_data": {"factory": spec}},
        )
    return result


def _resolve_pod_authenticator_factory() -> (
    "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[ToolPodAuthenticator | None]] | None"
):
    """resolve the tool-pod REGISTRATION authenticator factory from a configurable plugin path.

    3tears stays host-agnostic: the standalone registry cannot know how a given deployment stores
    its tool-pod identities, so the authenticator factory is supplied out-of-band via
    ``THREETEARS_REGISTRY_POD_AUTHENTICATOR_FACTORY``, a ``module:callable`` dotted path the operator
    points at a host-provided factory (e.g. the aibots Hub's
    ``aibots.hub.tools.registry_auth:pod_authenticator_factory``, which verifies each pod's
    self-minted identity JWT against the pod's stored public key). the referenced object is the async
    factory itself -- ``Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[ToolPodAuthenticator |
    None]]`` -- invoked by :meth:`RegistryServer.serve` once NATS is up, with the process's one identity
    token provider. UNSET -> ``None`` -> OPEN registration mode (the
    pure-3tears / dev default; nothing to verify against without a host identity store).

    :return: the resolved factory, or ``None`` when the env var is unset
    :rtype: Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[ToolPodAuthenticator | None]] | None
    :raises ValueError: when the env var is set but not a ``module:callable`` dotted path
    :raises ImportError / AttributeError: when the path does not resolve (fail loud -- a
        misconfigured authenticator plugin must crash startup, never silently drop to open mode)
    """
    spec = os.environ.get("THREETEARS_REGISTRY_POD_AUTHENTICATOR_FACTORY", "").strip()
    result: "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[ToolPodAuthenticator | None]] | None" = None
    if spec:
        module_name, sep, attr = spec.partition(":")
        if not module_name or not sep or not attr:
            raise ValueError(
                f"THREETEARS_REGISTRY_POD_AUTHENTICATOR_FACTORY must be a 'module:callable' dotted path; got {spec!r}"
            )
        module = importlib.import_module(module_name)
        result = getattr(module, attr)
        _logger.info(
            "registry tool-pod registration authenticator wired (per-key identity verify enabled)",
            extra={"extra_data": {"factory": spec}},
        )
    return result


def _resolve_limit_guard_factory() -> (
    "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[LimitGuard | None]] | None"
):
    """resolve the pre-call spend-gate factory from a configurable plugin path.

    3tears stays host-agnostic: the standalone registry has no counter backend, so the limit-guard
    factory is supplied out-of-band via ``THREETEARS_REGISTRY_LIMIT_GUARD_FACTORY``, a
    ``module:callable`` dotted path the operator points at a host-provided factory (the aibots Hub's
    ``aibots.hub.tools.registry_auth:limit_guard_factory``, which builds a NATS-proxy-backed
    ``KvCallLimitGuard`` over the usage counters). the referenced object is the async factory itself
    -- ``Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[LimitGuard | None]]`` -- invoked by
    :meth:`RegistryServer.serve` once NATS is up, with the process's one identity token provider. UNSET -> ``None`` -> the constructor default
    ``AllowAllLimitGuard`` (the pure-3tears / dev default; no counter store to enforce against).

    :return: the resolved factory, or ``None`` when the env var is unset
    :rtype: Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[LimitGuard | None]] | None
    :raises ValueError: when the env var is set but not a ``module:callable`` dotted path
    :raises ImportError / AttributeError: when the path does not resolve (fail loud -- a
        misconfigured limit-guard plugin must crash startup, never silently drop to allow-all)
    """
    spec = os.environ.get("THREETEARS_REGISTRY_LIMIT_GUARD_FACTORY", "").strip()
    result: "Callable[[NatsClient, IdentityTokenProvider | None], Awaitable[LimitGuard | None]] | None" = None
    if spec:
        module_name, sep, attr = spec.partition(":")
        if not module_name or not sep or not attr:
            raise ValueError(
                f"THREETEARS_REGISTRY_LIMIT_GUARD_FACTORY must be a 'module:callable' dotted path; got {spec!r}"
            )
        module = importlib.import_module(module_name)
        result = getattr(module, attr)
        _logger.info(
            "registry pre-call limit guard wired (spend enforcement enabled)",
            extra={"extra_data": {"factory": spec}},
        )
    return result


def _takes_a_second_argument(factory: Callable[..., object]) -> bool:
    """whether ``factory`` accepts a second positional argument.

    :param factory: a host-supplied factory
    :ptype factory: Callable[..., object]
    :return: True when it takes two positional arguments, or any number
    :rtype: bool
    """
    try:
        parameters = list(inspect.signature(factory).parameters.values())
    except TypeError, ValueError:
        parameters = []
    positional = [p for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return len(positional) >= 2 or any(p.kind is p.VAR_POSITIONAL for p in parameters)


def _resolve_usage_emitter_factory() -> "UsageEmitterFactory | LegacyUsageEmitterFactory | None":
    """resolve the post-call endpoint-usage emitter factory from a configurable plugin path.

    3tears stays host-agnostic: the standalone registry has no metering bus, so the usage emitter is
    supplied out-of-band via ``THREETEARS_REGISTRY_USAGE_EMITTER_FACTORY``, a ``module:callable``
    dotted path the operator points at a host-provided factory (the aibots Hub's factory that
    publishes an ``EndpointUsageEvent`` on the metering subject gu-task-16 consumes). the referenced
    object is the async factory itself, taking the connected client and the registry's own
    identity-token provider (so each event can prove the registry published it), invoked by
    :meth:`RegistryServer.serve` once NATS is up. UNSET -> ``None`` -> no per-call usage emit (the
    pure-3tears / dev default; no metering pipeline to publish to).

    :return: the resolved factory, or ``None`` when the env var is unset
    :rtype: UsageEmitterFactory | LegacyUsageEmitterFactory | None
    :raises ValueError: when the env var is set but not a ``module:callable`` dotted path
    :raises ImportError / AttributeError: when the path does not resolve (fail loud -- a
        misconfigured emitter plugin must crash startup, never silently drop usage events)
    """
    spec = os.environ.get("THREETEARS_REGISTRY_USAGE_EMITTER_FACTORY", "").strip()
    result: "UsageEmitterFactory | LegacyUsageEmitterFactory | None" = None
    if spec:
        module_name, sep, attr = spec.partition(":")
        if not module_name or not sep or not attr:
            raise ValueError(
                f"THREETEARS_REGISTRY_USAGE_EMITTER_FACTORY must be a 'module:callable' dotted path; got {spec!r}"
            )
        module = importlib.import_module(module_name)
        result = getattr(module, attr)
        _logger.info(
            "registry endpoint-usage emitter wired (per-call usage events enabled)",
            extra={"extra_data": {"factory": spec}},
        )
    return result
