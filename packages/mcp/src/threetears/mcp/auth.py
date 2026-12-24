"""identity + authorization primitives for the MCP framework.

three concerns separated cleanly so v2 (HTTP transport + per-call
bearer-token identity) plugs in without disturbing v1 wiring:

- :class:`Identity` -- who is the caller? in v1 stdio this is fixed
  for the server's lifetime (env-var creds). in v2 HTTP it varies
  per request.
- :class:`IdentityProvider` Protocol -- where does the identity come
  from? :class:`EnvVarIdentityProvider` is the v1 impl; a future
  :class:`BearerTokenIdentityProvider` slots in for v2 with the same
  interface.
- :class:`Authorizer` Protocol -- given an identity and a permission
  string, allow or deny. :class:`LocalGrantAuthorizer` is the
  framework default backed by :class:`McpToolGrantCollection` (kept
  current by following the table's write generation). per-product impls can plug in a different
  evaluator (e.g. one backed by ``threetears.agent.acl.
  evaluate_decision``) without changing per-tool registrations.
  :class:`LocalGrantAuthorizer` needs the ``grants`` extra; everything
  else here imports without it.

default-deny: no admit-by-default codepath. the framework refuses to
dispatch a tool unless the configured :class:`Authorizer` returns
True for ``(identity, tool.required_permission)``.

admin auto-grant: the configured admin :class:`Identity` is granted
every tool **in memory only** at server startup. nothing writes to
``mcp_tool_grants`` for the admin grant -- the table stays truthful
to operator-added grants. the auto-grant is logged at INFO so it's
auditable.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from itertools import takewhile
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from threetears.observe import PeriodicTask, cancel_and_wait, contain, get_logger, spawn_background
from threetears.observe.metrics import gauge

from threetears.mcp.errors import ErrorCode

# LocalGrantAuthorizer's collaborators come from the ``grants`` extra. Nothing else in this module
# needs them, and a server with its own Authorizer must import this module without them, so their
# absence is recorded here and LocalGrantAuthorizer refuses to build, naming the extra.
_GRANTS_IMPORT_ERROR: ImportError | None = None
try:
    from threetears.core.collections.registry import CacheInvalidationMessage, CollectionRegistry
    from threetears.core.frozen_state import HashedMap, SortedMap, hashed_map, sorted_map
    from threetears.epoch import GenerationReader, TableFollower, follow_tables
except ImportError as _exc:  # NOSILENT: the grants extra is optional; LocalGrantAuthorizer names it
    _GRANTS_IMPORT_ERROR = _exc


__all__ = [
    "Authorizer",
    "BearerTokenIdentityProvider",
    "BearerTokenResolver",
    "CallAuthorizer",
    "EnvVarIdentityProvider",
    "GrantCacheUnavailableError",
    "Identity",
    "IdentityProvider",
    "LocalGrantAuthorizer",
    "PrincipalType",
    "Refusal",
    "ResourceAuthorizer",
    "ResourceRequest",
    "TokenSource",
    "ToolCall",
]

log = get_logger(__name__)


PrincipalType = Literal["user", "group", "role"]
"""shape of a principal in :class:`McpToolGrantCollection`.

users are the dominant case in v1; groups + roles unlock the
"grant the role X this permission" pattern that the hub's RBAC
already uses for HTTP endpoints.
"""


@dataclass(frozen=True, slots=True)
class Identity:
    """the resolved caller identity for one MCP server (v1) or one
    MCP request (v2).

    :ivar principal_type: which principal table the identity belongs
        to -- v1 always uses ``"user"`` since stdio servers run as
        a single env-var-derived user
    :ivar principal_id: UUID of the user/group/role
    :ivar groups: pre-resolved group memberships of this principal;
        used by :class:`LocalGrantAuthorizer` when checking
        group-scoped grants. empty for v1's env-var identity unless
        the provider does the resolve at startup
    :ivar roles: pre-resolved role assignments of this principal;
        used by :class:`LocalGrantAuthorizer` when checking
        role-scoped grants
    :ivar is_admin: convenience flag set by the
        :class:`IdentityProvider` when the identity has admin role.
        used by the auto-grant short-circuit; never persisted
    :ivar host: the host's own object for this caller (its user record, its session, its grants), set by the
        host's identity provider or resolver and read by its authorizer, its ``tools_for`` and its handlers (through
        :attr:`~threetears.mcp.context.CallContext.identity`). The package never reads it, and it takes no part in
        equality, hashing or ``repr``: two identities for one principal compare equal whatever each carries.
        None when the host sets none
    """

    principal_type: PrincipalType
    principal_id: UUID
    groups: frozenset[UUID] = frozenset()
    roles: frozenset[UUID] = frozenset()
    is_admin: bool = False
    host: Any = field(default=None, compare=False, repr=False)


@runtime_checkable
class IdentityProvider(Protocol):
    """resolve the calling identity for a tool dispatch.

    v1 stdio: returns one fixed identity per server (env-var creds).
    v2 HTTP: returns the bearer-token-resolved identity per request.

    :class:`McpServer` calls :meth:`identify` once per dispatch; v1
    impls cache; v2 impls re-resolve.
    """

    async def identify(self) -> Identity:
        """resolve the calling identity.

        :return: caller identity
        :rtype: Identity
        :raises RuntimeError: when no identity can be resolved
            (e.g. env var missing in v1, bearer token absent in v2)
        """
        ...


class EnvVarIdentityProvider:
    """v1 stdio :class:`IdentityProvider` -- one identity per server lifetime.

    reads the admin user UUID from env vars (``THREETEARS_MCP_ADMIN_USER_ID``
    by default; configurable). future v2 :class:`BearerTokenIdentityProvider`
    will resolve per request from the MCP-client-supplied bearer
    token using the same :class:`Identity` shape.

    the admin flag is default-deny: ``is_admin`` defaults to False so a
    wiring that forgets the flag yields an ordinary (non-admin) identity
    subject to the same grant checks as any other principal. admin
    authority is a privilege that must be granted explicitly -- a
    consumer wiring the admin-equivalent env-var creds passes
    ``is_admin=True`` at construction (the two stdio launchers do). the
    previous True-by-default admitted every tool for any caller whose
    wirer omitted the flag, a total RBAC bypass.

    :param principal_id: user UUID; if ``None`` reads from
        ``user_id_env_var``
    :ptype principal_id: UUID | None
    :param user_id_env_var: env var name that holds the admin user
        UUID when ``principal_id`` is unset
    :ptype user_id_env_var: str
    :param is_admin: whether this identity has admin role; default-deny
        False, admin granted only when passed explicitly
    :ptype is_admin: bool
    """

    def __init__(
        self,
        *,
        principal_id: UUID | None = None,
        user_id_env_var: str = "THREETEARS_MCP_ADMIN_USER_ID",
        is_admin: bool = False,
    ) -> None:
        """capture identity source; resolve at :meth:`identify` call.

        :param principal_id: explicit UUID; bypasses env var when set
        :ptype principal_id: UUID | None
        :param user_id_env_var: env var consulted when ``principal_id``
            is ``None``
        :ptype user_id_env_var: str
        :param is_admin: admin flag; default-deny False, granted only
            when the wirer passes True explicitly
        :ptype is_admin: bool
        :return: nothing
        :rtype: None
        """
        self._principal_id = principal_id
        self._env_var = user_id_env_var
        self._is_admin = is_admin

    async def identify(self) -> Identity:
        """resolve the configured identity.

        :return: caller identity
        :rtype: Identity
        :raises RuntimeError: when neither ``principal_id`` was set
            at construction nor the configured env var is populated
            with a valid UUID
        """
        if self._principal_id is not None:
            principal_id = self._principal_id
        else:
            raw = os.environ.get(self._env_var)
            if not raw:
                raise RuntimeError(
                    f"identity provider requires {self._env_var} or an explicit principal_id at construction",
                )
            try:
                principal_id = UUID(raw)
            except ValueError as exc:
                raise RuntimeError(
                    f"{self._env_var} must be a valid UUID; got {raw!r}",
                ) from exc
        return Identity(
            principal_type="user",
            principal_id=principal_id,
            is_admin=self._is_admin,
        )


BearerTokenResolver = Callable[[str], Awaitable["Identity"]]
"""signature for the bearer-token -> :class:`Identity` resolver.

injected into :class:`BearerTokenIdentityProvider` so the 3tears mcp
package never imports hub auth code: the hub wires its own
``APIKeyAuthStrategy`` / ``JWTAuthStrategy``-backed resolver. the
resolver validates the token and returns the resolved caller
:class:`Identity`; it raises when the token cannot be resolved.
"""


TokenSource = Callable[[], "str | None"]
"""signature for the per-request bearer-token source.

returns the current request's bearer token (or ``None`` when absent).
in production the transport layer populates a request-scoped
contextvar and passes its reader here (see
:func:`threetears.mcp.http_server.current_bearer_token`); tests pass a
simple mutable holder. keeping this injectable is what lets
:meth:`BearerTokenIdentityProvider.identify` honour the fixed
zero-argument Protocol signature while still re-resolving per request.
"""


class BearerTokenIdentityProvider:
    """v2 HTTP :class:`IdentityProvider` -- one identity per request.

    unlike :class:`EnvVarIdentityProvider` (one fixed identity per
    server lifetime), this provider re-resolves the caller on every
    :meth:`identify` call from the request-scoped bearer token. the
    token is obtained from the injected ``token_source`` (a
    request-scoped contextvar reader in production) and mapped to an
    :class:`Identity` by the injected ``resolver``. neither the token
    nor the resolved identity is cached across requests.

    the 3tears mcp package deliberately does not decode JWTs or read a
    user table itself: both the token source and the resolver are
    injected so the hub can supply its own credential-validation
    backend without this package importing hub code.

    :param resolver: async token -> :class:`Identity` resolver
    :ptype resolver: BearerTokenResolver
    :param token_source: callable returning the current request's
        bearer token (or ``None`` when absent)
    :ptype token_source: TokenSource
    """

    def __init__(
        self,
        *,
        resolver: BearerTokenResolver,
        token_source: TokenSource,
    ) -> None:
        """capture the resolver + token source; resolve at :meth:`identify`.

        :param resolver: async token -> :class:`Identity` resolver
        :ptype resolver: BearerTokenResolver
        :param token_source: current-request bearer-token reader
        :ptype token_source: TokenSource
        :return: nothing
        :rtype: None
        """
        self._resolver = resolver
        self._token_source = token_source

    async def identify(self) -> Identity:
        """resolve the calling identity from the current request's bearer token.

        re-resolves per call (v2 semantics): reads the token from the
        injected source, then maps it via the injected resolver. both
        are injected, so neither has an error contract of its own: an
        exception of any type from either is surfaced as
        ``RuntimeError`` to honour the :class:`IdentityProvider`
        Protocol contract, which is the one type
        :meth:`McpServer._dispatch` maps to the ``IDENTITY_UNAVAILABLE``
        error result.

        :return: resolved caller identity
        :rtype: Identity
        :raises RuntimeError: when the token source fails, the bearer
            token is absent, or the resolver cannot resolve it to an
            identity
        """
        try:
            token = self._token_source()
            if not token:
                raise RuntimeError(
                    "bearer token absent from request context; caller identity cannot be resolved",
                )
            identity = await self._resolver(token)
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(
                f"bearer token could not be read or resolved to an identity: {type(exc).__name__}: {exc}",
            ) from exc
        return identity


@runtime_checkable
class Authorizer(Protocol):
    """permission evaluator -- given identity and permission, allow or deny.

    :class:`LocalGrantAuthorizer` is the framework default backed by
    :class:`~threetears.mcp.rbac.McpToolGrantCollection`. per-product
    impls plug in for different evaluators (e.g. backed by the
    existing ``threetears.agent.acl.evaluate_decision``); the
    interface is unchanged.
    """

    async def allows(self, identity: Identity, permission: str) -> bool:
        """return True iff ``identity`` is granted ``permission``.

        :param identity: caller identity
        :ptype identity: Identity
        :param permission: permission string the tool requires
        :ptype permission: str
        :return: True when allowed; False when denied
        :rtype: bool
        """
        ...

    async def start(self) -> None:
        """initialize background state (cache prime, listener subscribe).

        called once by :meth:`McpServer.serve` before accepting any
        dispatch. authorizers without background state implement as
        a no-op.

        :return: nothing
        :rtype: None
        """
        ...

    async def stop(self) -> None:
        """tear down background state (cancel periodic tasks, etc.).

        called by :meth:`McpServer.stop` (or the server's lifespan
        teardown). authorizers without background state implement
        as a no-op.

        :return: nothing
        :rtype: None
        """
        ...


@dataclass(frozen=True, slots=True)
class ToolCall:
    """one tool call as an authorizer that asks for it sees it, before the handler runs.

    :ivar tool_name: the tool the call names
    :ivar arguments: the call's arguments, already checked against the tool's input schema (unless the tool opts out with
        ``enforce_input_schema=False``); read-only
    :ivar required_permission: the permission the tool requires
    """

    tool_name: str
    arguments: Mapping[str, Any]
    required_permission: str


@dataclass(frozen=True, slots=True)
class Refusal:
    """an authorizer's refusal of a call with a code of its own, in place of ``PERMISSION_DENIED``.

    :ivar code: a code of the server's :class:`~threetears.mcp.errors.ErrorCodes`, or its name; a name the server
        never registered answers ``PERMISSION_DENIED`` and is logged
    :ivar message: why the call is refused, for the caller
    :ivar argument: the argument the refusal is about, when one is
    :ivar content: the refused call's result content, when the server's own failures have a shape of their own (an
        envelope its clients read): answered as :func:`~threetears.mcp.server.tool_error` answers it, a mapping as
        the text block's JSON and the ``structuredContent``, a string as the text block, the code under ``_meta``.
        None answers the framework's refusal text, as before. A resource refusal is a JSON-RPC error, whose ``data``
        is the error model's detail: there ``content`` is not used
    """

    code: ErrorCode | str
    message: str
    argument: str | None = None
    content: Mapping[str, Any] | str | None = None


@runtime_checkable
class CallAuthorizer(Authorizer, Protocol):
    """an :class:`Authorizer` that decides on the whole call: the tool, its arguments and its permission.

    :class:`~threetears.mcp.server.McpServer` calls :meth:`authorize_call` in place of
    :meth:`Authorizer.allows` for every ``tools/call`` when its authorizer's class defines it, after the arguments
    are checked against the input schema and before the handler runs. a gate that depends on an argument (a
    session the caller may not reach, a target in a state that refuses the call) is an authorizer, then, rather
    than a check inside each tool. an authorizer without it is called as before.
    """

    async def authorize_call(self, identity: Identity, call: ToolCall) -> bool | Refusal:
        """decide whether ``identity`` may make ``call``.

        :param identity: the caller
        :ptype identity: Identity
        :param call: the call
        :ptype call: ToolCall
        :return: ``True`` to run it, ``False`` to refuse it with ``PERMISSION_DENIED``, or a :class:`Refusal` to
            refuse it with a code of its own
        :rtype: bool | Refusal
        """
        ...


@dataclass(frozen=True, slots=True)
class ResourceRequest:
    """one request for a resource as an authorizer that asks for it sees it, before the resource is read or listed.

    :ivar uri: the URI asked for; a listing asks once for each fixed resource it would list
    :ivar variables: what the URI binds in its template (``{"name": "s1"}`` for ``app://sessions/{name}/status``),
        read-only; empty for a fixed resource
    :ivar required_permission: the permission the resource or template requires
    :ivar action: ``"list"``, ``"read"``, ``"subscribe"`` (``resources/subscribe``) or ``"listen"`` (a 2026-07-28
        ``subscriptions/listen`` stream naming it)
    """

    uri: str
    variables: Mapping[str, Any]
    required_permission: str
    action: Literal["list", "read", "subscribe", "listen"]


@runtime_checkable
class ResourceAuthorizer(Authorizer, Protocol):
    """an :class:`Authorizer` that decides on a resource request: its URI, the template's variables, its permission.

    :class:`~threetears.mcp.server.McpServer` calls :meth:`authorize_resource` in place of :meth:`Authorizer.allows`
    for a fixed resource it would list and for every read, subscription and listen stream naming a resource, when its
    authorizer's class defines it; a gate on a session or a tenant a URI names belongs here as a tool call's belongs
    in :meth:`CallAuthorizer.authorize_call`. A template's listing (it names no URI) asks ``allows``.
    """

    async def authorize_resource(self, identity: Identity, request: ResourceRequest) -> bool | Refusal:
        """decide whether ``identity`` may make ``request``.

        :param identity: the caller
        :ptype identity: Identity
        :param request: the request
        :ptype request: ResourceRequest
        :return: ``True`` to serve it, ``False`` to refuse it with ``PERMISSION_DENIED`` (a listing leaves it out), or
            a :class:`Refusal` to refuse it with a code of its own
        :rtype: bool | Refusal
        """
        ...


# ---------------------------------------------------------------------
# LocalGrantAuthorizer -- framework default impl
# ---------------------------------------------------------------------


GrantLoader = Callable[[], Awaitable[list[dict[str, Any]]]]
"""signature for the function that reads every grant from L3: the cold-start fill.

returns a list of dict rows shaped like ``mcp_tool_grants`` table columns (``grant_id``,
``principal_id``, ``permission``; others are ignored). :class:`LocalGrantAuthorizer` calls it only
to fill its empty cache at :meth:`~LocalGrantAuthorizer.start`, and when the table is dropped here
because a write changed the whole of it (a truncate, a load, an announced migration: the operator's
reset). a changed grant never reaches it.

abstracted as a function (not a direct collection reference) so tests can substitute a fake
without spinning up Postgres + the full :class:`McpToolGrantCollection` plumbing.
"""


GrantReader = Callable[[UUID], Awaitable[dict[str, Any] | None]]
"""signature for the function that reads ONE grant from L3 by its key.

returns the grant's row (shaped as a :data:`GrantLoader` row), or ``None`` when no grant has that
key -- it was revoked. :class:`LocalGrantAuthorizer` calls it for each grant the table's row
messages and generation walk name (:meth:`McpToolGrantCollection.read_grant`).
"""


#: the table the grant cache is derived from
_GRANTS_TABLE = "mcp_tool_grants"

#: how long one read the grant cache makes (a grant's keyed read, a fill) may run before it fails and is owed, retried by
#: the retry pass as any failed read is. WHY (2026-12-03): a read holds its number in flight until it ends, and every
#: read mark landed after it is kept while it does, so a read that never ended would grow the marks for as long as the
#: process ran. The loaders bound only part of a read: the hub's grant reads go through its L3 pool, whose
#: ``command_timeout`` (30 s) bounds each statement once a connection is held, but asyncpg's ``Pool.fetch`` waits for
#: that connection with no bound; the L3 broker proxy's default is 5 s (``THREETEARS_NATS_PROXY_TIMEOUT_MS``); a loader
#: of the caller's own may have none. Twice the hub pool's statement bound, so a read its pool would still finish is
#: never cut; a whole fill of 20,000 grants took 38 ms (the why-comment at the authorizer's maps)
_READ_TIMEOUT_SECONDS = 60.0

#: the reads the grant cache has in flight, and the read marks it holds to order them (each a keyed read landed since
#: the oldest read in flight started; none once nothing is in flight). Changed where the authorizer's maps change, by
#: the difference, so each authorizer in a process adds its own. WHY (2026-12-03): the marks were once kept until the
#: next fill, one a grant ever changed; a read that never ended would hold them again -- marks rising while reads in
#: flight stay put is that, seen
_READS_IN_FLIGHT = gauge(
    "threetears_mcp_grant_reads_in_flight",
    description="the MCP grant cache's reads in flight: keyed reads of changed grants and fills",
)
_READ_MARKS_HELD = gauge(
    "threetears_mcp_grant_read_marks_held",
    description=(
        "the read marks the MCP grant cache holds to order its reads in flight: one a keyed read landed since the "
        "oldest read in flight started, none once nothing is in flight"
    ),
)


def _require_grants_extra() -> None:
    """refuse to build the grant store's authorizer where its extra is not installed.

    :return: nothing
    :rtype: None
    :raises ImportError: when ``threetears.core`` or ``threetears.epoch`` could not be imported
    """
    if _GRANTS_IMPORT_ERROR is not None:
        raise ImportError(
            "LocalGrantAuthorizer is the MCP grant store, which needs the grants extra: install 3tears-mcp[grants]",
        ) from _GRANTS_IMPORT_ERROR


def _held_by(row: dict[str, Any]) -> tuple[UUID, tuple[UUID, str]]:
    """one grant row as the cache holds it: its key, and the ``(principal_id, permission)`` it gives.

    :param row: a ``mcp_tool_grants`` row
    :ptype row: dict[str, Any]
    :return: ``(grant_id, (principal_id, permission))``
    :rtype: tuple[UUID, tuple[UUID, str]]
    :raises KeyError: when the row lacks one of the three columns
    :raises ValueError: when a key is not a uuid
    """
    grant_id = row["grant_id"]
    principal_id = row["principal_id"]
    if not isinstance(grant_id, UUID):
        grant_id = UUID(str(grant_id))
    if not isinstance(principal_id, UUID):
        principal_id = UUID(str(principal_id))
    return grant_id, (principal_id, str(row["permission"]))


class GrantCacheUnavailableError(RuntimeError):
    """the grant cache is not known to match ``mcp_tool_grants``, so no grant in it is trusted.

    raised by :meth:`LocalGrantAuthorizer.allows` for a non-admin identity while a read the cache
    needs failed and is owed -- the fill, or a changed grant's keyed read -- so the cache may hold a
    grant revoked since. answering ``False`` instead would read as "you lack this permission", which
    is not what happened; answering from the cache would keep a revoked grant allowed. the owed read
    is retried every ``retry_interval_seconds``; the MCP server turns this into an ``AUTHZ_ERROR``
    result and logs it.
    """


class LocalGrantAuthorizer:
    """framework default :class:`Authorizer` backed by ``mcp_tool_grants``.

    holds an in-memory grant cache: each grant by its key, and how many grants give each
    ``(principal_id, permission)``. :meth:`start` fills it once from the supplied
    :class:`GrantLoader` -- the cold start.

    **cross-pod coherence is the table's write generation.** ``mcp_tool_grants`` is a switched-on
    table (:class:`McpToolGrantCollection`), so every committed grant write advances its generation and
    records the keys it changed. the authorizer is a cache derived from the table
    (``CollectionRegistry.register_derived_cache``) and follows it (``threetears.epoch.follow_tables``):
    each row message -- a peer's broadcast, this process's own write, or an epoch the generation walk
    finds this process missed (a lost broadcast, one out of order, a write that bumped nothing) --
    names a grant, and the authorizer reads that one grant by key (:class:`GrantReader`) and inserts,
    updates or removes it. nothing but the cold start, and a write that changed the whole table
    (the operator's reset: a truncate, a load), reads every grant.

    a process the follow has fallen behind on (its change record lost with the broker) keeps serving
    what it holds, as every follower does, said by the registry at ERROR; a restart fills it again.

    admin auto-grant: when an :class:`Identity` arrives with ``is_admin=True``, every permission
    check returns True without consulting the cache. the auto-grant is logged at INFO at
    :meth:`start`-time so it's auditable; nothing is written to ``mcp_tool_grants``.

    :param grant_loader: reads every grant row from L3; called only for the cold start and a write
        that changed the whole table
    :ptype grant_loader: GrantLoader
    :param grant_reader: reads one grant row from L3 by key; required with a registry
    :ptype grant_reader: GrantReader | None
    :param registry: the registry whose invalidation listener hears the table's rows and which
        follows its generation. Optional: when ``None``, the cache is filled once at :meth:`start` and
        never changed -- correct for single-process modes (stdio MCP servers, tests) where there is no
        other writer.
    :ptype registry: CollectionRegistry | None
    :param generation_reader: reads the table's generation for the mark start() takes, and watches it
        for the follow; given with ``registry``
    :ptype generation_reader: GenerationReader | None
    :param admin_principal_ids: optional set of principal UUIDs to log explicitly at start-time as
        auto-granted. logging the specific principal_id (not just "admins get everything") keeps the
        audit trail concrete for the v1 single-identity stdio mode
    :ptype admin_principal_ids: set[UUID] | None
    :param retry_interval_seconds: how often an owed read (a failed fill or keyed read) is retried
    :ptype retry_interval_seconds: float
    :param read_timeout_seconds: how long one read (a keyed read, a fill) may run before it fails and is owed
    :ptype read_timeout_seconds: float
    """

    def __init__(
        self,
        *,
        grant_loader: GrantLoader,
        grant_reader: GrantReader | None = None,
        registry: CollectionRegistry | None = None,
        generation_reader: GenerationReader | None = None,
        admin_principal_ids: set[UUID] | None = None,
        retry_interval_seconds: float = 5.0,
        read_timeout_seconds: float = _READ_TIMEOUT_SECONDS,
    ) -> None:
        """capture deps; no I/O until :meth:`start`.

        ``registry`` and ``generation_reader`` are jointly optional -- single-process modes (stdio
        MCP servers, tests) pass neither; multi-pod modes pass both, and a ``grant_reader`` to apply
        each changed grant with.

        :param grant_loader: L3 read of every grant, for the cold start and a whole-table change
        :ptype grant_loader: GrantLoader
        :param grant_reader: L3 read of one grant by key; required with a registry
        :ptype grant_reader: GrantReader | None
        :param registry: the registry that follows the table; optional
        :ptype registry: CollectionRegistry | None
        :param generation_reader: the follow's epoch-bucket reader; optional, with ``registry``
        :ptype generation_reader: GenerationReader | None
        :param admin_principal_ids: principals to log as auto-granted
        :ptype admin_principal_ids: set[UUID] | None
        :param retry_interval_seconds: how often an owed read is retried (only with a registry)
        :ptype retry_interval_seconds: float
        :param read_timeout_seconds: how long one read may run before it fails and is owed
        :ptype read_timeout_seconds: float
        :return: nothing
        :rtype: None
        :raises ValueError: when exactly one of registry / generation_reader is provided (must be both
            or neither), when a registry comes without a grant reader, or when an interval or the read
            timeout is not positive and finite
        :raises ImportError: when the ``grants`` extra is not installed
        """
        _require_grants_extra()
        if (registry is None) != (generation_reader is None):
            raise ValueError(
                "registry and generation_reader must be provided together; passing exactly one is a usage error",
            )
        if registry is not None and grant_reader is None:
            raise ValueError(
                "a changed grant is applied by reading it by key: pass grant_reader "
                "(McpToolGrantCollection.read_grant) with the registry",
            )
        if registry is not None and not (0 < retry_interval_seconds < float("inf")):
            # refused HERE, not when the loop is built: by then start() has already registered and
            # filled, and a failure there would leave a registration behind with no loop.
            raise ValueError(f"retry_interval_seconds must be positive, got {retry_interval_seconds}")
        if not (0 < read_timeout_seconds < float("inf")):
            # a read with no bound would hold every read mark landed after it for as long as it hung
            raise ValueError(f"read_timeout_seconds must be positive and finite, got {read_timeout_seconds}")
        self._grant_loader = grant_loader
        self._grant_reader = grant_reader
        self._registry = registry
        self._generation_reader = generation_reader
        self._admin_principal_ids = admin_principal_ids or set()
        self._retry_interval_seconds = retry_interval_seconds
        self._read_timeout_seconds = read_timeout_seconds
        # each grant by its key -> the (principal_id, permission) it gives, and how many grants
        # give each pair: two grants for two tools can give one permission, and revoking one of
        # them must not take the permission away. presence is the grant; absence is default-deny.
        # each a read-only snapshot (decision 41), set a key at a time as a hashed map (frozen_state.hashed_map, a
        # persistent hash trie): a change makes anew its key's leaf and path and shares the rest. WHY (2026-11-26):
        # replaced whole (a dict copy a change), one walked change copied both maps -- 20,000 grants in the speed
        # test: 1.9 ms against a bare keyed read's 0.2 ms, 12.7x
        # (test_a_walked_change_applies_as_fast_as_a_bare_keyed_read).
        # WHY a hashed map (2026-12-03): the logged map before it kept every 4,096 changes as a chunk for ever, a leak
        # for as long as grants changed; a sorted map (B-tree) bounds memory but compares the key at every level, and
        # allows() runs up to one lookup a group and role on EVERY request. At 20,000 grants (CPU, median of 7 rounds
        # run in turn in one process, host shared, load ~8 on 10 cores), logged -> hashed (sorted): allows() granted
        # 0.49 -> 0.61 us (2.36), denied after 5 lookups 1.74 -> 2.28 us (12.69); a changed grant across both maps
        # 24.9 -> 16.3 us (50.7); the whole fill, rows decoded and both maps built, 85.3 -> 38.3 ms (84.7), one turn of
        # the serving loop (start(), and a whole-table change's task), far under the loop-stall guard's 250 ms.
        # Guarded by test_auth's test_a_grant_check_at_20000_grants_reads_a_bounded_path (counted)
        self._grants: HashedMap[UUID, tuple[UUID, str]] = hashed_map()
        self._held: HashedMap[tuple[UUID, str], int] = hashed_map()
        # reads (a fill's, a key's) overlap, so each is numbered when it STARTS. a read lands only
        # when nothing that started later has already landed for what it read, and clears what is
        # owed only when it started after the failure that owed it: otherwise a slow read that
        # began before a revocation could finish last and put the revoked grant back.
        self._reads_started = 0
        # the newest fill landed, and the newest whose failure is still owed; while a fill is
        # owed every non-admin check is refused.
        self._filled_generation = 0
        self._fill_failed_generation = 0
        self._fill_owed = False
        # per grant: the newest keyed read landed, and a failed one still owed
        self._key_landed: HashedMap[UUID, int] = hashed_map()
        self._keys_owed: HashedMap[UUID, int] = hashed_map()
        # what bounds _key_landed. A grant's entry orders only a read that started BEFORE it landed (a slower keyed
        # read of that grant, or a fill): every read started later has a larger number and decides the same with the
        # entry or without it. So an entry is dropped once no read in flight started before it -- the numbers of the
        # reads in flight, and each landed entry by the number it landed at, in key order, so the oldest is a walk to
        # the first key and the entries under it are taken a key at a time. WHY (2026-12-03): kept until the next fill,
        # one entry per grant ever changed, revoked ones included, grew for as long as grants changed, and a fill comes
        # only at the cold start and a whole-table change (test_auth_read_marks's
        # test_a_sustained_run_of_changes_holds_marks_only_for_reads_in_flight)
        self._in_flight: SortedMap[int, bool] = sorted_map()
        self._landed_at: SortedMap[int, UUID] = sorted_map()
        # the keyed reads (and a whole-table change's fill) the registry's synchronous callbacks
        # started, held so stop() can end them: a hashed map (frozen_state), so one held or let go makes anew its leaf
        # and the path to it. WHY (2026-12-03): a frozenset copied whole on every read started and ended, O(n) each and
        # O(n^2) over a burst of n changes (test_auth_read_marks's
        # test_a_burst_of_reads_started_makes_a_bounded_share_of_their_set_anew_each)
        self._reads: HashedMap[asyncio.Task[None], bool] = hashed_map()
        self._unregister: Callable[[], None] | None = None
        self._follower: TableFollower | None = None
        self._started = False
        self._retry_task: PeriodicTask | None = None

    async def start(self) -> None:
        """register as a cache derived from the table, take its mark, fill the cache once, spawn the retry.

        idempotent: subsequent calls log a warning and short-circuit. the table's generation is read
        and taken as this registry's mark BEFORE the fill reads its rows, so every write the fill may
        not hold is an epoch after the mark: the follow walks those and reads each grant by key. the
        follow itself needs the registry's invalidation listener running; when it already runs it
        starts here, otherwise the host calls :meth:`follow` once it does.

        :return: nothing
        :rtype: None
        :raises RuntimeError: in single-process mode, when the fill fails: nothing would retry it
        """
        if self._started:
            log.warning("LocalGrantAuthorizer.start called twice; ignoring")
            return
        following = self._registry is not None
        if self._registry is not None:
            assert self._generation_reader is not None  # constructed together
            self._unregister = self._registry.register_derived_cache(
                _GRANTS_TABLE,
                on_row=self._on_grant_row,
                on_table_dropped=self._on_table_dropped,
                on_partition=self._on_grant_slice,
            )
            # the generation as it stands, read before the fill: everything at or below it is in the
            # rows the fill reads, and the follow walks every epoch after it. ``None`` (no change log
            # yet) is a mark too: every epoch of the first incarnation minted after it is walked
            marked = await self._generation_reader.read(_GRANTS_TABLE)
            self._registry.follow_generation(_GRANTS_TABLE)
            self._registry.generation_marks.adopt_generation(_GRANTS_TABLE, marked)
        try:
            await self._fill()
        except Exception as exc:
            # the grant loader is the caller's and has no error contract of its own; whatever it
            # raised, the fill is already marked owed (in _fill) and every non-admin check refused.
            # single-process mode has no retry to land it, so this authorizer must not start.
            if not following:
                raise RuntimeError("MCP grant cache could not be loaded at start, and nothing would retry it") from exc
            contain(
                exc,
                log=log,
                what="MCP grant cache could not be filled at start; refusing non-admin checks until the retry lands",
                level="error",
            )
        log_extras: dict[str, Any] = {
            "grant_count": len(self._grants),
            "mode": "follows mcp_tool_grants" if following else "single-process",
        }
        if self._admin_principal_ids:
            log_extras["admin_principal_ids"] = sorted(str(pid) for pid in self._admin_principal_ids)
            log.info(
                "MCP authorizer started; admin principals auto-granted in memory (not persisted to mcp_tool_grants)",
                extra={"extra_data": log_extras},
            )
        else:
            log.info(
                "MCP authorizer started; no explicit admin principals registered "
                "(any Identity arriving with is_admin=True still short-circuits)",
                extra={"extra_data": log_extras},
            )
        if following:
            # sleeps first; a pass that errors is logged and retried on the next interval.
            self._retry_task = PeriodicTask(
                self._retry_owed,
                interval=self._retry_interval_seconds,
                name="mcp-grant-retry-loop",
                logger=log,
                failure_message="MCP grant read retry failed; will retry on next interval",
            )
            self._retry_task.start()
            if self._registry is not None and self._registry.invalidation_listener_running:
                self.follow()
        self._started = True

    def follow(self) -> None:
        """start following ``mcp_tool_grants``: each epoch after the mark start() took is walked and read by key.

        call once the registry's invalidation listener runs (:meth:`start` calls it itself when it already
        does). idempotent. until it runs, a grant written by another process is not seen here.

        :return: nothing
        :rtype: None
        :raises RuntimeError: without a registry, or when its invalidation listener is not running
        """
        if self._registry is None or self._generation_reader is None:
            raise RuntimeError("a single-process LocalGrantAuthorizer has no table to follow")
        if self._follower is not None:
            return
        self._follower = follow_tables(self._registry, self._generation_reader, (_GRANTS_TABLE,))
        log.info("MCP grant cache follows mcp_tool_grants")

    async def stop(self) -> None:
        """stop following, unregister, cancel the retry and every read in flight.

        idempotent: subsequent calls are no-ops. ``_started`` is cleared FIRST, on every path, so a
        stopped authorizer can be started again.

        :return: nothing
        :rtype: None
        """
        self._started = False
        unregister, self._unregister = self._unregister, None
        if unregister is not None:
            # first, so nothing the registry hears from here starts another read
            unregister()
        follower, self._follower = self._follower, None
        if follower is not None:
            await follower.stop()
        task, self._retry_task = self._retry_task, None
        if task is not None:
            await task.stop()
        reads, self._reads = self._reads, hashed_map()
        for read in reads:
            await cancel_and_wait(read)

    def _on_grant_row(self, message: CacheInvalidationMessage) -> None:
        """registry callback: one grant changed -- a broadcast, this process's write, or a walked epoch.

        synchronous, as the registry calls it, so the keyed read runs as its own task. until it lands
        the cache answers from what it held, as every follower serves what it holds while it catches up.

        :param message: the row message; ``ids[0]`` is the grant's key
        :ptype message: CacheInvalidationMessage
        :return: nothing
        :rtype: None
        :raises ValueError: when the message's key is not a uuid
        """
        grant_id = UUID(message.ids[0])
        self._spawn(self._apply_grant(grant_id), f"mcp-grant-read-{grant_id}")

    def _on_grant_slice(self, prefix: Mapping[str, str]) -> None:
        """registry callback: a load or a clear reached a slice of the table (a key prefix). The table's key is the
        grant's id alone, and a prefix leads the key, so a slice is one grant: read by its key, as a changed row is,
        and nothing else is touched (decision 33: never the whole cache for a slice).

        :param prefix: the key prefix, column onto its value as text
        :ptype prefix: Mapping[str, str]
        :return: nothing
        :rtype: None
        :raises ValueError: when the prefix names other than one column (a one-column key's prefix is the key)
        """
        if len(prefix) != 1:
            raise ValueError(f"{_GRANTS_TABLE} is keyed by its grant id alone; a slice of it names one, got {prefix}")
        (value,) = prefix.values()
        grant_id = UUID(value)
        self._spawn(self._apply_grant(grant_id), f"mcp-grant-read-{grant_id}")

    def _on_table_dropped(self) -> None:
        """registry callback: a write changed the whole table (a truncate, a load) -- fill again.

        the operator's reset, and with the cold start the only time every grant is read.

        :return: nothing
        :rtype: None
        """
        log.warning(
            "mcp_tool_grants changed as a whole table; filling the grant cache again",
            extra={"extra_data": {"grant_count": len(self._grants)}},
        )
        self._spawn(self._fill(), "mcp-grant-fill")

    def _spawn(self, read: Coroutine[Any, Any, None], name: str) -> None:
        """run one read as a task this authorizer holds until it ends; its failure is logged.

        :param read: the read
        :ptype read: Coroutine[Any, Any, None]
        :param name: the task's name
        :ptype name: str
        :return: nothing
        :rtype: None
        """
        task = spawn_background(read, name=name, logger=log)
        self._reads = self._reads.set(task, True)
        task.add_done_callback(self._forget_read)

    def _forget_read(self, task: asyncio.Task[None]) -> None:
        """drop a finished read from those :meth:`stop` ends.

        :param task: the finished read
        :ptype task: asyncio.Task[None]
        :return: nothing
        :rtype: None
        """
        self._reads = self._reads.unset(task)

    async def _retry_owed(self) -> None:
        """one retry pass: the fill when it is owed, then every grant whose keyed read is owed, by key.

        a retry that fails again raises out of the pass, so ``PeriodicTask`` logs each one.

        :return: nothing
        :rtype: None
        """
        if self._fill_owed:
            await self._fill()
        for grant_id in tuple(self._keys_owed):
            await self._apply_grant(grant_id)

    async def allows(self, identity: Identity, permission: str) -> bool:
        """return True iff ``identity`` holds ``permission``.

        admin short-circuit fires before the cache lookup. otherwise consults the in-memory cache
        of ``mcp_tool_grants``. group/role-scoped grants are matched against the pre-resolved
        ``groups`` / ``roles`` on the :class:`Identity` (the :class:`IdentityProvider` is
        responsible for resolving them).

        :param identity: caller identity
        :ptype identity: Identity
        :param permission: permission string
        :ptype permission: str
        :return: True when the grant exists; False otherwise
        :rtype: bool
        :raises GrantCacheUnavailableError: a read the cache needs failed and is owed (admins are
            unaffected)
        """
        if identity.is_admin:
            return True
        why = self._why_not_current()
        if why is not None:
            raise GrantCacheUnavailableError(
                f"MCP grant cache is not current ({why}); refusing {permission!r} "
                "rather than answering from grants that may have been revoked",
            )
        if (identity.principal_id, permission) in self._held:
            return True
        for group_id in identity.groups:
            if (group_id, permission) in self._held:
                return True
        for role_id in identity.roles:
            if (role_id, permission) in self._held:
                return True
        return False

    def _why_not_current(self) -> str | None:
        """why the cache may hold a revoked grant, or ``None`` when every read it needs has landed.

        :return: the reason, or ``None``
        :rtype: str | None
        """
        if self._fill_owed:
            return "the last load of the grants failed"
        if self._keys_owed:
            return f"the read of {len(self._keys_owed)} changed grant(s) failed"
        return None

    def _put(self, grant_id: UUID, held: tuple[UUID, str] | None) -> None:
        """set one grant in the cache: ``held`` is what it gives, ``None`` that it is gone.

        :param grant_id: the grant
        :ptype grant_id: UUID
        :param held: ``(principal_id, permission)``, or ``None`` for a revoked grant
        :ptype held: tuple[UUID, str] | None
        :return: nothing
        :rtype: None
        """
        grants = self._grants
        counts = self._held
        before = grants.get(grant_id)
        if before == held:
            # read again as it was held: nothing changes, and nothing is rebuilt
            return
        if before is not None:
            grants = grants.unset(grant_id)
            remaining = counts[before] - 1
            counts = counts.set(before, remaining) if remaining else counts.unset(before)
        if held is not None:
            grants = grants.set(grant_id, held)
            counts = counts.set(held, counts.get(held, 0) + 1)
        self._grants = grants
        self._held = counts

    def _begin_read(self) -> int:
        """number a read as it starts, and hold the number while it is in flight.

        :return: its number
        :rtype: int
        """
        self._reads_started += 1
        generation = self._reads_started
        self._in_flight = self._in_flight.set(generation, True)
        _READS_IN_FLIGHT.inc()
        return generation

    def _end_read(self, generation: int) -> None:
        """a read ended (landed, dropped, failed, timed out or cancelled): drop every landed mark no read in flight
        started before, a key at a time.

        :param generation: the read's number
        :ptype generation: int
        :return: nothing
        :rtype: None
        """
        self._in_flight = self._in_flight.unset(generation)
        _READS_IN_FLIGHT.dec()
        oldest = next(iter(self._in_flight), self._reads_started + 1)
        landed_at = self._landed_at
        key_landed = self._key_landed
        dropped = tuple(takewhile(lambda entry: entry[0] < oldest, landed_at.items()))
        for at, grant_id in dropped:
            landed_at = landed_at.unset(at)
            if key_landed.get(grant_id) == at:
                key_landed = key_landed.unset(grant_id)
        self._landed_at = landed_at
        self._key_landed = key_landed
        _READ_MARKS_HELD.dec(len(dropped))

    async def _apply_grant(self, grant_id: UUID) -> None:
        """read one grant by key and put it in the cache: inserted, updated, or removed when gone.

        a read that fails is owed -- :meth:`allows` refuses non-admin checks until a read of that
        grant lands (the retry pass reads it again) -- unless a read that started later already
        landed. a read that lands after one that started later is dropped: it read older rows.

        :param grant_id: the grant a row message named
        :ptype grant_id: UUID
        :return: nothing
        :rtype: None
        :raises Exception: whatever the grant reader raised, after the read is marked owed
        """
        generation = self._begin_read()
        try:
            await self._apply_grant_numbered(grant_id, generation)
        finally:
            self._end_read(generation)

    async def _apply_grant_numbered(self, grant_id: UUID, generation: int) -> None:
        """the keyed read :meth:`_apply_grant` numbered ``generation``.

        :param grant_id: the grant
        :ptype grant_id: UUID
        :param generation: the read's number
        :ptype generation: int
        :return: nothing
        :rtype: None
        :raises Exception: whatever the grant reader raised, after the read is marked owed
        """
        assert self._grant_reader is not None  # required with the registry that calls this
        landed = False
        try:
            # bounded: a read that hangs ends here, owed, and lets go of the marks landed after it
            async with asyncio.timeout(self._read_timeout_seconds):
                row = await self._grant_reader(grant_id)
            held = None if row is None else _held_by(row)[1]
            landed = True
        finally:
            # no except: the reader is the caller's, so its error has no type this module can
            # name. the read is owed whatever it raised, and the error goes on to the caller's
            # boundary (the read's task, the retry pass), which logs it.
            if not landed and generation > max(self._key_landed.get(grant_id, 0), self._filled_generation):
                self._keys_owed = self._keys_owed.set(grant_id, max(self._keys_owed.get(grant_id, 0), generation))
        # reads are numbered uniquely, so a read lands exactly when it is newer than what landed for its grant
        if generation > max(self._key_landed.get(grant_id, 0), self._filled_generation):
            self._key_landed = self._key_landed.set(grant_id, generation)
            self._landed_at = self._landed_at.set(generation, grant_id)
            _READ_MARKS_HELD.inc()  # reads are numbered uniquely: a mark set at its number is a new one
            self._put(grant_id, held)
            if generation > self._keys_owed.get(grant_id, 0):
                self._keys_owed = self._keys_owed.unset(grant_id)

    async def _fill(self) -> None:
        """read every grant into the cache: the cold start, or the fill after a whole-table change.

        a fill that fails is owed and refuses non-admin checks until one lands. a grant whose keyed
        read started after this fill and landed keeps what that read found: it read newer rows.

        :return: nothing
        :rtype: None
        :raises Exception: whatever the loader raised, after the fill is marked owed
        """
        generation = self._begin_read()
        try:
            await self._fill_numbered(generation)
        finally:
            self._end_read(generation)

    async def _fill_numbered(self, generation: int) -> None:
        """the fill :meth:`_fill` numbered ``generation``.

        :param generation: the fill's number
        :ptype generation: int
        :return: nothing
        :rtype: None
        :raises Exception: whatever the loader raised, after the fill is marked owed
        """
        landed = False
        try:
            # bounded as a keyed read is (_apply_grant_numbered)
            async with asyncio.timeout(self._read_timeout_seconds):
                rows = await self._grant_loader()
            filled = dict(_held_by(row) for row in rows)
            landed = True
        finally:
            # no except: see _apply_grant. a fill that a later one already superseded owes nothing
            if not landed and generation > self._filled_generation:
                self._fill_failed_generation = max(self._fill_failed_generation, generation)
                self._fill_owed = True
        # a fill a later one already landed read older rows: it changes nothing
        if generation > self._filled_generation:
            for grant_id, landed_at in self._key_landed.items():
                if landed_at > generation:
                    newer = self._grants.get(grant_id)
                    if newer is None:
                        filled.pop(grant_id, None)
                    else:
                        filled[grant_id] = newer
            # what each (principal, permission) is given by, counted once over the whole fill
            counts: dict[tuple[UUID, str], int] = {}
            for held in filled.values():
                counts[held] = counts.get(held, 0) + 1
            self._grants = hashed_map(filled)
            self._held = hashed_map(counts)
            self._key_landed = hashed_map((key, at) for key, at in self._key_landed.items() if at > generation)
            self._keys_owed = hashed_map((key, at) for key, at in self._keys_owed.items() if at > generation)
            self._filled_generation = generation
            if generation > self._fill_failed_generation:
                self._fill_owed = False
            log.info("MCP grant cache filled", extra={"extra_data": {"grant_count": len(self._grants)}})
