"""registry-side rbac stack for the standalone ``_run_server()`` entrypoint.

mirrors the agent SDK's
:func:`aibots_agents.runtime.three_tier_stack.build_three_tier_stack`
with the agent-specific bits stripped: there is no agent identity
on the registry process, no agent main pool, no agent-owned
Collections. what remains is the rbac surface the
:class:`~threetears.registry.rbac_authorizer.RbacEvaluatorAuthorizer`
needs to resolve ``tool.call`` decisions:

- one :class:`NatsProxyL3Backend` pinned to
  :data:`PLATFORM_RBAC_READ_NAMESPACE` (``system.platform.rbac``).
  the hub broker's read-only carve-out admits SELECT against this
  namespace regardless of the SQL target table -- the registry uses
  this single pool for the four rbac metadata tables AND for
  the hub's ``namespaces`` (read-only lookups during authorization).
- five canonical Collections from :mod:`threetears.agent.acl`
  (``NamespaceCollection`` + ``Group`` / ``GroupMember`` / ``Role`` /
  ``RoleAssignment``).
- :class:`CollectionMembershipLoader` + :class:`CollectionGrantLoader`
  fronting the four rbac metadata Collections.
- :class:`AclCache` three-layer cache, evicted row by row from the
  access tables' row broadcasts and following their write generations
  (:func:`threetears.agent.acl.generation_follow.follow_access_tables`);
  nothing in it has an age.

construction is synchronous; callers invoke
:meth:`RegistryRbacStack.subscribe_invalidations` after start so the
sync-vs-async split mirrors the agent stack pattern.

the registry HAS a real identity, and the broker reads it off a
signature rather than off the request body. Its principal is a row in
the host's agent table keyed by
:data:`REGISTRY_SERVICE_SENTINEL_AGENT_ID`, and every
:class:`NatsProxyL3Backend` request carries an identity token the HOST
minted after verifying a connect JWT the registry signed with its own
provisioned Ed25519 key. ``agent_id`` is still passed for log
correlation, but it decides nothing: the broker resolves the principal
from the verified token, and a request carrying no token is refused.

The token is short-lived and re-minted in place, and a lifted token must be worth nothing, so
:func:`build_registry_rbac_stack` takes the :class:`~threetears.registry.auth.RegistryIdentity`
itself -- its current token and the key the token names, both read per request -- and
:func:`registry_l3_backend` is the one place a registry process turns it into a backend. See
:class:`RegistryIdentityUnavailableError` for what happens when a half is missing. Obtaining an
identity is the HOST's job (3tears knows no handshake protocol); the standalone entrypoint resolves a
host-supplied factory from ``THREETEARS_REGISTRY_IDENTITY_TOKEN_PROVIDER_FACTORY``, and the server
builds the identity once and hands it to every factory.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import NAMESPACE_DNS, UUID, uuid5

from threetears.agent.acl import (
    AclCache,
    CollectionGrantLoader,
    CollectionMembershipLoader,
    GroupCollection,
    GroupMemberCollection,
    NamespaceCollection,
    RoleAssignmentCollection,
    RoleCollection,
)
from threetears.agent.acl.generation_follow import AccessTableFollowing, follow_access_tables
from threetears.core.backends import BrokerGenerationSource
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.namespaces import PLATFORM_RBAC_READ_NAMESPACE
from threetears.epoch import EpochGenerationReader
from threetears.nats import NatsClient, Principal, kv_key_scope_for
from threetears.observe import get_logger

if TYPE_CHECKING:
    from threetears.registry.auth import RegistryIdentity

__all__ = [
    "REGISTRY_SERVICE_SENTINEL_AGENT_ID",
    "PLATFORM_RBAC_READ_NAMESPACE",
    "RegistryIdentityUnavailableError",
    "RegistryRbacStack",
    "build_registry_rbac_stack",
    "registry_l3_backend",
    "require_registry_identity",
]


log = get_logger(__name__)


#: re-exported from :mod:`threetears.core.namespaces`, where the name is
#: declared once. It stays in this module's ``__all__`` because consumers
#: import it from here, and it is not imported from the deploying
#: platform's own broker module so this package keeps a host-independent
#: dependency graph -- the host is free to evolve its carve-out internally
#: as long as the canonical name stays the same.


#: deterministic uuid5 naming the registry's principal. It is passed as
#: the ``agent_id`` on every :class:`NatsProxyL3Backend` request for log
#: correlation, and it is ALSO the id of the row the host stores this
#: service's Ed25519 public key against -- so a host that admits the
#: registry's reads admits them because the identity token names THIS id
#: and the signature behind it verified, never because the request body
#: said so. Deterministic across restarts because it is a stored
#: principal id, not a per-process handle.
REGISTRY_SERVICE_SENTINEL_AGENT_ID: UUID = uuid5(
    NAMESPACE_DNS,
    "threetears.registry.service-sentinel",
)


class RegistryIdentityUnavailableError(RuntimeError):
    """the registry cannot prove who it is, so no L3 backend is built at all.

    The host broker resolves the caller from a signed identity token and refuses a
    request that carries none. A backend built without a provider therefore raises on
    its FIRST query -- after the process has reported itself up, and from whichever
    request path happened to touch L3 first. That reads as an intermittent data-layer
    fault rather than as a missing credential, which is the shape this error exists to
    remove: the refusal happens at wiring, once, naming the cause.
    """


@dataclass
class RegistryRbacStack:
    """bundle of rbac primitives constructed for the registry process.

    :param l1_backend: in-process SQLite backend the rbac Collections
        snap as their L1 tier (warm reads stay in-process)
    :ptype l1_backend: SQLiteBackend
    :param registry: collection registry with the rbac pool bound and
        the L1 backend wired
    :ptype registry: CollectionRegistry
    :param namespace_collection: canonical
        :class:`NamespaceCollection`; consumed by
        :class:`RbacEvaluatorAuthorizer` for the
        ``get_by_name(canonical_tool_name)`` lookup
    :ptype namespace_collection: NamespaceCollection
    :param acl_cache: canonical :class:`AclCache` with membership +
        grant loaders fronting the four rbac metadata Collections;
        consumed by :class:`RbacEvaluatorAuthorizer` for the
        ``evaluate_decision`` hot path
    :ptype acl_cache: AclCache
    """

    l1_backend: SQLiteBackend
    registry: CollectionRegistry
    namespace_collection: NamespaceCollection
    group_collection: GroupCollection
    group_member_collection: GroupMemberCollection
    role_collection: RoleCollection
    role_assignment_collection: RoleAssignmentCollection
    membership_loader: CollectionMembershipLoader
    grant_loader: CollectionGrantLoader
    acl_cache: AclCache
    nats_client: NatsClient
    subject_namespace: str
    _following: AccessTableFollowing | None = None

    @property
    def access_tables_followed(self) -> bool:
        """whether the acl cache is following every access table it is derived from.

        ``False`` before :meth:`subscribe_invalidations`, and while any table's generation watch
        keeps failing (the cache then serves nothing it holds, and asks its loaders every time).

        :return: the follower's health
        :rtype: bool
        """
        return self._following is not None and self._following.healthy

    async def subscribe_invalidations(self) -> None:
        """start the collection listener, and follow the access tables with the acl cache.

        The listener carries every collection write into this registry's five Collections' L1
        and, through them, row by row into the :class:`AclCache`. This registry is L2-live --
        every collection on it takes ``nats_client=`` directly -- so without the listener its L1
        serves rows a peer replica has already replaced, for the life of the process.

        The access tables carry write generations (epoch-task-06), followed by watching their
        generation keys, so a missed broadcast drops what was derived from the table rather than
        serving it. Nothing else invalidates the cache.

        :return: nothing
        :rtype: None
        """
        await self.registry.start_invalidation_listener(self.nats_client)
        if self._following is None:
            self._following = follow_access_tables(
                self.registry, self.acl_cache, EpochGenerationReader(self.nats_client)
            )
        log.info("registry rbac stack follows the access tables")

    async def close(self) -> None:
        """stop following, stop the listener and reset the L1 backend.

        the registry owns the NATS client lifecycle separately; this
        method only releases the rbac stack's own resources.
        idempotent: a second call releases nothing.

        :return: nothing
        :rtype: None
        """
        if self._following is not None:
            await self._following.stop()
            self._following = None
        # paired with the start in :meth:`subscribe_invalidations`. released BEFORE the
        # L1 reset below, so no handler can be mid-evict against a backend being torn
        # out from under it.
        await self.registry.stop_invalidation_listener()
        # before the L1 reset for the same reason: a collection's own background work must be
        # stopped while the backend it writes to is still there.
        await self.registry.close_collections()
        self.l1_backend.reset()
        log.info("registry rbac stack closed")


def require_registry_identity(identity: RegistryIdentity | None) -> RegistryIdentity:
    """the identity the registry server handed a factory, or a refusal naming what is missing.

    Called at WIRING time, so a process that cannot prove who it is never reports itself ready. Both
    halves are read once here, only to establish that they are there now; whoever holds the identity
    keeps reading them per request, so a later re-mint is picked up without rewiring.

    :param identity: what the server handed the factory; ``None`` when no host identity is configured
    :ptype identity: RegistryIdentity | None
    :return: the identity, unchanged
    :rtype: RegistryIdentity
    :raises RegistryIdentityUnavailableError: when there is no identity, no token in it, or no key
    """
    if identity is None:
        raise RegistryIdentityUnavailableError(
            "the registry has no identity. The host's broker serves a request only from a caller that "
            "proves who it is, so every read this registry makes would be refused. Set "
            "THREETEARS_REGISTRY_IDENTITY_TOKEN_PROVIDER_FACTORY to the host's identity factory "
            "(module:callable)."
        )
    if not identity.token():
        raise RegistryIdentityUnavailableError(
            "the registry's identity holds no token. The identity handshake has not completed, so there "
            "is nothing to present on a request."
        )
    if identity.pop_key() is None:
        raise RegistryIdentityUnavailableError(
            "the registry's identity holds a token and not the key the token names, so no request can "
            "prove it and the host's broker would refuse every one. The host's identity factory "
            "(THREETEARS_REGISTRY_IDENTITY_TOKEN_PROVIDER_FACTORY) must answer pop_key() with the key it "
            "gave its handshake."
        )
    return identity


def registry_l3_backend(
    nats_client: NatsClient, *, subject_namespace: str, identity: RegistryIdentity | None
) -> NatsProxyL3Backend:
    """the L3 backend of a registry process: every read over the host's rbac read-only namespace, proven.

    The one place a registry builds one. The rbac stack, a host's tool-pod authenticator and its spend
    guard each read through a backend of their own, and a backend put together beside this one can leave
    out what the broker asks for and still look wired until its first read.

    :param nats_client: connected canonical NATS wrapper client
    :ptype nats_client: NatsClient
    :param subject_namespace: NATS subject namespace prefix
    :ptype subject_namespace: str
    :param identity: the identity the registry server built at start and hands every factory
    :ptype identity: RegistryIdentity | None
    :return: the backend, reading the identity's token and key per request
    :rtype: NatsProxyL3Backend
    :raises RegistryIdentityUnavailableError: when there is no identity, no token in it, or no key
    """
    held = require_registry_identity(identity)
    return NatsProxyL3Backend(
        # the WRAPPER, not `.raw`: the backend asks through `NatsClient.request_raw`
        nats_client=nats_client,
        namespace_prefix=subject_namespace,
        agent_id=str(REGISTRY_SERVICE_SENTINEL_AGENT_ID),
        default_namespace=PLATFORM_RBAC_READ_NAMESPACE,
        # the bound methods, never what they answer now: the host re-mints the token in place, and a
        # captured value is expired within the hour
        identity_token=held.token,
        pop_key=held.pop_key,
    )


def build_registry_rbac_stack(
    *,
    nats_client: NatsClient,
    subject_namespace: str,
    l1_backend: SQLiteBackend,
    identity: RegistryIdentity | None,
) -> RegistryRbacStack:
    """construct the registry-side rbac stack.

    builds a single :class:`NatsProxyL3Backend` pinned to
    :data:`PLATFORM_RBAC_READ_NAMESPACE` and binds it as the default
    L3 pool on a :class:`CollectionRegistry`. all five rbac
    Collections (namespace + four metadata) snap that pool at
    construction time. the rbac authorizer's hot path is one
    :meth:`NamespaceCollection.get_by_name` plus one
    :func:`evaluate_decision` against the cache, both served from
    the in-process L1 mirror after the first warm-up.

    :param nats_client: connected canonical NATS wrapper client; used
        for the proxy backend AND for the invalidation subscriptions
        (bound by :meth:`RegistryRbacStack.subscribe_invalidations`)
    :ptype nats_client: NatsClient
    :param subject_namespace: NATS subject namespace prefix; threaded
        into both the proxy backend and the invalidation subjects
    :ptype subject_namespace: str
    :param l1_backend: shared SQLite L1 backend; wired into the
        collection registry as the default L1 tier so all rbac
        Collections snap it at construction. caller is responsible
        for adding the rbac metadata tables to the backend's schema
        (see :data:`registry.l1_cache.REGISTRY_L1_METADATA`).
    :ptype l1_backend: SQLiteBackend
    :param identity: the identity the registry server built at start; every read the stack makes
        presents its current token and proves it with its key (:func:`registry_l3_backend`)
    :ptype identity: RegistryIdentity | None
    :return: populated rbac stack ready for downstream consumers
    :rtype: RegistryRbacStack
    :raises RegistryIdentityUnavailableError: when there is no identity, no token in it, or no key
    """
    core_config = DefaultCoreConfig()
    registry = CollectionRegistry()

    rbac_pool = registry_l3_backend(nats_client, subject_namespace=subject_namespace, identity=identity)

    # THE SECOND REGISTRY IN THE REGISTRY-SERVER PROCESS, and it is L2-live even though no
    # ``l2_client`` appears here: each of the five Collections below takes its own
    # ``nats_client=``, which WINS over the registry default. So ``configure()``'s
    # unscoped-L2-client refusal never fires for this registry and the failure would instead
    # surface as ``l2_key``'s backstop, on the first cache access under load.
    #
    # The scope is the registry principal's, identical to the heartbeat registry's in
    # ``registry/server.py``: one process, one NATS identity, one key scope. Replicas of the
    # registry share it deliberately -- the scope is the SHARING boundary, so a per-connection
    # value would orphan the cache on every reconnect.
    #
    # ``l2_create_if_missing=False`` because this process BINDS the shared collections bucket
    # and never declares it: the hub is the declaring identity, and the registry's own NATS
    # grant carries ``$JS.API.STREAM.INFO.KV_{ns}-collections`` and no ``CREATE``. Leaving the
    # default ``True`` would issue a ``STREAM.CREATE`` the broker never answers -- a refusal
    # arrives as a deadline, not an error -- and only then fall through to the bind that was
    # going to succeed anyway.
    rbac_key_scope = kv_key_scope_for(Principal.REGISTRY)
    registry.configure(
        l1_backend=l1_backend,
        l3_pool=rbac_pool,
        kv_key_scope=rbac_key_scope,
        l2_create_if_missing=False,
    )
    # epoch-task-06: this process reads the access tables through the broker and writes none, but
    # every registry over the broker takes the broker's source, so a switched-on table it ever
    # writes advances; the reader is the epoch bucket's read the registry is granted.
    registry.set_generation_source(BrokerGenerationSource(EpochGenerationReader(nats_client)))
    # a wrong scope does not fail here -- it reads a neighbour's keys, or its own grant
    # refuses it, both of which surface far from this line. log the resolved value at the
    # wiring point so the first question ("which scope did this process actually take?")
    # is answered by the boot log rather than by a bus capture.
    log.info(
        "registry rbac stack configured",
        extra={"extra_data": {"kv_key_scope": rbac_key_scope, "subject_namespace": subject_namespace}},
    )

    namespace_collection = NamespaceCollection(
        registry=registry,
        config=core_config,
        nats_client=nats_client,
    )
    group_collection = GroupCollection(
        registry=registry,
        config=core_config,
        nats_client=nats_client,
    )
    group_member_collection = GroupMemberCollection(
        registry=registry,
        config=core_config,
        nats_client=nats_client,
    )
    role_collection = RoleCollection(
        registry=registry,
        config=core_config,
        nats_client=nats_client,
    )
    role_assignment_collection = RoleAssignmentCollection(
        registry=registry,
        config=core_config,
        nats_client=nats_client,
    )

    membership_loader = CollectionMembershipLoader(
        collection=group_member_collection,
    )
    grant_loader = CollectionGrantLoader(
        assignment_collection=role_assignment_collection,
        role_collection=role_collection,
        group_collection=group_collection,
    )
    acl_cache = AclCache(
        membership_loader=membership_loader,
        grant_loader=grant_loader,
    )

    return RegistryRbacStack(
        l1_backend=l1_backend,
        registry=registry,
        namespace_collection=namespace_collection,
        group_collection=group_collection,
        group_member_collection=group_member_collection,
        role_collection=role_collection,
        role_assignment_collection=role_assignment_collection,
        membership_loader=membership_loader,
        grant_loader=grant_loader,
        acl_cache=acl_cache,
        nats_client=nats_client,
        subject_namespace=subject_namespace,
    )
