"""Per-principal NATS subject-permission allow-lists for decentralized auth (platform-auth A).

When the NATS bus moves from an anonymous shared connection to authenticated per-principal
connections, the auth-callout responder mints each connecting principal a user JWT whose pub/sub
permissions come from THIS map. The map is the single authority for "what may a {principal} pub or
sub" and exists to make two properties true and testable:

- **exhaustive** — every subject a principal needs to bootstrap and run is present; a missing
  boot-critical subject bricks that principal the moment auth is enforced (it can't even handshake).
- **least-privilege isolation** — no principal is granted the bare ``>`` or the global ``_INBOX.>``;
  isolation is per-user allow-lists. Identity-bound subjects (``agents.internal.{agent}.{pod}``,
  ``tools.internal.{pod}``, heartbeats, the principal's reply inbox) are templated with the
  CONNECTING principal's OWN ids, so principal A cannot subscribe to principal B's inbox or
  impersonate B's identity-tailed subjects.

Request/reply uses a per-connection SCOPED inbox (``_INBOX_{principal}_{id}``) plus NATS
``allow_responses``: a responder may publish to the reply-subject of a message it actually received
without holding standing publish rights on every requester's inbox. So a responder never needs a
broad ``_INBOX.>`` publish grant.

The application pub/sub subjects below are built through the canonical :class:`Subjects` factory (the
namespace prefix is never hand-typed). Each principal additionally DECLARES the JetStream resources it
touches as :class:`JsResource` records -- a name, a kind (KV bucket or stream), the
:class:`JsCapability` it needs on that resource, an optional key SCOPE, and its write intent. The
minted user JWT turns each record into a ``$KV`` publish grant plus a JetStream control-plane
allow-list PINNED per declared stream (a KV bucket ``<b>`` is backed by the stream ``KV_<b>``), so a
principal can drive JS ops only against its OWN streams and is denied the cross-principal direct-read
/ destroy a bare ``$JS.API.>`` would expose (see
:func:`threetears.nats.user_jwt.js_api_grants_for_stream`).

**Pinning the stream name is not enough on a SHARED stream.** ``{ns}-collections`` is one bucket held
by many principals, so the per-stream pin admits every principal's keys. A resource that carries a
``scope`` therefore mints a NARROWED pair -- ``$KV.{b}.{scope}.>`` on publish and
``$JS.API.DIRECT.GET.KV_{b}.$KV.{b}.{scope}.>`` on read -- and drops every JetStream verb that can
carry a key in a request BODY (``STREAM.MSG.GET``, the bare ``DIRECT.GET``, consumer create with a
``filter_subject``) or export the whole stream (``SNAPSHOT`` / ``RESTORE`` / ``PURGE`` / ``UPDATE``).
Scoping is per-resource OPT-IN: a bucket whose keys carry no scope prefix would have every read
denied by a narrowed grant -- and a denied JetStream request is never answered, so it arrives as a
ten-second deadline rather than as an error. The platform's shared POD buckets (``{ns}-ratelimits``,
``{ns}-proxy_assertion_nonces``, ``{ns}-leases``) opt in: every key 3tears writes there leads with
the writer's scope, and a pod holds :attr:`JsCapability.KV_OWNER_KEYS` narrowed to it.

A tool pod granted an AGENT's data additionally holds one :attr:`JsCapability.KV_TABLE_SCOPED`
record per granted table (:class:`AgentTableGrant`), narrowed one token past the owning agent's
scope to ``{owner_scope}.{table}.>`` -- never the agent's whole scope, which also keys its
conversations and memory. It may also hold one :attr:`JsCapability.KV_BUCKET_KEYS` record per
granted coordination bucket of that agent (:class:`AgentBucketGrant`): the WHOLE named bucket
``{ns}-{owner_scope}-{suffix}``, through key-addressed calls only.

A tool pod publishes its OWN events (``{ns}.tools.events.{pod}.{event}``, :mod:`threetears.nats.tool_events`) under
its verified id alone, into the ``{ns}-tool-events`` stream the registry declares. No principal subscribes the
family: an agent pod an operator granted a pod's events (``build_permissions(..., tool_pod_event_grants=...)``)
holds one :attr:`JsCapability.STREAM_CONSUMER` record per granted pod, filtered to that pod's subtree, and reads
nothing else from the stream.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
import dataclasses
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final
from uuid import UUID

from threetears.nats.result_delivery import result_stream_name
from threetears.nats.subjects import Subjects, get_default_namespace, sanitize_subject_segment
from threetears.nats.tool_events import tool_events_consumer_name, tool_events_stream_name

__all__ = [
    "AGENT_POD_PLATFORM_BUCKET_SUFFIXES",
    "CROSS_PLATFORM_CACHE_INVALIDATE",
    "DELTA_FILES_FORWARD_FAMILY",
    "WRITER_BEAT_KEY_SCOPE",
    "COORDINATION_BUCKET_SUFFIX_GRAMMAR",
    "DATA_VERSIONS_BUCKET_SUFFIX",
    "KV_KEY_SCOPE_GRAMMAR",
    "GATEWAY_DOOR_PROOF_NONCE_BUCKET",
    "KV_STREAM_PREFIX",
    "PARKED_WRITES_BUCKET",
    "POD_STATE_BUCKET",
    "MAX_COORDINATION_BUCKETS",
    "MAX_COORDINATION_BUCKET_SUFFIX_CHARS",
    "SERVER_USER_INFO_SUBJECT",
    "TOOL_POD_OBJECTS_BUCKET_SUFFIX",
    "TOOL_POD_POINTERS_BUCKET_SUFFIX",
    "WORKSPACE_LOCKS_BUCKET_SUFFIX",
    "AgentBucketGrant",
    "EpochChangeGrant",
    "AgentTableGrant",
    "JsCapability",
    "JsResource",
    "JsResourceKind",
    "Principal",
    "PrincipalPermissions",
    "agent_config_bucket_name",
    "agent_config_kv_key",
    "agent_platform_bucket_suffix",
    "build_permissions",
    "capability_declares",
    "capability_is_scoped",
    "coordination_bucket_name",
    "data_version_kv_key",
    "data_versions_bucket_name",
    "inbox_prefix_for",
    "kv_bucket_names",
    "kv_key_scope_for",
    "tool_pod_object_store_name",
    "tool_pod_pointers_bucket_name",
]

#: the ONE deliberately non-namespaced subject (every 3tears collection in every process listens on
#: it regardless of env prefix). mirrors :meth:`Subjects.cache_invalidate`.
CROSS_PLATFORM_CACHE_INVALIDATE = "threetears.cache.invalidate"

#: the owner-routed forward family a pod's copy asks its writer replica to recreate a lost or unreadable delta file in
#: (``threetears.core.collections.delta_recreate``, docs/design-pod-delta-files.md decision 29). Granted to a tool pod whose
#: registry row opts in (``build_permissions(..., delta_files=True)``, decision 30), the way ``object_store`` is.
DELTA_FILES_FORWARD_FAMILY: Final = "delta-files"

#: the first token of every writer beat's key in the platform's ``leases`` bucket
#: (``threetears.core.collections.lost_writes``): a tool pod that opts in to delta files reads them, never writes, to
#: tell a load's writer gone (``threetears.core.collections.delta_recreate``)
WRITER_BEAT_KEY_SCOPE: Final = "write-ledger"

#: the platform's shared bucket a tool pod keeps its file sets' lasting state in (``{ns}-pod-state``: landed notes,
#: set positions, failed cuts' records; ``threetears.core.coordination.pod_state``), beside ``{ns}-leases`` and
#: owner-keyed as it is. WHY its own bucket (the owner's ruling, 2026-12-11): kept in ``leases`` (1 MiB, discard new),
#: two report sets' notes filled it on cobalt dev and every new lease was refused; apart, a full one refuses state
#: alone. Declared and bounded by the hub, as every shared pod bucket is
POD_STATE_BUCKET: Final = "pod-state"

#: grammar every L2 key-scope segment must satisfy, matched as a whole string.
#:
#: DELIBERATELY STRICTER than the JetStream KV key grammar
#: (``^[-/_=.a-zA-Z0-9]+$``, ``threetears.core.collections.base._KV_KEY_GRAMMAR``), which
#: carries ``.`` and ``/`` INSIDE its character class. a scope is the leading NATS subject
#: TOKEN of ``$KV.{bucket}.{scope}.{table}.{body}``: a dot in it silently produces two tokens,
#: so a per-principal grant of ``$KV.{bucket}.{scope}.>`` would stop matching the keys the
#: principal writes -- a check that accepts a dot validates nothing about the property the
#: scope exists to provide. reusing the key grammar here was the mistake this constant exists
#: to make impossible.
KV_KEY_SCOPE_GRAMMAR: Final[re.Pattern[str]] = re.compile(r"^[-_=a-zA-Z0-9]+$")

#: what one AGENT_POD-declared coordination bucket SUFFIX may contain.
#:
#: A KV bucket ``<b>`` is backed by the stream ``KV_<b>``, and a stream name is ONE
#: subject token, so a dot in the suffix would split the token and silently point every
#: emitted grant at a subject shape nothing matches. The remaining characters are what
#: nats-server accepts in a bucket name.
COORDINATION_BUCKET_SUFFIX_GRAMMAR: Final[re.Pattern[str]] = re.compile(r"^[-_a-zA-Z0-9]+$")

#: how many coordination buckets ONE agent may declare.
#:
#: The prefix (see :func:`_coordination_resources`) is what stops a declaration reaching
#: another principal's buckets; it is not what stops a declaration being expensive. Each
#: entry materialises one JetStream stream on the platform's bus, so the count is bounded
#: as well. Generous relative to what any product needs -- the survey engine, which
#: motivated this, declares six -- and low enough that a runaway manifest is refused
#: rather than provisioned.
MAX_COORDINATION_BUCKETS: Final[int] = 16

#: longest coordination bucket suffix accepted. the composed name is
#: ``{ns}-{scope}-{suffix}`` and its stream is ``KV_`` plus that; the scope alone is 42
#: characters, so this keeps the whole stream name well inside what nats-server accepts
#: while leaving room for a name that says what the bucket is for.
MAX_COORDINATION_BUCKET_SUFFIX_CHARS: Final[int] = 64

#: the suffix of the KV bucket that holds each pod-owned data space's version state, one key per
#: owning principal. the bucket is ``{ns}-data-versions``: ``NatsClient.kv_bucket`` layers the
#: ``{ns}-`` prefix over this suffix, and :func:`data_versions_bucket_name` renders the whole name
#: for a caller that opens the bucket directly. the hub creates the bucket and writes it; a pod
#: binds it and reads and watches its own key (:attr:`JsCapability.KV_KEY_READ`).
DATA_VERSIONS_BUCKET_SUFFIX: Final[str] = "data-versions"

#: the suffix of the bucket that holds one agent's workspace file locks
#: (:class:`threetears.agent.workspace.WorkspaceFileLease`). the bucket is the agent's OWN, composed
#: ``{ns}-{scope}-workspace-locks`` exactly as a declared coordination bucket is: its keys name
#: workspace ids and file paths, so a bucket every agent shared would let any agent list another
#: customer's paths and create or delete any lock.
WORKSPACE_LOCKS_BUCKET_SUFFIX: Final[str] = "workspace-locks"

#: the per-agent buckets the PLATFORM gives every agent pod, whatever its row declares. each is
#: composed under the agent's scope like a declared coordination bucket, granted by
#: :func:`build_permissions` and declared by the hub; the pod binds it and never creates it.
AGENT_POD_PLATFORM_BUCKET_SUFFIXES: Final[tuple[str, ...]] = (WORKSPACE_LOCKS_BUCKET_SUFFIX,)

#: the suffix of a tool pod's OWN Object Store bucket, ``{ns}-{pod scope}-objects``: immutable named
#: objects the pod writes and reads (a copy follower's checkpoint parts). The hub declares it when
#: the pod asks (``Subjects.hub_object_store_declare``), bounded, on memory storage; the pod binds it
#: and never creates or purges it, and asks the hub to retire what it no longer serves.
TOOL_POD_OBJECTS_BUCKET_SUFFIX: Final[str] = "objects"

#: the suffix of a tool pod's OWN pointer bucket, ``{ns}-{pod scope}-pointers``: small KV entries
#: naming which objects are current, watched by every replica of the pod. Declared with the Object
#: Store, in the uniform pod-bucket shape.
TOOL_POD_POINTERS_BUCKET_SUFFIX: Final[str] = "pointers"

#: the prefix of the JetStream stream backing a KV bucket: a bucket ``<b>`` is the stream ``KV_<b>``, as
#: NATS (and nats-py's ``create_key_value``) names it. Compose the name with :func:`kv_stream_name`.
KV_STREAM_PREFIX: Final[str] = "KV_"

#: the bucket suffix of the gateway's ledger of spent door-proof ids (the wrapper prefixes the
#: namespace); the gateway declares it, and its grant is the gateway principal's
GATEWAY_DOOR_PROOF_NONCE_BUCKET: Final[str] = "gateway-door-proof-nonces"

#: the bucket suffix of the hub's parked writes (the wrapper prefixes the namespace): extra writes that failed, kept
#: until they are done again (``threetears.core.coordination.parked_writes``). The hub declares it at start; its grant
#: is the hub principal's
PARKED_WRITES_BUCKET: Final[str] = "parked-writes"

#: the server's own answer to "what is my credential": a connection that publishes here gets its
#: OWN user, account, permissions and remaining credential lifetime back on its inbox, and nothing
#: about any other connection. Granted to the principals that renew a credential without being
#: told its lifetime (``NatsClient.credential_ttl_from_server``).
SERVER_USER_INFO_SUBJECT: Final[str] = "$SYS.REQ.USER.INFO"

#: the suffix of the agent-config hot cache. platform-historical: underscore-joined to the
#: namespace (``{ns}_agent_config``) rather than layered as ``{ns}-``, so it is opened by its FULL
#: name (:func:`agent_config_bucket_name`) and never through ``kv_bucket``.
_AGENT_CONFIG_BUCKET_SUFFIX: Final[str] = "_agent_config"


class Principal(StrEnum):
    """a connection identity class the bus authenticates and scopes permissions for.

    Every member is REFERENCED: :data:`_RESOLVERS` carries one resolver per member, and
    :func:`kv_key_scope_for` answers a scope for each. A member with neither is a scope value that
    cannot legally be produced, which is what blocked two downstream shards from wiring a principal
    at all -- ``AGENT_ROUTER`` and ``DATASET_EXECUTOR`` are here for exactly that reason.

    Adopting a member is a GRANT-SURFACE change, not a migration. ``REGISTRY``, ``HUB``, ``GATEWAY``,
    ``CHANNEL_ADAPTER``, ``AGENT_ROUTER`` and ``DATASET_EXECUTOR`` all connect as STATIC NATS users
    today and never reach the auth callout, so their resolvers describe what the static conf should
    say rather than what is currently minted. The static half is its own piece of work.
    """

    AGENT_POD = "agent_pod"
    TOOL_POD = "tool_pod"
    REGISTRY = "registry"
    HUB = "hub"
    GATEWAY = "gateway"
    CHANNEL_ADAPTER = "channel_adapter"
    AGENT_ROUTER = "agent_router"
    DATASET_EXECUTOR = "dataset_executor"


class JsResourceKind(StrEnum):
    """what kind of JetStream resource one declaration names.

    A KV bucket ``<b>`` is backed by the stream ``KV_<b>`` and additionally owns the ``$KV.<b>.>``
    data subtree; an Object Store bucket ``<b>`` is backed by ``OBJ_<b>`` and owns ``$O.<b>.>``; a
    plain stream owns neither. The mint needs to tell them apart, so the record says
    which it is rather than guessing from the name.
    """

    KV_BUCKET = "kv_bucket"
    STREAM = "stream"
    OBJECT_STORE = "object_store"


class JsCapability(StrEnum):
    """what one principal may do against one JetStream stream.

    **No pod principal ever holds a stream-management verb.** ``STREAM.CREATE`` and ``STREAM.UPDATE``
    accept ``sources`` and ``republish`` in the request BODY, where no subject permission can see
    them, so either one held against a stream of the holder's own lets it copy ANY stream's
    messages -- another agent's bucket, the shared collections bucket, the audit stream -- into one
    it can read. ``DELETE``, ``PURGE``, ``SNAPSHOT`` and ``RESTORE`` destroy, export or replace
    state. The hub declares every bucket and stream a pod touches; a pod binds and works inside
    them, through :attr:`KV_BUCKET_KEYS` on a bucket of its own, :attr:`KV_OWNER_KEYS` on a shared
    pod bucket, a scoped capability on the shared collections bucket, and :attr:`STREAM_CONSUMER`
    on a plain stream.
    ``tests/enforcement/test_kv_grant_capability.py`` refuses a management verb in any pod's minted
    grant.

    :cvar FULL: every JS op nats-py issues against this stream, stream management included. the
        grant of an infrastructure identity that declares what it opens (the registry's result
        stream, the router's turn stream); never a pod's.
    :cvar KV_SCOPED: bind (``STREAM.INFO``) plus a direct read of the principal's OWN key scope, and
        nothing else -- no body-carried read, no consumer, no destroy, no whole-stream export.
    :cvar KV_SCOPED_DECLARE: :attr:`KV_SCOPED` plus ``STREAM.CREATE`` and ``STREAM.UPDATE``. the
        DECLARING identity alone; never a pod. ``UPDATE`` is a read-all primitive on a shared stream
        (``republish`` / ``sources`` mirror every key to a subject the caller names), which is why
        this is a distinct capability rather than a softening of :attr:`KV_SCOPED`.
    :cvar KV_KEY_READ: bind, direct read and WATCH of exactly ONE whole key, carried in the
        resource's ``scope``, and nothing else -- never a write, never another key. For a bucket
        whose keys are single tokens owned one per principal (``{ns}-data-versions``), where a
        :attr:`KV_SCOPED` ``{scope}.>`` tail would match none of them. The watch is granted only in
        the form that names its filter in the SUBJECT (``CONSUMER.CREATE.{stream}.{name}.{filter}``,
        which the server checks against the body), so a watcher must create a NAMED consumer;
        nats-py's ``KeyValue.watch`` creates an unnamed one and is refused.
    :cvar KV_TABLE_SCOPED: :attr:`KV_SCOPED` narrowed one token further, to ONE table of ANOTHER
        principal's scope: bind plus a direct read of ``{scope}.{table}.>``, and a ``$KV.`` publish
        of the same prefix only when the resource is writable. For a tool pod granted an agent's
        data, whose owner stack keys every entry under the AGENT's scope so the agent's own cache
        sees the pod's writes. The table rides in :attr:`JsResource.table` rather than in the scope,
        because the scope is one subject token by contract. No watch and no consumer: the
        collection layer's L2 path is key-addressed get, put, compare-and-set and delete, none of
        which creates one.
    :cvar KV_BUCKET_KEYS: a pod's grant on an UNSCOPED bucket -- its own coordination buckets, the
        platform's shared per-agent buckets, and an agent's coordination bucket an operator granted a
        tool pod -- where the bucket rather than a key prefix is the isolation boundary. The whole
        bucket, and nothing about the stream itself: bind (``STREAM.INFO``), a read in both of the
        forms nats-py issues -- the body-carried ``STREAM.MSG.GET`` for a bucket without
        ``allow_direct`` and the subject-carried ``DIRECT.GET`` for one with it -- a key watch or
        key listing through a NAMED consumer whose filter rides in the create subject
        (``CONSUMER.CREATE.{stream}.{name}.$KV.{bucket}.…``), and a ``$KV.`` publish (put,
        compare-and-set, delete) only when the resource is writable. A body-carried read or a
        filtered consumer reaches nothing the grant does not already cover. Never a stream-admin
        verb (see above), never the unnamed or durable consumer create.
    :cvar KV_OWNER_KEYS: a pod's grant on one of the platform's SHARED pod buckets
        (``{ns}-ratelimits``, ``{ns}-proxy_assertion_nonces``, ``{ns}-leases``), where every pod of
        a kind binds the same bucket and the KEY rather than the bucket is the isolation boundary:
        every key a pod writes there leads with its own scope (:func:`kv_key_scope_for`), carried
        in the resource's ``scope``. Bind (``STREAM.INFO``), a subject-carried read of
        ``{scope}.>`` (``DIRECT.GET`` -- the bucket runs ``allow_direct``, which the hub declares),
        a key watch or listing through a NAMED consumer filtered inside ``{scope}.>``, and a
        ``$KV.`` publish of ``{scope}.>`` when writable. NOT the body-carried
        ``STREAM.MSG.GET``: its key rides in the request body, where no subject permission can
        narrow it to one owner, so granting it would be a read of every pod's keys.
    :cvar STREAM_CONSUMER: a pod's grant on a plain stream it COLLECTS from: exactly one verb, the
        NAMED consumer create with its filter in the subject
        (``CONSUMER.CREATE.{stream}.*.{filter}``), where the filter is the resource's
        :attr:`JsResource.filter_subject` -- a pattern inside the pod's OWN subjects. nats-server
        refuses a create whose body filter differs from the subject's, so the consumer can deliver
        nothing but the pod's own messages, and it delivers them PUSHED to the pod's own inbox. No
        unnamed or durable create (their filter rides only in the body), no ``MSG.NEXT``, ``INFO``
        or ``DELETE`` (each reaches a consumer by name, whoever created it), no stream verb at all.
        A stream a pod only PUBLISHES to needs no JetStream grant: a JetStream publish is a core
        publish acknowledged on the publisher's own inbox.
    :cvar OBJECT_STORE_OBJECTS: a pod's grant on an Object Store bucket of its own
        (``{ns}-{pod scope}-objects``), where the bucket is the isolation boundary: bind
        (``STREAM.INFO``), a metadata read by subject (``DIRECT.GET.{stream}.$O.{bucket}.M.>``, the
        bucket runs ``allow_direct``), a NAMED consumer whose filter rides in the create subject
        inside the bucket (``CONSUMER.CREATE.{stream}.*.$O.{bucket}.>``) to read chunks and list
        metadata, and the ``$O.{bucket}.>`` publish when writable. Never a management verb -- deleting
        an object purges subjects, which the hub does on the pod's request -- never
        ``STREAM.MSG.GET`` / ``STREAM.MSG.DELETE``, and never the unnamed consumer nats-py's own
        ``ObjectStore.get`` creates (``threetears.nats.object_store`` reads through named ones).
    """

    FULL = "full"
    KV_SCOPED = "kv_scoped"
    KV_SCOPED_DECLARE = "kv_scoped_declare"
    KV_KEY_READ = "kv_key_read"
    KV_TABLE_SCOPED = "kv_table_scoped"
    KV_BUCKET_KEYS = "kv_bucket_keys"
    KV_OWNER_KEYS = "kv_owner_keys"
    STREAM_CONSUMER = "stream_consumer"
    OBJECT_STORE_OBJECTS = "object_store_objects"


#: capabilities whose grants are narrowed to one key scope, and therefore REQUIRE a scope.
_SCOPED_CAPABILITIES: Final[frozenset[JsCapability]] = frozenset(
    {
        JsCapability.KV_SCOPED,
        JsCapability.KV_SCOPED_DECLARE,
        JsCapability.KV_KEY_READ,
        JsCapability.KV_TABLE_SCOPED,
        JsCapability.KV_OWNER_KEYS,
    }
)

#: capabilities narrowed to one TABLE within their scope, and therefore REQUIRE a table.
_TABLE_CAPABILITIES: Final[frozenset[JsCapability]] = frozenset({JsCapability.KV_TABLE_SCOPED})

#: capabilities that read and never write, and therefore REFUSE write intent.
_READ_ONLY_CAPABILITIES: Final[frozenset[JsCapability]] = frozenset({JsCapability.KV_KEY_READ})

#: capabilities that may create or update the resource. never granted to a pod principal.
_DECLARING_CAPABILITIES: Final[frozenset[JsCapability]] = frozenset({JsCapability.KV_SCOPED_DECLARE})


def capability_is_scoped(capability: JsCapability) -> bool:
    """whether ``capability`` narrows its grants to one key scope.

    :param capability: the capability under test
    :ptype capability: JsCapability
    :return: whether a scope is required and the emitted grants carry it
    :rtype: bool
    """
    return capability in _SCOPED_CAPABILITIES


def capability_declares(capability: JsCapability) -> bool:
    """whether ``capability`` may CREATE or UPDATE the resource.

    ``declare`` is deliberately distinct from "admin": it is the narrow authority the identity that
    owns a shared bucket's canonical configuration needs, and no pod principal may hold it.

    :param capability: the capability under test
    :ptype capability: JsCapability
    :return: whether the capability carries ``STREAM.CREATE`` and ``STREAM.UPDATE``
    :rtype: bool
    """
    return capability in _DECLARING_CAPABILITIES


@dataclass(frozen=True, slots=True)
class JsResource:
    """one JetStream resource a principal declares, with the capability it needs on it.

    ONE record for both kinds. KV buckets and streams were previously two flat tuples of names,
    which made the capability question unaskable of either: a name alone cannot say "read my own
    scope and nothing else". The scope and the write intent live here for the same reason -- a
    bucket added to a resolver without a decision on both is the shape that reopens the hole.

    :param name: the bucket name (prefix included) or the stream name, verbatim
    :ptype name: str
    :param kind: whether ``name`` is a KV bucket or a plain stream
    :ptype kind: JsResourceKind
    :param capability: what this principal may do against the backing stream
    :ptype capability: JsCapability
    :param scope: the L2 key scope this principal writes under, from :func:`kv_key_scope_for`;
        ``None`` for a resource whose keys carry no scope prefix
    :ptype scope: str | None
    :param writable: whether the principal may publish into the bucket's ``$KV.`` data subtree.
        ``False`` yields a read-only grant -- a KV read is a ``$JS.API`` request, never a ``$KV.``
        publish, so the two are genuinely separable
    :ptype writable: bool
    :param table: the one table within ``scope`` a :attr:`JsCapability.KV_TABLE_SCOPED` grant
        covers; ``None`` for every other capability
    :ptype table: str | None
    :param filter_subject: the subject pattern a :attr:`JsCapability.STREAM_CONSUMER` holder's
        consumers must filter on -- inside the holder's own subjects; ``None`` for every other
        capability
    :ptype filter_subject: str | None
    :param consumer_name: the ONE consumer name a :attr:`JsCapability.STREAM_CONSUMER` holder may create
        under ``filter_subject``, or ``None`` for any name. A durable consumer's name is predictable, and a
        create on an existing name updates it -- its filter and its delivery included -- so a grant open to
        any name lets another holder take a durable over; pinning the name makes it the holder's alone.
        ``None`` for every other capability
    :ptype consumer_name: str | None
    """

    name: str
    kind: JsResourceKind
    capability: JsCapability
    scope: str | None
    writable: bool
    table: str | None = None
    filter_subject: str | None = None
    consumer_name: str | None = None

    def __post_init__(self) -> None:
        """refuse a record whose scope, table and capability disagree.

        :return: nothing
        :rtype: None
        :raises ValueError: if a scoped capability carries no scope, if an unscoped capability
            carries one, if the scope is not a single subject token, if a stream is given a KV
            capability, if a read-only capability is declared writable, if a plain stream is
            declared writable, if a table is missing, malformed, or given to a capability that
            does not narrow to one, or if a consumer filter is missing, could widen, or is given
            to a capability that is not a consumer grant
        """
        if self.consumer_name is not None and (
            self.capability is not JsCapability.STREAM_CONSUMER or not _CONSUMER_NAME.fullmatch(self.consumer_name)
        ):
            raise ValueError(
                f"resource {self.name!r} pins consumer name {self.consumer_name!r}; a pinned name belongs to a "
                f"{JsCapability.STREAM_CONSUMER.value} grant and is one subject token matching {_CONSUMER_NAME.pattern}"
            )
        if self.capability is JsCapability.STREAM_CONSUMER:
            _validate_consumer_filter(self.name, self.filter_subject)
        elif self.filter_subject is not None:
            raise ValueError(
                f"resource {self.name!r} carries consumer filter {self.filter_subject!r} with capability "
                f"{self.capability.value}, which is not a consumer grant; a filter that is recorded but "
                f"not enforced reads as narrowing that is not there"
            )
        if self.capability in _TABLE_CAPABILITIES:
            if self.table is None or not KV_KEY_SCOPE_GRAMMAR.match(self.table):
                raise ValueError(
                    f"KV bucket {self.name!r} is declared with {self.capability.value} but table "
                    f"{self.table!r} is not one subject token matching {KV_KEY_SCOPE_GRAMMAR.pattern}; "
                    f"a missing table would widen the grant to the whole scope, and a dot or wildcard "
                    f"in it would split or widen the prefix"
                )
        elif self.table is not None:
            raise ValueError(
                f"resource {self.name!r} carries table {self.table!r} with capability "
                f"{self.capability.value}, which does not narrow to a table; a table that is recorded "
                f"but not enforced reads as narrowing that is not there"
            )
        if capability_is_scoped(self.capability):
            if self.kind is not JsResourceKind.KV_BUCKET:
                raise ValueError(f"{self.capability.value} applies to a KV bucket, not to stream {self.name!r}")
            if self.scope is None:
                raise ValueError(
                    f"KV bucket {self.name!r} is declared with {self.capability.value} but this principal "
                    f"has no key scope; a scoped grant with no scope would either widen to the whole "
                    f"bucket or match nothing, and a grant that matches nothing fails as a deadline"
                )
            if not KV_KEY_SCOPE_GRAMMAR.match(self.scope):
                raise ValueError(
                    f"kv key scope {self.scope!r} does not match {KV_KEY_SCOPE_GRAMMAR.pattern}; a scope "
                    f"is ONE subject token, so a dot in it silently produces two and the grant stops "
                    f"matching the keys the principal writes"
                )
        elif self.scope is not None:
            raise ValueError(
                f"resource {self.name!r} carries scope {self.scope!r} with capability "
                f"{self.capability.value}, which emits an UNSCOPED grant; a scope that is recorded but "
                f"not enforced reads as isolation that is not there"
            )
        if self.capability in _READ_ONLY_CAPABILITIES and self.writable:
            raise ValueError(
                f"KV bucket {self.name!r} is declared with {self.capability.value}, which grants a read "
                f"and a watch of one key and never a write; write intent here would mint a $KV. "
                f"publish grant the capability exists to withhold"
            )
        if self.capability is JsCapability.KV_BUCKET_KEYS and self.kind is not JsResourceKind.KV_BUCKET:
            raise ValueError(
                f"{self.capability.value} applies to a KV bucket, not to stream {self.name!r}; the "
                f"capability's reads are addressed by $KV. key subjects a plain stream does not own"
            )
        if self.capability is JsCapability.STREAM_CONSUMER and self.kind is not JsResourceKind.STREAM:
            raise ValueError(
                f"{self.capability.value} applies to a plain stream, not to KV bucket {self.name!r}; a "
                f"pod's grant on an unscoped bucket is {JsCapability.KV_BUCKET_KEYS.value}"
            )
        if (self.capability is JsCapability.OBJECT_STORE_OBJECTS) != (self.kind is JsResourceKind.OBJECT_STORE):
            raise ValueError(
                f"resource {self.name!r} pairs kind {self.kind.value} with capability {self.capability.value}; an "
                f"Object Store bucket is granted {JsCapability.OBJECT_STORE_OBJECTS.value} and that capability "
                f"applies to nothing else, since its reads are addressed by $O. subjects only an Object Store owns"
            )
        if self.kind is JsResourceKind.STREAM and self.writable:
            raise ValueError(
                f"stream {self.name!r} is not a KV bucket and owns no $KV. data subtree, so write "
                f"intent is not expressible for it"
            )

    @property
    def stream_name(self) -> str:
        """the JetStream stream backing this resource.

        :return: ``KV_{name}`` for a KV bucket, ``OBJ_{name}`` for an Object Store, ``name`` for a stream
        :rtype: str
        """
        if self.kind is JsResourceKind.KV_BUCKET:
            return kv_stream_name(self.name)
        if self.kind is JsResourceKind.OBJECT_STORE:
            return f"OBJ_{self.name}"
        return self.name

    @property
    def key_prefix(self) -> str | None:
        """the key prefix every emitted grant on this resource is narrowed to.

        The ONE value the minted ``$KV.`` publish tail and the direct-read tail are built from, so
        the two can never narrow to different prefixes.

        :return: ``{scope}.{table}`` for a table-scoped resource, the scope for any other scoped
            one, ``None`` for an unscoped one
        :rtype: str | None
        """
        if self.table is not None:
            return f"{self.scope}.{self.table}"
        return self.scope

    @classmethod
    def kv_table(cls, name: str, *, scope: str, table: str, writable: bool) -> JsResource:
        """declare ONE table of ANOTHER principal's key scope in a shared KV bucket.

        :param name: fully-qualified bucket name, prefix included
        :ptype name: str
        :param scope: the owning principal's L2 key scope, from :func:`kv_key_scope_for`
        :ptype scope: str
        :param table: the one table within ``scope`` the holder may reach; a single subject token
        :ptype table: str
        :param writable: whether the holder may write that table's keys as well as read them
        :ptype writable: bool
        :return: the resource record
        :rtype: JsResource
        :raises ValueError: if ``scope`` or ``table`` is not a single subject token matching
            :data:`KV_KEY_SCOPE_GRAMMAR`
        """
        return cls(
            name=name,
            kind=JsResourceKind.KV_BUCKET,
            capability=JsCapability.KV_TABLE_SCOPED,
            scope=scope,
            writable=writable,
            table=table,
        )

    @classmethod
    def kv_bucket_keys(cls, name: str, *, writable: bool) -> JsResource:
        """declare a pod's access to the whole of ONE unscoped bucket the hub declared.

        :param name: fully-qualified bucket name, prefix included
        :ptype name: str
        :param writable: whether the holder may put, compare-and-set and delete keys as well as read
        :ptype writable: bool
        :return: the resource record
        :rtype: JsResource
        """
        return cls(
            name=name,
            kind=JsResourceKind.KV_BUCKET,
            capability=JsCapability.KV_BUCKET_KEYS,
            scope=None,
            writable=writable,
        )

    @classmethod
    def kv_owner_keys(cls, name: str, *, scope: str, writable: bool) -> JsResource:
        """declare a pod's access to its OWN keys in one shared bucket the hub declared.

        :param name: fully-qualified bucket name, prefix included
        :ptype name: str
        :param scope: the holder's own key scope, from :func:`kv_key_scope_for`; every key it
            reaches is ``{scope}.<rest>``
        :ptype scope: str
        :param writable: whether the holder may put, compare-and-set and delete its keys as well
            as read them
        :ptype writable: bool
        :return: the resource record, at :attr:`JsCapability.KV_OWNER_KEYS`
        :rtype: JsResource
        :raises ValueError: if ``scope`` is not a single subject token matching
            :data:`KV_KEY_SCOPE_GRAMMAR`
        """
        return cls(
            name=name,
            kind=JsResourceKind.KV_BUCKET,
            capability=JsCapability.KV_OWNER_KEYS,
            scope=scope,
            writable=writable,
        )

    @classmethod
    def kv(cls, name: str, *, scope: str | None, writable: bool, declare: bool = False) -> JsResource:
        """declare one KV bucket.

        ``scope`` and ``writable`` are keyword-only and have NO defaults on purpose: adding a bucket
        to a resolver must be a decision about both, and a default would let the next bucket inherit
        somebody else's answer.

        :param name: fully-qualified bucket name, prefix included
        :ptype name: str
        :param scope: the principal's L2 key scope, or ``None`` for a bucket whose keys carry none
        :ptype scope: str | None
        :param writable: whether the principal writes into the bucket
        :ptype writable: bool
        :param declare: whether this principal owns the bucket's canonical configuration
        :ptype declare: bool
        :return: the resource record
        :rtype: JsResource
        :raises ValueError: if ``declare`` is asked for without a scope, or the record is otherwise
            inconsistent (see :meth:`__post_init__`)
        """
        if scope is None:
            capability = JsCapability.FULL
        elif declare:
            capability = JsCapability.KV_SCOPED_DECLARE
        else:
            capability = JsCapability.KV_SCOPED
        if declare and scope is None:
            raise ValueError(
                f"KV bucket {name!r} asks to be declared without a scope; the declaring capability "
                f"exists for the SHARED scoped bucket, and granting CREATE/UPDATE on an unscoped one "
                f"buys nothing the FULL capability does not already carry"
            )
        return cls(name=name, kind=JsResourceKind.KV_BUCKET, capability=capability, scope=scope, writable=writable)

    @classmethod
    def kv_key_read(cls, name: str, *, key: str) -> JsResource:
        """declare a read and watch of exactly ONE key of one KV bucket, and nothing else.

        The key rides in ``scope`` -- the field every scoped capability's grants read -- and is
        the WHOLE key rather than a prefix: :attr:`JsCapability.KV_KEY_READ` emits it as a literal
        final token, never followed by ``.>``. Always read-only.

        :param name: fully-qualified bucket name, prefix included
        :ptype name: str
        :param key: the one key the holder may read and watch; a single subject token
        :ptype key: str
        :return: the resource record
        :rtype: JsResource
        :raises ValueError: if ``key`` is not a single subject token matching
            :data:`KV_KEY_SCOPE_GRAMMAR`
        """
        return cls(
            name=name,
            kind=JsResourceKind.KV_BUCKET,
            capability=JsCapability.KV_KEY_READ,
            scope=key,
            writable=False,
        )

    @classmethod
    def object_store(cls, name: str, *, writable: bool) -> JsResource:
        """declare a pod's access to the whole of ONE Object Store bucket the hub declared.

        :param name: fully-qualified bucket name, prefix included
        :ptype name: str
        :param writable: whether the holder may write objects as well as read them
        :ptype writable: bool
        :return: the resource record, at :attr:`JsCapability.OBJECT_STORE_OBJECTS`
        :rtype: JsResource
        """
        return cls(
            name=name,
            kind=JsResourceKind.OBJECT_STORE,
            capability=JsCapability.OBJECT_STORE_OBJECTS,
            scope=None,
            writable=writable,
        )

    @classmethod
    def stream(cls, name: str) -> JsResource:
        """declare one plain JetStream stream.

        At :attr:`JsCapability.FULL`, stream management included: this is the declaration of an
        infrastructure identity that creates what it opens -- the registry declares the result
        stream at startup through ``STREAM.CREATE``. A pod declares its streams through
        :meth:`stream_consumer` instead.

        :param name: the stream name, verbatim
        :ptype name: str
        :return: the resource record
        :rtype: JsResource
        """
        return cls(name=name, kind=JsResourceKind.STREAM, capability=JsCapability.FULL, scope=None, writable=False)

    @classmethod
    def stream_consumer(cls, name: str, *, filter_subject: str, consumer_name: str | None = None) -> JsResource:
        """declare a pod's collection of its OWN messages from one plain stream another identity declared.

        ``filter_subject`` is keyword-only and has no default: a consumer grant is a read, and a
        read must say what it reads. The holder may create only named consumers whose filter is
        this pattern, so it must lie inside subjects that are the holder's own.

        :param name: the stream name, verbatim
        :ptype name: str
        :param filter_subject: the subject pattern the holder's consumers filter on
        :ptype filter_subject: str
        :param consumer_name: the one consumer name the holder may create, or ``None`` for any name; pin it
            for a durable consumer, whose name another holder could otherwise re-create
        :ptype consumer_name: str | None
        :return: the resource record, at :attr:`JsCapability.STREAM_CONSUMER`
        :rtype: JsResource
        :raises ValueError: if the filter could widen (see :func:`_validate_consumer_filter`), or the name is
            not one subject token
        """
        return cls(
            name=name,
            kind=JsResourceKind.STREAM,
            capability=JsCapability.STREAM_CONSUMER,
            scope=None,
            writable=False,
            filter_subject=filter_subject,
            consumer_name=consumer_name,
        )


#: what a pinned consumer name may be: one subject token nats-server accepts as a consumer name
_CONSUMER_NAME: Final[re.Pattern[str]] = re.compile(r"[-_a-zA-Z0-9]+")


def _validate_consumer_filter(stream: str, filter_subject: str | None) -> None:
    """refuse a consumer filter that is missing or could reach beyond one principal's subjects.

    The filter is rendered into the grant ``CONSUMER.CREATE.{stream}.*.{filter}``, so its shape IS
    the grant's reach. A full-wildcard ``>`` anywhere widens it to every subject below; a wildcard
    in the namespace or area token widens it across every namespace or subject family; an empty or
    blank token renders a grant nothing matches, which fails as a deadline rather than a refusal.

    :param stream: the stream the filter is for, for the message
    :ptype stream: str
    :param filter_subject: the filter pattern
    :ptype filter_subject: str | None
    :return: nothing
    :rtype: None
    :raises ValueError: if the filter is missing or has any of the shapes above
    """
    if not filter_subject:
        raise ValueError(
            f"a consumer grant on stream {stream!r} needs a filter subject; with none, a consumer could "
            f"filter on the whole stream, which is every principal's messages"
        )
    tokens = filter_subject.split(".")
    widening = (
        len(tokens) < 3
        or any(not token or token != token.strip() or " " in token for token in tokens)
        or any(token == ">" for token in tokens)
        or "*" in tokens[:2]
    )
    if widening:
        raise ValueError(
            f"consumer filter {filter_subject!r} on stream {stream!r} could widen past one principal's "
            f"subjects: a consumer filter is at least three literal-rooted tokens, names its namespace "
            f"and area literally, carries no '>' and no empty or blank token"
        )


@dataclass(frozen=True, slots=True)
class PrincipalPermissions:
    """the resolved pub/sub allow-list + JetStream resources for one connection.

    :param publish: subjects (concrete or wildcard patterns) the principal may publish to. for
        request/reply this is the request subject (a request is a publish + an inbox subscribe).
    :ptype publish: tuple[str, ...]
    :param subscribe: subjects the principal may subscribe to, including its own scoped reply inbox.
    :ptype subscribe: tuple[str, ...]
    :param allow_responses: when true the principal may reply to the reply-subject of any message it
        received, without a standing publish grant on the requester's inbox (NATS ``allow_responses``).
        set for every principal that answers requests.
    :ptype allow_responses: bool
    :param inbox_prefix: the scoped request/reply inbox prefix this principal's client must use
        (never the global ``_INBOX``); ``{inbox_prefix}.>`` is included in ``subscribe``.
    :ptype inbox_prefix: str
    :param js_resources: every JetStream KV bucket and stream this principal touches, each with the
        capability it needs on it. ONE tuple for both kinds -- see :class:`JsResource`.
    :ptype js_resources: tuple[JsResource, ...]
    """

    publish: tuple[str, ...]
    subscribe: tuple[str, ...]
    allow_responses: bool
    inbox_prefix: str
    js_resources: tuple[JsResource, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class AgentTableGrant:
    """one table of one AGENT's data a tool pod may reach in the shared collections bucket.

    A tool pod granted an agent's data builds its collections for that data under the AGENT's L2
    key scope, so the agent's own cache sees the pod's writes and the two share one compare-and-set
    fence. Its own ``{pod_scope}.>`` grant covers none of those keys. Each grant here becomes one
    :attr:`JsCapability.KV_TABLE_SCOPED` resource narrowed to ``{owner_scope}.{table}.>``.

    **The owner is an agent ID, never a scope string**, so the scope is derived here by
    :func:`kv_key_scope_for` -- the function the pod's owner stack keys with -- and no caller can
    point a grant at an infra principal's or another tool pod's keys.

    :param owner_agent_id: the agent whose data is granted
    :ptype owner_agent_id: UUID
    :param table: the one table covered; a single subject token
    :ptype table: str
    :param writable: ``True`` to write that table's keys as well as read them
    :ptype writable: bool
    """

    owner_agent_id: UUID
    table: str
    writable: bool

    def __post_init__(self) -> None:
        """refuse a table that is not one subject token.

        :return: nothing
        :rtype: None
        :raises ValueError: if ``table`` does not match :data:`KV_KEY_SCOPE_GRAMMAR`
        """
        if not KV_KEY_SCOPE_GRAMMAR.match(self.table):
            raise ValueError(
                f"agent table grant table {self.table!r} does not match {KV_KEY_SCOPE_GRAMMAR.pattern}; "
                f"the table is ONE subject token of the granted key prefix, so a dot would split it "
                f"and a wildcard would widen it"
            )

    @property
    def owner_scope(self) -> str:
        """the owning agent's L2 key scope.

        :return: ``kv_key_scope_for(Principal.AGENT_POD, agent_id=owner_agent_id)``
        :rtype: str
        """
        return kv_key_scope_for(Principal.AGENT_POD, agent_id=self.owner_agent_id)


@dataclass(frozen=True, slots=True)
class AgentBucketGrant:
    """one of an AGENT's coordination buckets a tool pod may reach.

    An agent's coordination buckets (its ``agents.coordination_buckets`` column) are composed under
    its own key scope as ``{ns}-{owner_scope}-{suffix}``, and the bucket is their isolation boundary
    -- their keys carry no scope. A tool pod that works on the agent's behalf (a survey collector
    admitting respondents against the agent's quota cells, say) opens the same bucket, so the grant
    is the whole named bucket, through :attr:`JsCapability.KV_BUCKET_KEYS`.

    **The owner is an agent ID and the declared string is a SUFFIX**, never a bucket name: the name
    is composed here by :func:`coordination_bucket_name` over
    ``kv_key_scope_for(Principal.AGENT_POD, agent_id=owner_agent_id)`` -- the composition the owning
    agent's own grant uses -- so no declaration can name the shared collections bucket, the
    checkpoint cache, or any bucket that is not one agent's coordination bucket.

    :param owner_agent_id: the agent whose bucket is granted
    :ptype owner_agent_id: UUID
    :param suffix: the bucket's declared suffix; :data:`COORDINATION_BUCKET_SUFFIX_GRAMMAR`, at most
        :data:`MAX_COORDINATION_BUCKET_SUFFIX_CHARS` characters
    :ptype suffix: str
    :param writable: ``True`` to write the bucket's keys as well as read them
    :ptype writable: bool
    """

    owner_agent_id: UUID
    suffix: str
    writable: bool

    def __post_init__(self) -> None:
        """refuse a suffix no agent could have declared.

        :return: nothing
        :rtype: None
        :raises ValueError: if ``suffix`` is empty, over-long, or outside
            :data:`COORDINATION_BUCKET_SUFFIX_GRAMMAR`
        """
        _validate_coordination_suffix(self.suffix)

    @property
    def owner_scope(self) -> str:
        """the owning agent's L2 key scope.

        :return: ``kv_key_scope_for(Principal.AGENT_POD, agent_id=owner_agent_id)``
        :rtype: str
        """
        return kv_key_scope_for(Principal.AGENT_POD, agent_id=self.owner_agent_id)

    def bucket_name(self, ns: str | None = None) -> str:
        """the full name of the granted bucket.

        :param ns: the subject namespace prefix; the process default when omitted
        :ptype ns: str | None
        :return: ``{ns}-{owner_scope}-{suffix}``
        :rtype: str
        """
        return coordination_bucket_name(self.owner_scope, self.suffix, ns=ns)


@dataclass(frozen=True, slots=True)
class EpochChangeGrant:
    """one tenant's change records a pod may read in ``{ns}-epoch-changes``: its own schema's, or one table's.

    The change log keys every record ``{tenant}.{table}.e`` (:mod:`threetears.core.tenancy`). A pod reads
    the records of its OWN agent schema whole (every table in it is its own), and, for each platform table
    its role already reads, that table's records of its customer and of ``_all``: never a customer's or
    ``_all``'s whole prefix, which would name platform tables the role cannot read. The host derives the
    tables from the same source that grants the role its reads of those tables' rows.

    :param tenant: the tenant token (``threetears.core.tenancy.schema_tenant`` /
        ``value_tenant`` / ``ALL_TENANTS``); one subject token
    :ptype tenant: str
    :param table: the one table covered; ``None`` for every table of the tenant, which only an agent's own
        schema tenant (``s-...``) may be granted
    :ptype table: str | None
    """

    tenant: str
    table: str | None = None

    def __post_init__(self) -> None:
        """refuse a tenant or table that is not one subject token, and a whole prefix that is not a schema's.

        :return: nothing
        :rtype: None
        :raises ValueError: on a malformed token, or ``table=None`` for a tenant that is not a schema
        """
        if not KV_KEY_SCOPE_GRAMMAR.match(self.tenant):
            raise ValueError(f"an epoch change grant's tenant is one subject token; got {self.tenant!r}")
        if self.table is None and not self.tenant.startswith("s-"):
            raise ValueError(
                f"only an agent's own schema tenant is granted whole; {self.tenant!r} is granted table by table, "
                "for the tables the role already reads"
            )
        if self.table is not None and not KV_KEY_SCOPE_GRAMMAR.match(self.table):
            raise ValueError(f"an epoch change grant's table is one subject token; got {self.table!r}")


def _epoch_change_resources(ns: str, grants: Sequence[EpochChangeGrant] | None) -> tuple[JsResource, ...]:
    """the change-log grants of one pod: each tenant's keys it may read, never the whole log.

    ``None`` keeps the pre-tenant grant of the whole log, READ ONLY, for a host that does not yet name its
    pods' tenants (an expand step: a host on this release names them).

    :param ns: the subject namespace prefix
    :ptype ns: str
    :param grants: the pod's tenants and tables, or ``None``
    :ptype grants: Sequence[EpochChangeGrant] | None
    :return: the resources
    :rtype: tuple[JsResource, ...]
    """
    bucket = f"{ns}-epoch-changes"
    if grants is None:
        return (JsResource.kv_bucket_keys(bucket, writable=False),)
    resources: list[JsResource] = []
    for grant in dict.fromkeys(grants):
        if grant.table is None:
            # the agent's own schema: every table in it is its own; reads and named consumers on {tenant}.>
            resources.append(JsResource.kv_owner_keys(bucket, scope=grant.tenant, writable=False))
            continue
        # one table: its newest record by the direct get on {tenant}.{table}.>, and its walk and watch by a
        # named consumer filtered on exactly its key, {tenant}.{table}.e (threetears.core.tenancy.epoch_change_key)
        resources.append(JsResource.kv_table(bucket, scope=grant.tenant, table=grant.table, writable=False))
        resources.append(
            JsResource.stream_consumer(
                kv_stream_name(bucket), filter_subject=f"$KV.{bucket}.{grant.tenant}.{grant.table}.e"
            )
        )
    return tuple(resources)


def kv_bucket_names(permissions: PrincipalPermissions) -> tuple[str, ...]:
    """the KV bucket names one principal declares, in declaration order.

    A derivation, not a second source of truth: the buckets ARE
    :attr:`PrincipalPermissions.js_resources` filtered by kind. Provided because the static-user
    configuration in the hub and several grant-naming checks need the plain name list and would
    otherwise each re-roll the same comprehension.

    :param permissions: the resolved permissions
    :ptype permissions: PrincipalPermissions
    :return: bucket names, prefix included
    :rtype: tuple[str, ...]
    """
    return tuple(r.name for r in permissions.js_resources if r.kind is JsResourceKind.KV_BUCKET)


def inbox_prefix_for(principal: Principal, *, conn_id: str) -> str:
    """the scoped request/reply inbox prefix for one connection.

    Each connection gets ``_INBOX_{principal}_{conn_id}`` instead of the shared global ``_INBOX``,
    so a responder replying via :attr:`PrincipalPermissions.allow_responses` cannot be sniffed by a
    different principal subscribing the global inbox tree. the principal's NATS client must be
    configured with this prefix.

    :param principal: the connection identity class
    :ptype principal: Principal
    :param conn_id: a value unique to this connection (the pod_id for pods; a connection uuid for
        infra principals)
    :ptype conn_id: str
    :return: the scoped inbox prefix
    :rtype: str
    """
    return f"_INBOX_{principal.value}_{_seg(conn_id)}"


def _seg(value: str) -> str:
    """subject-safe a single dynamic segment (mirror :func:`Subjects` sanitization: ``.`` -> ``-``)."""
    return sanitize_subject_segment(value)


#: the set a POD-DERIVED scope may never land on (L2S-08). infra scopes ARE these values, which
#: is why the check lives here and not in ``CollectionRegistry.configure`` -- that call site sees
#: a bare string and cannot tell an infra scope from a pod one, so the same rule applied there
#: would refuse every infra principal at startup.
_BARE_PRINCIPAL_SCOPES: Final[frozenset[str]] = frozenset(p.value for p in Principal)


def _scope_id(value: str | UUID, *, name: str, principal: Principal) -> str:
    """render one pod principal's identifying id into its scope token.

    the token is the id's 32-character UUID hex. a uuid hex is injective (two distinct
    principals can never render one token) and is already inside
    :data:`KV_KEY_SCOPE_GRAMMAR`, which is what makes it usable as an isolation boundary.
    :func:`threetears.nats.subjects.sanitize_subject_segment` is deliberately NOT used: it maps
    ``.`` to ``-`` and is therefore non-injective, so two distinct display names collapse onto
    one token -- two pods sharing one scope is the exact outcome key scoping exists to prevent.

    :param value: the principal's identifying id
    :ptype value: str | UUID
    :param name: parameter name to quote in the failure message
    :ptype name: str
    :param principal: the connection identity class, quoted in the failure message
    :ptype principal: Principal
    :return: 32-character lowercase hex token
    :rtype: str
    :raises ValueError: if value is not a uuid
    """
    if isinstance(value, UUID):
        return value.hex
    try:
        return UUID(str(value)).hex
    except ValueError as exc:
        raise ValueError(
            f"{principal.value} kv key scope requires a uuid {name}, got {value!r}; "
            f"a scope derived from anything non-uuid is not provably collision-free"
        ) from exc


def kv_key_scope_for(
    principal: Principal,
    *,
    agent_id: str | UUID | None = None,
    pod_id: str | UUID | None = None,
) -> str:
    """the L2 key scope one principal's collections write under.

    every key in the shared ``{ns}-collections`` bucket is
    ``{scope}.{table}.{body}``; this function is the ONLY producer of that leading
    segment. it sits beside :func:`inbox_prefix_for` for the same reason that one does: the
    minting side and the connecting side must derive the identical value from the identical
    inputs, and a client keyed on anything else reads and writes keys its own grant does not
    cover.

    **the scope is the sharing boundary, not the connection.** replicas of one principal
    resolve to one scope, or L2 stops being a cross-pod cache; so a per-connection value
    (``conn_id``) is never an input -- every reconnect would orphan the cache.

    per principal:

    - :attr:`Principal.AGENT_POD` -- ``agent_id``, which the identity JWT authenticates as its
      ``sub``. ``pod_id`` is REFUSED here rather than accepted as an alternative: for this
      principal the auth callout derives the pod id from the connect NAME, which is
      attacker-influenced, so a scope built from it is a scope the connecting side chooses.
    - :attr:`Principal.TOOL_POD` -- ``pod_id``, the ``tool_pods.id`` primary key. safe where the
      agent's is not, because ``_resolve_tool_pod`` ignores the connect name and pins
      ``claims.sub`` from the verified key id; configured once per deployment, so replicas share.
    - every infra principal -- the bare :class:`Principal` value. one identity per service, and
      no per-connection id that replicas would share.

    a POD principal with no identifying id RAISES. falling back to the bare enum value would
    land every tool pod that lost its id on one shared scope, which is the failure this
    function exists to make impossible.

    :param principal: the connection identity class
    :ptype principal: Principal
    :param agent_id: the connecting agent's id; required for :attr:`Principal.AGENT_POD` and
        rejected for every other principal
    :ptype agent_id: str | UUID | None
    :param pod_id: the connecting tool pod's ``tool_pods.id``; required for
        :attr:`Principal.TOOL_POD` and rejected for every other principal
    :ptype pod_id: str | UUID | None
    :return: the scope segment, matching :data:`KV_KEY_SCOPE_GRAMMAR`
    :rtype: str
    :raises ValueError: if a pod principal is missing its identifying id, if an id is supplied
        for a principal that does not take it, if an id is not a uuid, or if the rendered scope
        would collide with a bare :class:`Principal` value
    """
    if principal is Principal.AGENT_POD:
        if pod_id is not None:
            raise ValueError(
                "agent_pod kv key scope must be derived from agent_id, never pod_id: the auth "
                "callout derives an agent pod's pod id from the spoofable connect name"
            )
        if agent_id is None:
            raise ValueError("agent_pod kv key scope requires a non-empty agent_id")
        return _pod_scope(principal, _scope_id(agent_id, name="agent_id", principal=principal))
    if principal is Principal.TOOL_POD:
        if agent_id is not None:
            raise ValueError("tool_pod kv key scope must be derived from pod_id, not agent_id")
        if pod_id is None:
            raise ValueError("tool_pod kv key scope requires a non-empty pod_id")
        return _pod_scope(principal, _scope_id(pod_id, name="pod_id", principal=principal))
    if agent_id is not None or pod_id is not None:
        raise ValueError(
            f"{principal.value} kv key scope takes no id: an infra principal has one identity "
            f"per service and its scope IS its principal value"
        )
    return principal.value


#: leads every consumer-service scope. distinct from every :class:`Principal` value by
#: construction, so an operator reading keys in the collections bucket can tell a third-party
#: service's keyspace from any of 3tears' own identities at a glance.
_SERVICE_SCOPE_PREFIX: Final[str] = "svc"


def kv_key_scope_for_service(service: str) -> str:
    """the L2 key scope a third-party consumer service's collections write under.

    :func:`kv_key_scope_for` dispatches on :class:`Principal`, which enumerates 3tears' own
    bus identities -- a consumer service that owns its own NATS account is none of them, and
    adopting a member it is not misleads the operator reading bucket keys (``Principal``'s
    docstring: adopting a member is a grant-surface change). this producer sits outside that
    surface entirely: no resolver answers for a ``svc-`` scope and none has to, because the
    consumer authenticates and grants inside its own account.

    **the scope is the sharing boundary, not the connection.** replicas of one service must
    resolve to one scope or L2 stops being a cross-pod cache, so the deployment-stable service
    name is the only input -- never a connection or pod id.

    the name is validated rather than sanitized: mapping ``.`` to ``-`` (as subject
    sanitization does) is non-injective, and two services collapsing onto one scope is the
    exact outcome key scoping exists to prevent.

    :param service: deployment-stable service name, e.g. ``"scriob"``; must already match
        :data:`KV_KEY_SCOPE_GRAMMAR`
    :ptype service: str
    :return: the scope segment, ``svc-{service}``, matching :data:`KV_KEY_SCOPE_GRAMMAR`
    :rtype: str
    :raises ValueError: if service is empty, if the rendered scope falls outside
        :data:`KV_KEY_SCOPE_GRAMMAR`, or if it would collide with a bare :class:`Principal`
        value
    """
    if not service:
        raise ValueError(
            "consumer service kv key scope requires a non-empty service name; a bare fallback "
            "would land every misconfigured service on one shared scope"
        )
    scope = f"{_SERVICE_SCOPE_PREFIX}-{service}"
    if scope in _BARE_PRINCIPAL_SCOPES:
        raise ValueError(
            f"consumer service kv key scope {scope!r} collides with a bare principal value; "
            f"an infra principal would then share a scope with a consumer service"
        )
    if not KV_KEY_SCOPE_GRAMMAR.match(scope):
        raise ValueError(f"kv key scope {scope!r} does not match {KV_KEY_SCOPE_GRAMMAR.pattern}")
    return scope


def data_versions_bucket_name(ns: str | None = None) -> str:
    """the full name of the data-versions KV bucket, ``{ns}-data-versions``.

    the ONE rendering both halves use: the hub creates and writes the bucket under this name, and
    the pod resolvers below grant it under this name. a grant naming any other spelling is a
    JetStream call that blocks to its deadline rather than a refusal anyone reads.

    :param ns: the subject namespace prefix; the process default when omitted
    :ptype ns: str | None
    :return: the bucket name, prefix included
    :rtype: str
    """
    return f"{ns if ns is not None else _ns()}-{DATA_VERSIONS_BUCKET_SUFFIX}"


def data_version_kv_key(owner_id: str | UUID) -> str:
    """the key one owning principal's data-version entry is stored under.

    the owner's uuid as 32 lowercase hex characters, no dashes (``UUID.hex``): the agent id for
    an agent pod, the ``tool_pods.id`` for a tool pod. uuid7 ids are unique across both, so the
    key needs no principal prefix. ONE subject token by construction, which is what lets
    :attr:`JsCapability.KV_KEY_READ` grant it as a literal: a key with a dot in it would render two
    tokens and the grant would match nothing.

    :param owner_id: the owning principal's id
    :ptype owner_id: str | UUID
    :return: 32-character lowercase hex key
    :rtype: str
    :raises ValueError: if ``owner_id`` is not a uuid
    """
    if isinstance(owner_id, UUID):
        return owner_id.hex
    try:
        parsed = UUID(str(owner_id))
    except ValueError as exc:
        raise ValueError(
            f"data-version kv key requires a uuid owner id, got {owner_id!r}; a key derived from "
            f"anything else is not provably unique to its owner"
        ) from exc
    return parsed.hex


def agent_config_bucket_name(ns: str | None = None) -> str:
    """the full name of the agent-config hot cache, ``{ns}_agent_config``.

    the ONE rendering the hub (which declares and writes the bucket), the agent pod's grant and
    every reader use. The hub's ``agents`` table is the source of an agent's config; this bucket
    is the cache the hub fills from it, and an agent pod only reads its own key.

    :param ns: the subject namespace prefix; the process default when omitted
    :ptype ns: str | None
    :return: the bucket name, prefix included
    :rtype: str
    """
    return f"{ns if ns is not None else _ns()}{_AGENT_CONFIG_BUCKET_SUFFIX}"


def agent_config_kv_key(agent_id: str | UUID) -> str:
    """the key one agent's config is cached under: its canonical hyphenated uuid.

    the hub keys each entry by the agent's uuid in its canonical text form and the pod reads the
    same, so the read grant names exactly this string as its literal final token. canonicalised here so an upper-case or brace-wrapped
    spelling of the same id cannot mint a grant on a key nothing writes.

    :param agent_id: the agent's id
    :ptype agent_id: str | UUID
    :return: the lower-case, hyphenated uuid
    :rtype: str
    :raises ValueError: if ``agent_id`` is not a uuid
    """
    if isinstance(agent_id, UUID):
        return str(agent_id)  # convert at border: the KV key and the grant subject token
    try:
        parsed = UUID(str(agent_id))
    except ValueError as exc:
        raise ValueError(
            f"agent-config kv key requires a uuid agent id, got {agent_id!r}; the hub keys the cache "
            f"by the agent's uuid and a grant on any other string names a key nothing writes"
        ) from exc
    return str(parsed)  # convert at border: the KV key and the grant subject token


def agent_platform_bucket_suffix(agent_id: str | UUID, suffix: str) -> str:
    """the name, WITHOUT the ``{ns}-`` prefix, of one of an agent's platform buckets.

    what a holder hands ``KvCapable.kv_bucket`` (which layers the prefix on) and what the hub
    declares through ``ensure_kv_bucket``: ``{scope}-{suffix}``, where ``scope`` is
    :func:`kv_key_scope_for` on the agent. the grant renders the same bucket through
    :func:`coordination_bucket_name`, so the two cannot name different buckets.

    :param agent_id: the owning agent
    :ptype agent_id: str | UUID
    :param suffix: one of :data:`AGENT_POD_PLATFORM_BUCKET_SUFFIXES`
    :ptype suffix: str
    :return: ``{scope}-{suffix}``
    :rtype: str
    :raises ValueError: if ``suffix`` is not a platform bucket suffix, or ``agent_id`` is not a uuid
    """
    if suffix not in AGENT_POD_PLATFORM_BUCKET_SUFFIXES:
        raise ValueError(
            f"{suffix!r} is not one of the platform's per-agent buckets {AGENT_POD_PLATFORM_BUCKET_SUFFIXES}; "
            f"an agent's own declared buckets are composed with coordination_bucket_name"
        )
    scope = kv_key_scope_for(Principal.AGENT_POD, agent_id=agent_id)
    _validate_coordination_suffix(suffix)
    return f"{scope}-{suffix}"


def _pod_scope(principal: Principal, scope_id: str) -> str:
    """compose and validate one pod principal's scope segment.

    :param principal: the connection identity class (leads the segment, so an operator reading
        a grant can tell which principal a subject belongs to)
    :ptype principal: Principal
    :param scope_id: the principal's uuid-hex identity token
    :ptype scope_id: str
    :return: the scope segment
    :rtype: str
    :raises ValueError: if the segment falls outside :data:`KV_KEY_SCOPE_GRAMMAR` or collides
        with a bare :class:`Principal` value
    """
    scope = f"{principal.value}-{scope_id}"
    if scope in _BARE_PRINCIPAL_SCOPES:
        raise ValueError(
            f"pod-derived kv key scope {scope!r} collides with a bare principal value; "
            f"an infra principal would then share a scope with a pod"
        )
    if not KV_KEY_SCOPE_GRAMMAR.match(scope):
        raise ValueError(f"kv key scope {scope!r} does not match {KV_KEY_SCOPE_GRAMMAR.pattern}")
    return scope


def _ns() -> str:
    """current namespace prefix (the Subjects factory reads the same source)."""
    return get_default_namespace()


def _deadletters(subscribe: Sequence[str], *, inbox: str, ns: str) -> tuple[str, ...]:
    """the dead-letter subjects of one principal's own subscriptions, and no others.

    ``NatsClient.subscribe`` and ``subscribe_typed`` both default ``deadletter_on_failure=True``:
    a callback that raises -- and, on the typed path, a payload that fails validation -- is
    republished to ``{ns}.deadletter.{subscription subject}``, the subject the subscription was
    made on (``NatsClient._deadletter``), wildcards and all. A principal can only hold the
    subscriptions its subscribe list grants, so the dead-letter of each one is everything its code
    can need. The inbox is left out: the subscriptions under it (the credential renewal and refusal
    doors) turn dead-lettering off, and every other inbox receiver is a raw nats-py subscription.

    Derived rather than listed so the two lists cannot drift. Each principal used to hold the whole
    ``{ns}.deadletter.>`` subtree, which let it publish a forged dead-letter for any subscription on
    the bus; ``tests/enforcement/test_subject_grants_match_the_code.py`` holds it to this.

    :param subscribe: the principal's subscribe allow-list
    :ptype subscribe: Sequence[str]
    :param inbox: the principal's scoped inbox prefix
    :ptype inbox: str
    :param ns: the subject namespace prefix
    :ptype ns: str
    A subject kept on subscribe only for an older release, which nothing publishes any more (the
    acl invalidation subjects), gets no dead-letter: there is no message to fail, and its
    dead-letter would be a publish grant on a retired subject.

    :return: one dead-letter subject per live subscribed subject, in subscribe order
    :rtype: tuple[str, ...]
    """
    retired = retired_subscriptions(ns)
    return tuple(
        str(Subjects.deadletter(subject, namespace=ns))
        for subject in subscribe
        if not subject.startswith(f"{inbox}.") and subject not in retired
    )


def retired_subscriptions(ns: str | None = None) -> frozenset[str]:
    """the subjects still granted on subscribe for an older release that nothing publishes any more.

    The one list: the dead-letter derivation and the grants gate both read it. The acl invalidation
    subjects go at the contract step, once no SDK pod older than 0.66.0 runs, and with them this list.

    :param ns: the subject namespace prefix; the process default when omitted
    :ptype ns: str | None
    :return: the acl invalidation subjects, under that namespace
    :rtype: frozenset[str]
    """
    return frozenset(str(Subjects.acl_invalidate(kind, namespace=ns)) for kind in ("membership", "assignment", "role"))


def build_permissions(
    principal: Principal,
    *,
    agent_id: str | None = None,
    pod_id: str | None = None,
    conn_id: str | None = None,
    tool_namespaces: Sequence[str] | None = None,
    coordination_buckets: Sequence[str] | None = None,
    agent_table_grants: Sequence[AgentTableGrant] | None = None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None = None,
    object_store: bool = False,
    delta_files: bool = False,
    epoch_change_grants: Sequence[EpochChangeGrant] | None = None,
    tool_pod_event_grants: Sequence[str | UUID] | None = None,
    ns: str | None = None,
) -> PrincipalPermissions:
    """resolve the concrete allow-list for one connecting principal.

    Pod principals (:attr:`Principal.AGENT_POD`, :attr:`Principal.TOOL_POD`) require their own
    ``pod_id`` (and ``agent_id`` for the agent) so identity-bound subjects are scoped to THEM. infra
    principals use wildcards for the dynamic peer segments (any pod / any correlation id). ``conn_id``
    defaults to ``pod_id`` for pods and must be supplied for infra principals.

    :param principal: the connection identity class
    :ptype principal: Principal
    :param agent_id: the connecting agent's id (required for :attr:`Principal.AGENT_POD`)
    :ptype agent_id: str | None
    :param pod_id: the connecting pod's id (required for pod principals)
    :ptype pod_id: str | None
    :param conn_id: a connection-unique id for the scoped inbox; defaults to ``pod_id``
    :ptype conn_id: str | None
    :param tool_namespaces: the tool-name NODES this pod OWNS -- resolved by the host from
        its own ownership graph, the same answer
        ``RegistrationHandler._authenticate_and_filter`` filters its manifest against. NODES,
        never registered tool namespace names: each entry is rooted through
        :meth:`threetears.nats.Subjects.tool_provider_node` and becomes one EXACT per-node
        subject grant, so registration filtering and subject permissions read from one source of
        truth. omitting it grants none of them (a pod that serves no human-in-the-loop session
        needs none).
    :ptype tool_namespaces: Sequence[str] | None
    :param coordination_buckets: KV bucket SUFFIXES this agent declares for its own
        coordination primitives -- the ``coordination_buckets`` column on its ``agents``
        row, resolved by the auth callout exactly as ``tool_namespaces`` is. Each becomes
        one grant composed under the agent's OWN key scope, so a declared string can never
        name a bucket outside that agent's space; see :func:`_coordination_resources`.
        Read by :attr:`Principal.AGENT_POD` alone and ignored for every other principal.
        Omitting it grants none of them, which is what every pre-existing caller does and
        therefore what every pre-existing caller still gets.
    :ptype coordination_buckets: Sequence[str] | None
    :param agent_table_grants: the tables of AGENTS' data this tool pod was granted -- the
        operator's declaration on its registry row, resolved by the auth callout exactly as
        ``tool_namespaces`` is. Each becomes one grant on the shared collections bucket narrowed
        to ``{owner_scope}.{table}.>``, writable only for a write grant; see
        :func:`_agent_table_resources`. Read by :attr:`Principal.TOOL_POD` alone and ignored for
        every other principal. Omitting it grants none.
    :ptype agent_table_grants: Sequence[AgentTableGrant] | None
    :param agent_bucket_grants: the AGENTS' coordination buckets this tool pod was granted -- the
        ``buckets`` of the same operator declaration. Each becomes one grant on exactly the bucket
        ``{ns}-{owner_scope}-{suffix}``, writable only for a write grant; see
        :func:`_agent_bucket_resources`. Read by :attr:`Principal.TOOL_POD` alone and ignored for
        every other principal. Omitting it grants none.
    :ptype agent_bucket_grants: Sequence[AgentBucketGrant] | None
    :param object_store: this tool pod has opted in to an Object Store of its own -- the operator's
        record on its registry row, resolved by the auth callout. Grants the pod's Object Store, its
        pointer bucket and the two hub requests that declare and retire them. Only a
        :attr:`Principal.TOOL_POD` may hold it.
    :ptype object_store: bool
    :param delta_files: this tool pod has opted in to asking and serving delta-file recreates -- the operator's record
        on its registry row (``aibots tool-pod set-delta-files``), resolved by the auth callout. Grants the
        :data:`DELTA_FILES_FORWARD_FAMILY` forward family on publish and subscribe, in this namespace, with only the
        key wildcarded. Only a :attr:`Principal.TOOL_POD` may hold it.
    :ptype delta_files: bool
    :param epoch_change_grants: the tenants (and, for a platform table, the tables) of the epoch change log
        an agent or tool pod may read (:class:`EpochChangeGrant`): its own schema whole, and each platform
        table it already reads for its customer and for ``_all``. ``None`` keeps the whole log readable, for a
        host that does not yet name them. Ignored for every other principal: the platform services read
        every tenant
    :ptype epoch_change_grants: Sequence[EpochChangeGrant] | None
    :param tool_pod_event_grants: the ``tool_pods.id`` of each tool pod whose own events this agent reads -- the
        operator's declaration on the agent's registry row, resolved by the auth callout exactly as
        ``coordination_buckets`` is, and never derived from anything a pod sends. Each becomes one
        :attr:`JsCapability.STREAM_CONSUMER` record on the ``{ns}-tool-events`` stream, filtered to
        ``{ns}.tools.events.{pod}.*``; see :func:`_tool_pod_event_resources`. Only a :attr:`Principal.AGENT_POD`
        may hold it. Omitting it grants none, which is what every pre-existing caller gets
    :ptype tool_pod_event_grants: Sequence[str | UUID] | None
    :param ns: the subject namespace every subject, bucket and stream of the grant is built in. Given, it is the
        only namespace read: the process default (:func:`threetears.nats.subjects.get_default_namespace`) is never
        consulted, so a caller that derives grants for a namespace it names (the hub's worker process) gets a pure
        function of its arguments. Omitted, the process default, as before
    :ptype ns: str | None
    :return: the resolved permissions
    :rtype: PrincipalPermissions
    :raises ValueError: when ``object_store``, ``delta_files`` or ``tool_pod_event_grants`` is asked for another
        principal, when a required id for the principal is missing, when a declared
        coordination bucket suffix is malformed or the declaration exceeds
        :data:`MAX_COORDINATION_BUCKETS`, when one agent table or one agent bucket is granted
        twice, or when a granted tool pod id is not a uuid
    """
    if object_store and principal is not Principal.TOOL_POD:
        raise ValueError(f"only a tool pod may hold an Object Store of its own, not a {principal.value}")
    if delta_files and principal is not Principal.TOOL_POD:
        raise ValueError(f"only a tool pod may ask and serve delta-file recreates, not a {principal.value}")
    if tool_pod_event_grants and principal is not Principal.AGENT_POD:
        raise ValueError(f"only an agent pod may be granted a tool pod's events, not a {principal.value}")
    namespace = ns if ns is not None else _ns()
    permissions = _RESOLVERS[principal](
        agent_id=agent_id,
        pod_id=pod_id,
        conn_id=conn_id,
        tool_namespaces=tool_namespaces,
        coordination_buckets=coordination_buckets,
        agent_table_grants=agent_table_grants,
        agent_bucket_grants=agent_bucket_grants,
        ns=namespace,
    )
    if object_store:
        permissions = _with_object_store(
            permissions, pod_id=_require(pod_id, name="pod_id", principal=principal), ns=namespace
        )
    if delta_files:
        permissions = _with_delta_file_recreates(permissions, ns=namespace)
    if epoch_change_grants is not None and principal in (Principal.AGENT_POD, Principal.TOOL_POD):
        permissions = _with_epoch_change_grants(permissions, epoch_change_grants, ns=namespace)
    if tool_pod_event_grants:
        permissions = dataclasses.replace(
            permissions,
            # LAST, so a reader sees the agent's fixed grants and its declared ones before these
            js_resources=(
                *permissions.js_resources,
                *_tool_pod_event_resources(
                    _require(agent_id, name="agent_id", principal=principal), tool_pod_event_grants, ns=namespace
                ),
            ),
        )
    return permissions


def _tool_pod_event_resources(agent_id: str, grants: Sequence[str | UUID], *, ns: str) -> tuple[JsResource, ...]:
    """one consumer grant on the tool-events stream per tool pod whose events an agent was granted.

    Each filter is the pod's own subtree, ``{ns}.tools.events.{pod}.*``, built by the same builder as the pod's
    publish grant, so the two cannot name different subtrees. The pod id is canonicalised there; one that is not
    a uuid is refused rather than rendered, because a token rendered from anything else -- a ``*`` above all --
    would read every pod's events.

    Each grant also pins the consumer's NAME to :func:`~threetears.nats.tool_events.tool_events_consumer_name` of
    the AUTHENTICATED agent and the pod. A durable consumer is what lets an agent catch up, and its name is
    predictable; a create on an existing name updates that consumer, filter and delivery subject included, so a
    grant open to any name would let one agent re-create another's durable and take its events.

    :param agent_id: the authenticated agent's id
    :ptype agent_id: str
    :param grants: the granted pods' ``tool_pods.id``
    :ptype grants: Sequence[str | UUID]
    :param ns: the subject namespace the stream and each filter are built in
    :ptype ns: str
    :return: one :attr:`JsCapability.STREAM_CONSUMER` record per distinct pod, in declaration order
    :rtype: tuple[JsResource, ...]
    :raises ValueError: if a granted id is not a uuid
    """
    stream = tool_events_stream_name(namespace=ns)
    pinned: dict[str, str] = {}
    for pod in grants:
        try:
            pinned[str(Subjects.tool_pod_events_pod_wildcard(pod, namespace=ns))] = tool_events_consumer_name(
                agent_id, pod
            )
        except ValueError as exc:
            raise ValueError(
                f"a tool pod's events are granted by its tool_pods.id, a uuid; got {pod!r}. a token rendered from "
                f"anything else is not provably one pod's"
            ) from exc
    return tuple(
        JsResource.stream_consumer(stream, filter_subject=filter_subject, consumer_name=consumer_name)
        for filter_subject, consumer_name in pinned.items()
    )


def _with_epoch_change_grants(
    permissions: PrincipalPermissions, grants: Sequence[EpochChangeGrant], *, ns: str
) -> PrincipalPermissions:
    """``permissions`` with its whole-log read of the epoch change log replaced by its tenants' keys.

    :param permissions: a pod's resolved permissions
    :ptype permissions: PrincipalPermissions
    :param grants: the pod's tenants and tables
    :ptype grants: Sequence[EpochChangeGrant]
    :param ns: the subject namespace prefix
    :ptype ns: str
    :return: the permissions
    :rtype: PrincipalPermissions
    """
    bucket = f"{ns}-epoch-changes"
    kept = tuple(resource for resource in permissions.js_resources if resource.name != bucket)
    return dataclasses.replace(permissions, js_resources=(*kept, *_epoch_change_resources(ns, grants)))


def _with_object_store(permissions: PrincipalPermissions, *, pod_id: str, ns: str) -> PrincipalPermissions:
    """a tool pod's permissions with its own Object Store, pointer bucket and their two hub requests.

    The buckets are composed under the pod's own scope, so every replica of the pod shares them and
    no other pod can name them. The hub declares both when the pod asks; a grant on a bucket not yet
    declared reaches nothing. The requests name no bucket: the hub composes it from the VERIFIED
    forwarded token, so they buy reach and never authority.

    :param permissions: the pod's resolved permissions
    :ptype permissions: PrincipalPermissions
    :param pod_id: the pod's id
    :ptype pod_id: str
    :param ns: the subject namespace prefix
    :ptype ns: str
    :return: the permissions with the Object Store added
    :rtype: PrincipalPermissions
    """
    return dataclasses.replace(
        permissions,
        publish=(
            *permissions.publish,
            str(Subjects.hub_object_store_declare(namespace=ns)),
            str(Subjects.hub_object_store_retire(namespace=ns)),
        ),
        js_resources=(
            *permissions.js_resources,
            JsResource.object_store(tool_pod_object_store_name(pod_id, ns=ns), writable=True),
            JsResource.kv_bucket_keys(tool_pod_pointers_bucket_name(pod_id, ns=ns), writable=True),
        ),
    )


def _with_delta_file_recreates(permissions: PrincipalPermissions, *, ns: str) -> PrincipalPermissions:
    """a tool pod's permissions with the :data:`DELTA_FILES_FORWARD_FAMILY` forward family, both halves.

    Every replica of the pod is both sides of the recreate door (decision 29): the lease holder serves the family
    (``serve_owner`` subscribes it in a queue group and answers on the asker's inbox under the pod's existing
    ``allow_responses``), and a copy that finds a delta file missing or unreadable asks it (``forward`` publishes to it).
    The grant is the family's exact token with only the key wildcarded (:meth:`Subjects.forward_scoped_wildcard`)
    inside this namespace: no unscoped forward key and no other family.

    :param permissions: the tool pod's resolved permissions
    :ptype permissions: PrincipalPermissions
    :param ns: the subject namespace prefix
    :ptype ns: str
    :return: the permissions with the delta-files forward family on publish and subscribe
    :rtype: PrincipalPermissions
    """
    family = str(Subjects.forward_scoped_wildcard(DELTA_FILES_FORWARD_FAMILY, namespace=ns))
    return dataclasses.replace(
        permissions,
        publish=(*permissions.publish, family),
        subscribe=(*permissions.subscribe, family),
        # the writer confirms a load's intent record once the loading writer is gone, read off that writer's beat in
        # the platform's ``leases`` bucket (``threetears.core.collections.lost_writes.WriterBeats``): a read of the
        # beat keys alone, never a write, never another key of the bucket
        js_resources=(
            *permissions.js_resources,
            JsResource.kv_owner_keys(f"{ns}-leases", scope=WRITER_BEAT_KEY_SCOPE, writable=False),
        ),
    )


def _require(value: str | None, *, name: str, principal: Principal) -> str:
    """fail closed when a permission resolver is missing an id it must scope on."""
    if not value:
        raise ValueError(f"{principal.value} permissions require a non-empty {name}")
    return value


def _coordination_resources(
    ns: str,
    scope: str,
    coordination_buckets: Sequence[str] | None,
) -> tuple[JsResource, ...]:
    """the KV grants for one agent's OWN declared coordination buckets.

    **The declared string is a SUFFIX and never a bucket name, and that is the whole
    security property.** Every grant is composed as ``{ns}-{scope}-{suffix}``, where
    ``scope`` is :func:`kv_key_scope_for` on the AUTHENTICATED agent id -- an id the auth
    callout pins from the verified token's ``sub``, never from the spoofable connect name.
    The prefix is therefore not an input, so no declaration can name a bucket outside the
    declaring agent's own space: an agent that asks for ``collections`` is granted its own
    ``{ns}-agent_pod-<hex>-collections`` and comes no closer to the shared bucket every
    principal writes its L2 into. That makes the declaration itself non-sensitive, which is
    what lets it come from an agent's own manifest at all.

    **Unscoped WITHIN the bucket, deliberately.** The bucket is the isolation boundary, so
    its keys need no scope segment -- and must not have one, because 3tears's own
    coordination primitives (:class:`~threetears.core.coordination.ReplayGuard`,
    :class:`~threetears.core.coordination.DistributedCounter`, the idempotency and ticket
    stores) each hash their own keys with no scope prefix. A scoped grant here would emit
    ``$KV.{bucket}.{scope}.>``, match none of their keys, and deny every call as a
    ten-second deadline that reads as an unreachable broker.

    **Never a stream-management verb.** ``STREAM.CREATE`` and ``STREAM.UPDATE`` carry
    ``sources`` and ``republish`` in the request body, so a pod holding either against a
    bucket of its own could copy any stream on the bus into it and read the copy. The hub
    creates each declared bucket (at agent create, when the declaration changes, and at the
    agent's handshake); the pod binds it and holds :attr:`JsCapability.KV_BUCKET_KEYS`, which
    carries the bind, key reads and writes and named key consumers, and no stream verb.

    :param ns: the subject namespace prefix
    :ptype ns: str
    :param scope: this agent's own key scope, from :func:`kv_key_scope_for`
    :ptype scope: str
    :param coordination_buckets: the bucket suffixes this agent declares, or ``None``
    :ptype coordination_buckets: Sequence[str] | None
    :return: one writable KV resource per declared suffix, in declaration order
    :rtype: tuple[JsResource, ...]
    :raises ValueError: if more than :data:`MAX_COORDINATION_BUCKETS` are declared, or if
        any suffix is empty, over-long, or outside
        :data:`COORDINATION_BUCKET_SUFFIX_GRAMMAR`
    """
    declared = tuple(coordination_buckets or ())
    if len(declared) > MAX_COORDINATION_BUCKETS:
        raise ValueError(
            f"an agent declared {len(declared)} coordination buckets, over the "
            f"{MAX_COORDINATION_BUCKETS} cap; each one materialises a JetStream stream"
        )
    # REFUSE rather than skip: ``coordination_bucket_name`` raises on a bad suffix. a dropped
    # entry leaves the pod opening a bucket it was never granted, and an ungranted KV call does
    # not raise -- it blocks to its deadline and reports an unreachable broker, which is the
    # failure this file's own comments repeatedly describe as the kind that costs a day.
    return tuple(
        JsResource.kv_bucket_keys(coordination_bucket_name(scope, suffix, ns=ns), writable=True) for suffix in declared
    )


def _validate_coordination_suffix(suffix: str) -> None:
    """refuse a coordination bucket suffix that would not compose one addressable bucket.

    :param suffix: the declared suffix
    :ptype suffix: str
    :return: nothing
    :rtype: None
    :raises ValueError: if the suffix is empty, longer than
        :data:`MAX_COORDINATION_BUCKET_SUFFIX_CHARS`, or outside
        :data:`COORDINATION_BUCKET_SUFFIX_GRAMMAR`
    """
    if not suffix or len(suffix) > MAX_COORDINATION_BUCKET_SUFFIX_CHARS:
        raise ValueError(
            f"coordination bucket suffix {suffix!r} must be 1 to {MAX_COORDINATION_BUCKET_SUFFIX_CHARS} characters"
        )
    if not COORDINATION_BUCKET_SUFFIX_GRAMMAR.match(suffix):
        raise ValueError(
            f"coordination bucket suffix {suffix!r} does not match "
            f"{COORDINATION_BUCKET_SUFFIX_GRAMMAR.pattern}; a KV bucket is backed by the "
            f"stream KV_<bucket>, and a stream name is one subject token"
        )


def coordination_bucket_name(scope: str, suffix: str, *, ns: str | None = None) -> str:
    """the full name of one principal's coordination bucket, ``{ns}-{scope}-{suffix}``.

    The ONE composition: the owning agent's grant, a tool pod's grant on that agent's bucket, and
    any host that opens the bucket all derive the name here, so the grant and the open can never
    name two different buckets -- a mismatch is an ungranted JetStream call, which blocks to its
    deadline rather than raising. A host that opens through ``KvCapable.kv_bucket`` passes the name
    WITHOUT the ``{ns}-`` prefix (the client layers it on), i.e. ``{scope}-{suffix}``.

    :param scope: the owning principal's key scope, from :func:`kv_key_scope_for`
    :ptype scope: str
    :param suffix: the declared bucket suffix
    :ptype suffix: str
    :param ns: the subject namespace prefix; the process default when omitted
    :ptype ns: str | None
    :return: the bucket name, prefix included
    :rtype: str
    :raises ValueError: if ``suffix`` is empty, over-long, or outside
        :data:`COORDINATION_BUCKET_SUFFIX_GRAMMAR`
    """
    _validate_coordination_suffix(suffix)
    return f"{ns if ns is not None else _ns()}-{scope}-{suffix}"


def kv_stream_name(bucket: str) -> str:
    """the JetStream stream backing a KV bucket, ``KV_{bucket}``.

    The ONE composition, beside the bucket-name composers, so code that addresses a bucket's stream
    (a stream-info read, a purge, a withdraw, a grant on the stream's API subjects) names the stream
    the bucket really is instead of spelling the prefix by hand.

    :param bucket: the fully-qualified bucket name, namespace prefix included (as
        :func:`coordination_bucket_name` and :func:`tool_pod_pointers_bucket_name` return it)
    :ptype bucket: str
    :return: the stream's name
    :rtype: str
    """
    return f"{KV_STREAM_PREFIX}{bucket}"


def tool_pod_object_store_name(pod_id: str | UUID, *, ns: str | None = None) -> str:
    """the full name of a tool pod's own Object Store bucket, ``{ns}-{pod scope}-objects``.

    One composition for the pod's grant, the hub's declaration and the pod's bind, so the three can
    never name different buckets.

    :param pod_id: the tool pod's id (``tool_pods.id``)
    :ptype pod_id: str | UUID
    :param ns: the subject namespace; the default namespace when ``None``
    :ptype ns: str | None
    :return: the bucket name
    :rtype: str
    """
    scope = kv_key_scope_for(Principal.TOOL_POD, pod_id=pod_id)
    return coordination_bucket_name(scope, TOOL_POD_OBJECTS_BUCKET_SUFFIX, ns=ns)


def tool_pod_pointers_bucket_name(pod_id: str | UUID, *, ns: str | None = None) -> str:
    """the full name of a tool pod's own pointer KV bucket, ``{ns}-{pod scope}-pointers``.

    :param pod_id: the tool pod's id (``tool_pods.id``)
    :ptype pod_id: str | UUID
    :param ns: the subject namespace; the default namespace when ``None``
    :ptype ns: str | None
    :return: the bucket name
    :rtype: str
    """
    scope = kv_key_scope_for(Principal.TOOL_POD, pod_id=pod_id)
    return coordination_bucket_name(scope, TOOL_POD_POINTERS_BUCKET_SUFFIX, ns=ns)


def _agent_bucket_resources(
    ns: str,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
) -> tuple[JsResource, ...]:
    """the grants for the agents' coordination buckets one tool pod was granted.

    One :attr:`JsCapability.KV_BUCKET_KEYS` resource per grant, on exactly the bucket
    :func:`coordination_bucket_name` composes for the owner -- never a pattern over the owner's
    buckets, never a stream-admin verb, and a consumer only by name with its filter inside the
    bucket. Writable only for a write grant.

    **The retired shared checkpoint bucket is never reachable this way, by construction.**
    ``{ns}-checkpoints`` was one bucket keyed ``[<customer>/]<thread>[.<ns>]`` with no owner token,
    and no pod is granted it at all. A declared suffix of ``checkpoints`` names the owner's own
    coordination bucket ``{ns}-{owner_scope}-checkpoints``, never that bucket.

    :param ns: the subject namespace prefix
    :ptype ns: str
    :param agent_bucket_grants: the granted buckets, or ``None``
    :ptype agent_bucket_grants: Sequence[AgentBucketGrant] | None
    :return: one resource per grant, in grant order
    :rtype: tuple[JsResource, ...]
    :raises ValueError: if one owner's bucket is granted more than once -- a read and a write for
        one bucket are two answers to one question, and whichever came first must not silently win
    """
    grants = tuple(agent_bucket_grants or ())
    seen: set[tuple[UUID, str]] = set()
    for grant in grants:
        key = (grant.owner_agent_id, grant.suffix)
        if key in seen:
            raise ValueError(
                f"agent {grant.owner_agent_id} coordination bucket {grant.suffix!r} is granted more than "
                f"once; one bucket takes one grant carrying one access"
            )
        seen.add(key)
    return tuple(JsResource.kv_bucket_keys(g.bucket_name(ns), writable=g.writable) for g in grants)


def _agent_table_resources(
    ns: str,
    agent_table_grants: Sequence[AgentTableGrant] | None,
) -> tuple[JsResource, ...]:
    """the collections-bucket grants for the agents' tables one tool pod was granted.

    One :attr:`JsCapability.KV_TABLE_SCOPED` resource per grant, narrowed to
    ``{owner_scope}.{table}.>``: never the owner's whole scope, because that scope also keys the
    agent's conversations and memory, and never the bucket. Writable only for a write grant, so a
    read grant mints the direct read and no ``$KV.`` publish.

    :param ns: the subject namespace prefix
    :ptype ns: str
    :param agent_table_grants: the granted tables, or ``None``
    :ptype agent_table_grants: Sequence[AgentTableGrant] | None
    :return: one resource per grant, in grant order
    :rtype: tuple[JsResource, ...]
    :raises ValueError: if one owner's table is granted more than once -- a read and a write for
        one table are two answers to one question, and whichever came first must not silently win
    """
    grants = tuple(agent_table_grants or ())
    seen: set[tuple[UUID, str]] = set()
    for grant in grants:
        key = (grant.owner_agent_id, grant.table)
        if key in seen:
            raise ValueError(
                f"agent {grant.owner_agent_id} table {grant.table!r} is granted more than once; one "
                f"table takes one grant carrying one access"
            )
        seen.add(key)
    return tuple(
        JsResource.kv_table(f"{ns}-collections", scope=g.owner_scope, table=g.table, writable=g.writable)
        for g in grants
    )


def _agent_pod(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    a = _require(agent_id, name="agent_id", principal=Principal.AGENT_POD)
    p = _require(pod_id, name="pod_id", principal=Principal.AGENT_POD)
    inbox = inbox_prefix_for(Principal.AGENT_POD, conn_id=conn_id or p)
    # derived from the AUTHENTICATED agent id, never the spoofable connect-name pod id --
    # ``kv_key_scope_for`` refuses ``pod_id`` for this principal for exactly that reason.
    scope = kv_key_scope_for(Principal.AGENT_POD, agent_id=a)
    publish = (
        str(Subjects.agent_register(namespace=ns)),
        str(Subjects.agent_deregister(namespace=ns)),
        str(Subjects.agent_heartbeat(a, p, namespace=ns)),  # own authed agent + own pod only
        str(Subjects.hub_handshake(namespace=ns)),
        str(Subjects.hub_secrets_request(namespace=ns)),
        str(Subjects.hub_object_commit(namespace=ns)),  # Path-2: catalogs a produced object under its own tenant
        str(Subjects.hub_object_resolve(namespace=ns)),  # Path-2: resolves an object id it owns to its stored key
        # HITL: on a requires_confirmation tool pause the agent records a pending-approval marker
        # with the hub (forwarding its own identity token; the hub verifies + tenant-scopes).
        str(Subjects.hub_approval_record(namespace=ns)),
        # memory bootstrap: the agent asks the hub to materialize the ``memory`` namespace row
        # for its OWN (agent, customer) pair. Granted here rather than left to the L3 write rail
        # because no agent process writes the hub's ``namespaces`` table any more -- the hub verifies
        # the forwarded identity token and refuses a request naming a pair that is not the token's.
        str(Subjects.hub_memory_namespace_ensure(namespace=ns)),
        # person erasure: the agent asks the hub to anonymize the audit rows IT published about the
        # people it names. Same forwarded-token auth: the hub derives the agent from the verified
        # token and touches only rows whose agent is that caller, so this subject buys no reach into
        # another agent's audit trail.
        str(Subjects.hub_audit_anonymize(namespace=ns)),
        # engagement selection, READ ONLY: the runtime resolves the conversation channel's default
        # engagement at the tool-call stamp seam. Without this the publish is refused at the
        # connection, the resolve soft-fails to "unbound", and a scan that should have authorized
        # against an explicitly-selected engagement is refused for a missing engagement that was in
        # fact configured. The matching ``.set`` / ``.clear`` write rail is NOT granted: binding a
        # channel to an engagement is an OPERATOR action and rides the hub's authenticated admin
        # HTTP surface, so no responder subscribes to those subjects and an agent has no business
        # writing the binding it reads.
        str(Subjects.hub_channel_engagement_default_resolve(namespace=ns)),
        str(Subjects.hub_jwks(namespace=ns)),
        str(Subjects.gateway_completion(namespace=ns)),
        str(Subjects.gateway_embedding(namespace=ns)),
        str(Subjects.tools_discover(namespace=ns)),
        str(Subjects.tools_call(namespace=ns)),
        # in-process tool serving: an agent runs context-bound tools on ITS OWN ``AGENT_POD``
        # connection rather than as separate Tool Pods -- the devx ``DevInProcessStrategy`` standard
        # builtins, AND (in production) the ``ProdExternalPodsStrategy`` workspace + ``knowledge_drafts``
        # tools. so it must publish the registration + heartbeat subjects a tool pod publishes. the
        # heartbeat is scoped to the AUTHENTICATED ``agent_id`` subtree (``tools.heartbeat.{a}.>``),
        # NOT the spoofable connect-name pod id: the in-process server runs under the
        # ``{agent_id}.{instance}`` composite pod-id (``Subjects.agent_inprocess_pod_id``) so a tenant
        # can never publish a heartbeat under a peer agent's identity. EXTERNAL user-tool pods are a
        # separate ``TOOL_POD`` principal carrying single-token grants under their own ``_tool_pod`` JWT.
        str(Subjects.tools_register(namespace=ns)),
        str(
            Subjects.tools_heartbeat_agent_subtree(a, namespace=ns)
        ),  # heartbeats only under its own authed agent subtree
        # STANDING result grant for the tools this agent serves IN-PROCESS. A tool that outlives one
        # connection lifetime cannot answer on the reply inbox at all: ``allow_responses`` belongs to
        # the connection that RECEIVED the call, and re-auth is a reconnect, so the right to answer is
        # destroyed by the very act of staying authenticated. This grant is derived from the
        # AUTHENTICATED ``agent_id``, so every refresh re-mints it identically and a reconnect stops
        # being an event the call has to survive. Scoped to this agent's own subtree for the same
        # reason ``tools.internal.{a}.>`` is: the in-process pod-id is the ``{agent_id}.{instance}``
        # composite, and no agent may deliver a result under a peer's identity.
        str(Subjects.tools_result_agent_subtree(a, namespace=ns)),
        # the in-process tool server's updates (progress and log entries) for a call that asked for them: core
        # publishes under the AUTHENTICATED agent's own subtree, for the reason its results are, and only the
        # registry reads them
        str(Subjects.tools_progress_agent_subtree(a, namespace=ns)),
        # the in-process tool server emits the baseline ``tool.call`` audit envelope on every
        # dispatch (mirrors ``_tool_pod``); audit non-repudiation is required, so the grant is
        # mandatory -- without it an agent-served tool call's actor/audit row is silently dropped.
        str(Subjects.audit_event("tool.call", namespace=ns)),
        str(Subjects.knowledge_draft(namespace=ns)),
        str(Subjects.workspaces_create(namespace=ns)),
        str(Subjects.namespace_discover(namespace=ns)),
        str(Subjects.l3_query(namespace=ns)),
        str(Subjects.l3_batch(namespace=ns)),
        str(Subjects.l3_truncate(namespace=ns)),
        str(Subjects.l3_load_files(namespace=ns)),
        str(Subjects.l3_load_lane_files(namespace=ns)),
        str(Subjects.l3_noted_keys(namespace=ns)),
        f"{ns}.l3.tx.*",  # mirrors Subjects.l3_tx(op) over all its ops
        f"{ns}.channels.deliver.*",  # publishes finished answers (any inbound channel type)
        f"{ns}.hub.stream.{_seg(a)}.*",  # streams tokens for its own (per-request) correlation ids under its own authed agent id
        f"{ns}.agents.complete.*",  # resilience-task-07: per-turn completion signal the router awaits to ack the durable turn (keyed by correlation id)
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    subscribe = (
        f"{inbox}.>",  # scoped reply inbox
        str(Subjects.agent_internal(a, p, namespace=ns)),  # own agent + own pod only
        str(Subjects.agent_reregister_request(a, p, namespace=ns)),  # own authed agent + own pod only
        # in-process tool serving: receive the registry's proxied calls + reachability probe for its
        # OWN in-process tool server. scoped to the AUTHENTICATED ``agent_id`` subtree
        # (``tools.internal.{a}.>`` / ``tools.probe.{a}.>``), NOT the spoofable connect-name pod id:
        # the server subscribes ``tools.{internal,probe}.{a}.{instance}`` under the
        # ``{agent_id}.{instance}`` composite pod-id, so a tenant can NEVER be granted a subject under
        # a peer agent's identity and thus can never wiretap another agent's proxied in-process tool
        # calls. the ``{instance}`` tail keeps replicas of the same agent independently routable.
        str(Subjects.tools_internal_agent_subtree(a, namespace=ns)),  # proxied calls to its own in-process tools
        str(Subjects.tools_probe_agent_subtree(a, namespace=ns)),  # the registry's reachability probe for its own pods
        # a call this agent makes through the registry with updates asked for: the registry relays the tool's
        # progress and log entries here, on the agent's OWN subtree, named with the AUTHENTICATED agent id (never the
        # connect-name pod id), and refuses a caller-supplied subject that names anyone else
        str(Subjects.tools_updates_caller_subtree(a, namespace=ns)),
        # nothing publishes the acl invalidation subjects any more (epoch-task-06 contract: the access
        # tables' row broadcasts and write generations are the only invalidation). Still granted to an
        # agent pod, and to nobody else, for one reason: an SDK pod a release back still subscribes at
        # start, and a refused subscribe is logged at ERROR on every connect. Remove these three once
        # no agent pod older than the contract release runs; nothing is lost when they go.
        str(Subjects.acl_invalidate("membership", namespace=ns)),
        str(Subjects.acl_invalidate("assignment", namespace=ns)),
        str(Subjects.acl_invalidate("role", namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,
        f"{ns}.gateway.stream.{_seg(a)}.*",  # token stream for its own in-flight requests under its own authed agent id
        # NO ``mcp.rbac.epoch``. Its one subscriber is ``threetears.mcp``'s ``LocalGrantAuthorizer``,
        # which the hub constructs and no agent pod does: the SDK has never imported
        # ``threetears.mcp`` or ``threetears.epoch``, so no release of an agent ever subscribed it.
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,  # replies to the hub's route request
        inbox_prefix=inbox,
        # EVERY BUCKET AND STREAM BELOW IS DECLARED BY THE HUB, and this pod binds it. No entry
        # carries a stream-management verb: ``STREAM.CREATE``/``UPDATE`` take ``sources`` in the
        # request body, so a pod holding either could copy any stream on the bus into one it reads.
        # Unscoped buckets are ``KV_BUCKET_KEYS`` and plain streams ``STREAM_CONSUMER``.
        js_resources=(
            # the epoch counter: every EPHEMERAL config epoch counts here. PLATFORM-SHARED by
            # nature -- each key is a subject path (``{ns}.mcp.rbac.epoch``) that means the same
            # thing to every pod, so a reader may need any of them -- and bumped only by the hub and
            # the gateway after the write that motivates it. So a pod READS it and writes nothing: a
            # write would let one agent fake an epoch bump every pod acts on, or reset a counter the
            # fleet sequences its caches by. No platform pod process opens it today; the grant is
            # the read a pod-side listener's catch-up needs, and nothing more.
            JsResource.kv_bucket_keys(f"{ns}-epochs", writable=False),
            # each epoch's change record, read for an epoch whose row broadcasts it missed: its rows alone. The
            # whole log until the host names the pod's tenants (``build_permissions(epoch_change_grants=...)``)
            JsResource.kv_bucket_keys(f"{ns}-epoch-changes", writable=False),
            # the agent-config HOT CACHE. The hub's ``agents`` table is the source of an agent's config and
            # the hub fills this bucket from it; the pod reads and watches its OWN key and writes
            # nothing. A write would let a pod rewrite the cache the agent router reads its turn
            # timeout from, and a whole-bucket read is every agent's prompt and access block.
            JsResource.kv_key_read(agent_config_bucket_name(ns), key=agent_config_kv_key(a)),
            # THE scoped bucket. every principal shares it, and ``BaseCollection.l2_key`` writes
            # ``{scope}.{table}.{body}``, so this is the one resource where a per-principal grant
            # is expressible at all.
            JsResource.kv(f"{ns}-collections", scope=scope, writable=True),
            # NO ``{ns}-checkpoints``. It was one bucket every agent pod could read, watch and list
            # whole, keyed ``[<customer>/]<thread>[.<ns>]`` with no owner token -- every other
            # agent's conversation state. Nothing on the platform reads or writes it any more: the
            # agent runtime's checkpointer runs on L3 alone, and a host that wants a checkpoint L2
            # declares a coordination bucket of its own (the survey's is
            # ``{ns}-{scope}-checkpoints``, granted below with the rest of its declaration).
            #
            # THE SHARED POD BUCKETS BELOW ARE OWNER-KEYED. Every agent pod binds the same bucket,
            # so the bucket is no boundary; every key 3tears writes there leads with this agent's
            # own ``scope`` and the grant is narrowed to it (``KV_OWNER_KEYS``), so a pod reads,
            # lists and writes its own keys and no other agent's.
            #
            # memory extraction throttle: the agent's MemoryExtractor uses a
            # per-conversation SET-NX-with-TTL key in this bucket to rate-limit
            # extraction. without the grant the JS API calls are denied and
            # time out, so the gate fails open (no throttling).
            JsResource.kv_owner_keys(f"{ns}-ratelimits", scope=scope, writable=True),
            # in-process tool serving: the in-process tool server verifies the proxy's body-bound
            # assertion under enforce and records single-use nonces here (mirrors ``_tool_pod``). used
            # in BOTH devx (``DevInProcessStrategy`` builtins) and production
            # (``ProdExternalPodsStrategy`` workspace + ``knowledge_drafts`` tools).
            JsResource.kv_owner_keys(f"{ns}-proxy_assertion_nonces", scope=scope, writable=True),
            # the ONE stream this pod collects from: the replies the registry delivers back to it for
            # the long calls it makes, on its OWN ``tools.reply.{agent}.*`` subjects. The results
            # its in-process tool server delivers ride the same stream but are only PUBLISHED, and
            # so are its channel answers (``{ns}-channels-deliver``) and audit events
            # (``{ns}-audit``): a JetStream publish is a core publish acknowledged on this pod's
            # own inbox, and needs no JetStream grant. A consumer grant on any of them would be a
            # read of every agent's answers or audit trail.
            JsResource.stream_consumer(
                result_stream_name(ns), filter_subject=str(Subjects.tools_reply_agent_subtree(a, namespace=ns))
            ),
            # the agent's OWN data-version entry, read and watched while it waits for an upgrade
            # of its ``data:`` tables to finish. keyed on the AUTHENTICATED agent id, so replicas
            # share one key and no agent can reach another's. READ-ONLY: the hub writes it.
            JsResource.kv_key_read(data_versions_bucket_name(ns), key=data_version_kv_key(a)),
            # the platform's per-agent buckets -- the workspace file locks -- composed under
            # ``scope`` exactly as a declared coordination bucket is, and declared by the hub for
            # every agent whatever its row declares.
            *(
                JsResource.kv_bucket_keys(coordination_bucket_name(scope, suffix, ns=ns), writable=True)
                for suffix in AGENT_POD_PLATFORM_BUCKET_SUFFIXES
            ),
            # the agent's OWN coordination buckets, each composed under ``scope`` so a
            # declaration can only ever reach this agent's space. LAST, so a reader sees the
            # platform's fixed grants above and this agent's variable ones below.
            *_coordination_resources(ns, scope, coordination_buckets),
        ),
    )


def _tool_pod(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    p = _require(pod_id, name="pod_id", principal=Principal.TOOL_POD)
    inbox = inbox_prefix_for(Principal.TOOL_POD, conn_id=conn_id or p)
    # derived from ``tool_pods.id`` -- the pod's registry primary key, which ``_resolve_tool_pod``
    # pins from the VERIFIED key id as ``claims.sub`` rather than reading off the connect name. it
    # is configured once per DEPLOYMENT, so every replica of one pod resolves to one scope and L2
    # stays a cross-pod cache; ``conn_id`` is deliberately not an input, because a per-connection
    # scope orphans the cache on every reauth. a namespace-derived scope was designed and rejected:
    # ``tool_namespace_id`` mints one row PER TOOL, is a pure function of manifest values the pod
    # itself sends, is deliberately collision-inducing across pods by its own docstring, and no such
    # row exists at connect. this needs NO new plumbing -- it is already in the claims.
    scope = kv_key_scope_for(Principal.TOOL_POD, pod_id=p)
    # human-in-the-loop session control plane: while a pod holds a display's claim it serves the
    # owner-routed session messages (open/complete a tab, read state, close the session) forwarded
    # to it. one EXACT family literal per OWNED PROVIDER NODE, minted by hashing the SAME
    # nodes that filter the pod's registration. a coarse ``{ns}.forward.>``
    # would instead let any tool pod serve any owner-routed key in the namespace, and since the key
    # segment is a digest of an arbitrary application string there is nothing else in the subject
    # left to discriminate on. SUBSCRIBE only: the owner answers on the requester's reply inbox
    # under ``allow_responses`` and never originates a forward.
    #
    # THE NODE IS THE KEY, AND IT USED TO BE THE TOOL LEAF. what the host resolves is bare NODES
    # (``pentest``, ``aibots.admin``) and these grants are minted at CONNECT; a tool's registered
    # namespace name (``tools.pentest.sqlmap.1-0-0``) is minted at REGISTRATION and does not exist
    # yet here. The consumer used to derive its family from that leaf, so the grant named one
    # digest and the pod subscribed another -- and an ungranted SUBSCRIBE is not a refusal anybody
    # sees, it is a subscription that receives nothing forever. ``Subjects.tool_provider_node``
    # roots both spellings onto one value; the pod learns the canonical form of its node on the
    # registration reply (``RegistrationResponse.owned_namespaces``).
    # BOTH families per tool. a session's control plane and its display stream are owner-routed
    # on the same key, so they must derive different subjects or the queue group ``serve_owner``
    # uses would split one pod's messages between the two handlers.
    hitl_sessions = tuple(
        str(Subjects.forward_scoped_wildcard(derive(name), namespace=ns))
        for name in (tool_namespaces or ())
        for derive in (Subjects.hitl_forward_family, Subjects.hitl_pipe_family)
    )
    # the byte pipe itself: once an attach has been answered on the control plane above, the pod
    # streams bytes on subjects that name its OWN tool digest and its OWN pod id as exact literals.
    # only the per-attach nonce is wildcarded, and it cannot be anything else -- the pod mints it
    # per stream, long after these grants were issued. the direction segment is part of each pattern
    # rather than a ``>`` tail so PUBLISH reaches only the pod's own half (``down``) and SUBSCRIBE
    # only the caller's (``up``); one ``>`` grant would let the owner publish onto both.
    pipe_down = tuple(
        str(Subjects.pipe_pod_wildcard(name, p, "down", namespace=ns)) for name in (tool_namespaces or ())
    )
    pipe_up = tuple(str(Subjects.pipe_pod_wildcard(name, p, "up", namespace=ns)) for name in (tool_namespaces or ()))
    publish = (
        str(Subjects.tools_register(namespace=ns)),
        str(Subjects.tools_heartbeat(p, namespace=ns)),  # own pod only
        str(Subjects.tools_discover(namespace=ns)),  # polls discovery during wait_until_ready
        # a tool pod acting ON A CALL forwards that call's identity token and needs
        # nothing of its own. Writing its OWN durable state is the case that has no
        # inbound token to forward -- nobody's behalf to act on -- so the pod presents
        # its provisioned key here and receives a short-lived hub-minted token, the
        # same handshake an agent pod performs. Its self-minted token is verified
        # against the pod's stored public key, NOT the hub's JWKS, so it is not
        # interchangeable with this one and cannot stand in for it on the L3 path.
        str(Subjects.hub_handshake(namespace=ns)),
        # a tool pod that owns a provider namespace owns the schema behind it,
        # and reaches it exactly as an agent reaches its own: over the L3 broker,
        # carrying the hub-minted token the handshake above returns. The broker
        # still decides -- it resolves the namespace, checks the caller's grant
        # on it, and binds `search_path` to that namespace's schema, so these
        # subjects buy reach and never authority. Without them every other half
        # of provider storage is inert: the schema is provisioned, the grant is
        # materialized, and the pod cannot send the request that would use them.
        str(Subjects.l3_query(namespace=ns)),
        str(Subjects.l3_batch(namespace=ns)),
        str(Subjects.l3_truncate(namespace=ns)),
        str(Subjects.l3_load_files(namespace=ns)),
        str(Subjects.l3_load_lane_files(namespace=ns)),
        str(Subjects.l3_noted_keys(namespace=ns)),
        f"{ns}.l3.tx.*",  # mirrors Subjects.l3_tx(op) over all its ops, as the agent pod holds it
        # a datasource, reached the same way: the hub answers ``{ns}.datasource.{name}.query``
        # for every datasource it serves, verifies the forwarded hub-minted token at the
        # door, and evaluates the pod's own grant on that datasource's namespace. The request
        # names no principal, so this subject buys reach and never authority -- which is what
        # makes a wildcard over the NAME segment safe to hold: the pod may ask about any
        # datasource, and the hub refuses every one it was not granted. A pattern rather
        # than per-name literals because these grants are minted at connect, before the pod
        # knows which datasources an operator will declare for it.
        str(Subjects.datasource_query_wildcard(namespace=ns)),
        # a platform tool -- the dataset verbs above all -- reached the same way: the registry
        # answers ``{ns}.tools.call``, verifies the forwarded hub-minted token and the per-call
        # proof of possession at the door, and evaluates the pod's OWN ``tool.call`` grant on
        # the tool's namespace, because a tool pod forwards no user assertion. The request
        # names no principal, so this subject buys reach and never authority: the pod may ask
        # for any tool, and the registry refuses every one the pod's row was not granted. The
        # same subject the agent pod holds, for the same call shape.
        str(Subjects.tools_call(namespace=ns)),
        str(Subjects.hub_jwks(namespace=ns)),  # fetches the JWKS to verify proxy assertions
        str(Subjects.audit_event("tool.call", namespace=ns)),
        # the pod's OWN audit events -- anything it records about work it did itself rather than
        # as one tool call (a collector promoted, a batch closed) -- keeping their own event type.
        # The subject carries the pod's VERIFIED id, so the hub's collector records the pod as the
        # actor from what the broker authorised rather than from a claim in the envelope, and no
        # pod can publish under another's id.
        str(Subjects.tool_pod_audit_wildcard(p, namespace=ns)),
        # person erasure on an agent's data: a pod granted WRITE on an agent's data (a survey admin
        # pod erasing a respondent) asks the hub to anonymize the audit rows THAT AGENT published
        # about the person. The subject names no owner, so this grant buys reach and never
        # authority: the hub verifies the forwarded token names a tool pod, and anonymizes only for
        # an owner the pod's ``declared_agent_data`` grants it write on; any other owner is refused.
        str(Subjects.hub_audit_anonymize(namespace=ns)),
        # platform geography: a pod that registered geo layers reports a reloaded generation of
        # their shapes. The subject names no layer owner, so this grant buys reach and never
        # authority: the hub verifies the forwarded token names a tool pod and moves a layer's tile
        # version only when the pod owns the provider namespace the layer is registered under.
        str(Subjects.hub_geo_layers_reloaded(namespace=ns)),
        # purging the keys this pod retired from its own scope of the shared collections bucket: a
        # KV delete leaves a marker a filtered stream purge would not, and the purge is the hub's
        # verb. The request names keys relative to the pod's scope and the hub composes each subject
        # from the VERIFIED token, so this buys reach and never authority over another pod's keys.
        str(Subjects.hub_collection_keys_purge(namespace=ns)),
        # a CDN-cached index this pod serves moved to a new version: the hub purges that customer's cached
        # index. The hub verifies the forwarded token and purges only what the verified pod serves, so
        # this buys reach and never authority.
        str(Subjects.hub_cache_index_moved(namespace=ns)),
        # an owed delta file this pod owed was written: the hub removes its cleanup hold from the pod's own
        # schema. The request names no schema; the hub takes it from the VERIFIED token, so this buys reach
        # and never authority over another pod's holds.
        str(Subjects.hub_owed_file_written(namespace=ns)),
        # the records of a table this pod's durable list holds may leave the epoch change log: the hub removes them
        # under the keys the VERIFIED pod reads the table by, never past how far the log aged out, so this buys
        # reach and never authority over the shared log (plan 2 T7b)
        str(Subjects.hub_listed_records_remove(namespace=ns)),
        # Path-2 consume: a consuming tool resolves an object id -> its stored
        # key (forwarding the invoking agent's identity token; the hub verifies
        # + tenant-scopes). NOT hub_object_commit -- commit is agent-side.
        str(Subjects.hub_object_resolve(namespace=ns)),
        # engagement scope (consumer A of the §2 keystone): a scan tool resolves
        # its call's engagement_id -> the authorized target set (same forwarded
        # identity-token auth; the hub verifies + tenant-scopes). read-only.
        str(Subjects.hub_engagement_scope(namespace=ns)),
        # "which namespaces can my caller see". Same forwarded-token auth as the two
        # resolves above, and that is the whole reason this grant is safe to hold: the
        # hub reads the calling agent, customer and acting user off a signature it
        # verifies in-process, and the request carries no field naming any of the three,
        # so a pod holding this subject can ask about its caller and about nobody else.
        # An answer is a customer's whole namespace inventory -- every name, id and
        # owning agent -- which is why the subject must never accept a self-asserted
        # customer. Read-only; the pod asks and the hub answers.
        str(Subjects.namespace_discover(namespace=ns)),
        # THE STANDING RESULT GRANT, and the reason this file changed at all. A scan tool runs for up
        # to 1200s while this connection is rebuilt every 60s to stay authenticated; the reply-inbox
        # right (``allow_responses``) belongs to the connection that received the call, so it is gone
        # by the time the tool finishes. Observed: exit 0, 68KB of output, permissions violation on
        # publish. This grant names the pod's OWN id, so the auth-callout re-mints it byte-identically
        # on every refresh and the answer no longer depends on which connection is current. Only this
        # pod holds it -- which is what makes it safe where a standing grant on the requester's inbox
        # tree (``_INBOX_registry_*.>``) was not: that one would have let any tool pod forge a reply
        # into any other pod's in-flight call.
        str(Subjects.tools_result_pod_wildcard(p, namespace=ns)),
        # the pod's updates (progress and log entries) for a call that asked for them, under its OWN id as its
        # results are, so no pod can push an update into another pod's call. Core NATS and best effort; only the
        # registry subscribes, and it relays to the caller
        str(Subjects.tools_progress_pod_wildcard(p, namespace=ns)),
        # the pod's OWN events, outside any call, into the ``{ns}-tool-events`` stream the registry declares: a
        # JetStream publish is a core publish acknowledged on this pod's inbox, so it needs no JetStream grant.
        # Under its VERIFIED id alone, so no pod can publish an event under another pod's id; and no consumer
        # grant on the stream, since a tool pod reads no pod's events, its own included
        str(Subjects.tool_pod_events_pod_wildcard(p, namespace=ns)),
        # a tool pod gets no hub handshake, so it learns its credential's lifetime from the server
        # that will end the connection at expiry. A pod that guessed longer than the hub minted
        # renewed after the server had already closed it, and crash-looped.
        SERVER_USER_INFO_SUBJECT,
        # THE GLOBAL, DELIBERATELY UN-NAMESPACED INVALIDATION SUBJECT, and granting it is a
        # DECISION rather than a detail -- ``coll-task-07c`` TP-02. A tool pod that holds an L2
        # collection must announce its own writes or every peer replica serves a value it has
        # already replaced. What the grant also confers, recorded as ACCEPTED for this landing
        # rather than left for someone to discover: a cross-customer metadata firehose (every
        # table name and entity id written by every agent, hub replica, gateway and adapter ride
        # this one subject), and a fleet-wide L1 eviction primitive, because ``_on_invalidation``
        # filters only on a SELF-ASSERTED ``origin``. The static NATS users already hold this
        # subject unprefixed, so a tool pod is not the widest holder and scoping it alone would buy
        # little. ``origin`` minted from the authenticated principal, and any move to a scoped
        # subject, are publisher-side wire-protocol changes across three repos and belong to
        # ``coll-task-08-invalidation-origin-auth``.
        CROSS_PLATFORM_CACHE_INVALIDATE,
        *pipe_down,  # own authorized tools' streams, own pod id, own half only
    )
    subscribe = (
        f"{inbox}.>",
        str(Subjects.tools_internal(p, namespace=ns)),  # own pod's proxied calls only
        str(Subjects.tools_probe(p, namespace=ns)),  # own pod's liveness probes only
        # a call this pod makes through the registry (``ToolCallClient``) with updates asked for: the registry
        # relays them here, onto the pod's OWN subtree, and refuses a subject naming anyone else
        str(Subjects.tools_updates_caller_subtree(p, namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,  # learns of a peer replica's write; see the publish half
        *hitl_sessions,  # own authorized tools' session control plane only
        *pipe_up,  # own authorized tools' streams, own pod id, caller's half only
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,  # replies to the registry's forwarded call + probe
        inbox_prefix=inbox,
        # EVERY BUCKET AND STREAM BELOW IS DECLARED BY THE HUB, and this pod binds it -- never a
        # stream-management verb, for the reason ``_agent_pod`` gives.
        js_resources=(
            # OWNER-KEYED, as on the agent pod: every tool pod binds this one bucket, so each
            # reaches only the nonces it recorded under its own ``scope``.
            JsResource.kv_owner_keys(f"{ns}-proxy_assertion_nonces", scope=scope, writable=True),
            # the display claim: a pod serving a human session holds a ``KVLease`` for as long as
            # it serves. every name here is the bucket that MATERIALISES: ``kv_bucket`` takes a
            # suffix and layers the connection's ``{ns}-`` over it.
            #
            # WHAT A MISSING GRANT ACTUALLY DOES, because two earlier versions of this comment got
            # it wrong in the same way. It does NOT yield ``lease=None`` and serve the display
            # unclaimed: that value is the dependency-injection path, set by a platform passing no
            # lease at all. With a lease supplied and this grant absent, ``KVLease.acquire``
            # defers opening the bucket to first use and that open raises ``KvError`` after a
            # JetStream timeout, which nothing catches. The symptom is a hard failure on the first
            # claim rather than a silent double-serve -- and because the open is deferred, a
            # platform cannot learn at construction time that it should downgrade.
            #
            # OWNER-KEYED: a claim key is a digest of the session id under this pod's own
            # ``scope`` (``threetears.scrape.operator_session``), so replicas of one pod contend
            # for one key and no pod can read, steal or release another pod's claim.
            JsResource.kv_owner_keys(f"{ns}-leases", scope=scope, writable=True),
            # the file sets' state kept beside those leases and never lapsing (landed notes, set positions, failed
            # cuts' records: ``threetears.core.coordination.pod_state``), moved out of ``leases`` on 2026-12-11 so a
            # full one refuses state alone, never a lease. The same owner-keyed grant as ``leases``, nothing wider
            JsResource.kv_owner_keys(f"{ns}-{POD_STATE_BUCKET}", scope=scope, writable=True),
            # NO grant on the result stream. a result rides JetStream rather than a core publish so
            # a CONSUMER-side reconnect cannot lose an answer that took twenty minutes to compute,
            # but this pod only publishes it -- a core publish acknowledged on its own inbox -- and
            # the registry collects it. a consumer grant here would read every pod's results.
            # THE SCOPED BUCKET (``coll-task-07c`` TP-01). A tool pod builds an L1+L2
            # ``BaseCollection`` stack through ``ToolServerBootstrap``, and every key it writes is
            # ``{scope}.{table}.{body}`` -- so this is the one resource on which a per-principal
            # grant is expressible at all.
            #
            # WRITABLE is the ``$KV.`` PUBLISH half only. A KV read is a ``$JS.API`` request, never
            # a ``$KV.`` subscribe, so the read authority is the scoped
            # ``$JS.API.DIRECT.GET.KV_{b}.$KV.{b}.{scope}.>`` tail that ``KV_SCOPED`` emits, and
            # ``$KV.`` appears in no subscribe allow-list anywhere.
            #
            # NEVER ``declare``: on this SHARED stream ``STREAM.UPDATE`` is a read-all primitive
            # (``republish`` / ``sources`` mirror every principal's keys onto a subject the caller
            # names). The pod BINDS the bucket the hub declared --
            # ``build_tool_pod_collection_stack`` passes ``create_if_missing=False`` for exactly
            # that reason, since a refused ``STREAM.CREATE`` is never answered and costs a
            # JetStream deadline at every startup before falling through to the bind anyway.
            JsResource.kv(f"{ns}-collections", scope=scope, writable=True),
            # the epoch bucket, READ ONLY, exactly as an agent pod holds it and for the same reason:
            # its keys are platform-shared counters, and among them are the write generations of
            # the collection tables a pod FOLLOWS (``{ns}.collections.{table}.epoch``) -- the four
            # access tables behind its per-caller cache. A pod watches those keys
            # (``threetears.epoch.follow_generation_key``) or reads them in a catch-up pass, to
            # learn that it missed a row broadcast. It writes nothing here, and must not: a pod
            # that could write could fake an advance every follower acts on. The hub's L3 broker
            # advances a table's generation after it commits the pod's write.
            #
            # The whole bucket rather than the four keys, because nothing narrower is expressible
            # today: ``KV_KEY_READ`` names one key that is one subject token, and a generation key
            # is four; and its read is the direct get, which this bucket is not declared for.
            JsResource.kv_bucket_keys(f"{ns}-epochs", writable=False),
            # each epoch's change record, read for an epoch whose row broadcasts it missed: its rows alone. The
            # whole log until the host names the pod's tenants (``build_permissions(epoch_change_grants=...)``)
            JsResource.kv_bucket_keys(f"{ns}-epoch-changes", writable=False),
            # the pod's OWN data-version entry, read and watched while it waits for an upgrade of
            # the tables it owns to finish. keyed on ``tool_pods.id`` -- pinned from the verified
            # key id, as the collections scope above is -- so replicas share one key and no pod can
            # reach another's. READ-ONLY: the hub writes it.
            JsResource.kv_key_read(data_versions_bucket_name(ns), key=data_version_kv_key(p)),
            # the AGENTS' tables an operator granted this pod, each under the owning agent's scope
            # and narrowed to that one table. LAST, so a reader sees the pod's fixed grants above
            # and its variable ones below.
            *_agent_table_resources(ns, agent_table_grants),
            # the AGENTS' coordination buckets an operator granted this pod, each the whole of one
            # named bucket of one owner, through key-addressed calls only.
            *_agent_bucket_resources(ns, agent_bucket_grants),
        ),
    )


def _registry(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    c = _require(conn_id, name="conn_id", principal=Principal.REGISTRY)
    inbox = inbox_prefix_for(Principal.REGISTRY, conn_id=c)
    # an infra principal's scope IS its principal value: one identity per service, and no
    # per-connection id that replicas would share.
    scope = kv_key_scope_for(Principal.REGISTRY)
    publish = (
        # forwards calls to / probes ANY pod. the ``>`` tail (not ``.*``) spans BOTH single-token
        # Tool Pods (``tools.internal.{pod_id}``) and two-token agent in-process pods
        # (``tools.internal.{agent_id}.{instance}``); a single-token ``.*`` would silently stop
        # routing to agent in-process tool servers the moment they adopt the composite pod-id.
        str(Subjects.tools_internal_wildcard(namespace=ns)),  # forwards calls to ANY pod (tool pod or agent in-process)
        str(Subjects.tools_probe_wildcard(namespace=ns)),  # probes ANY pod
        str(Subjects.hub_jwks(namespace=ns)),  # fetches the JWKS to verify identity tokens + pop
        # the registry's own half of durable delivery: it answers a long agent call here instead of
        # on the agent's reply inbox, for the same reason a pod does. the wildcard shape has the same
        # justification as ``tools.internal.>`` directly above -- one registry connection fronts EVERY
        # agent, so there is no per-connection list of agent ids to mint exact literals from, and it
        # is granted ONLY to the trusted router. what keeps that wildcard from being a redirect
        # primitive is enforced in the proxy, not here: it publishes only to a subject naming the
        # call's VERIFIED agent id (re-stamped from the identity token, never the claimed envelope).
        str(Subjects.tools_reply_wildcard(namespace=ns)),
        # a call's updates relayed to its caller. the same wildcard justification as the reply family above; the
        # proxy relays only to a subject naming the call's VERIFIED caller
        str(Subjects.tools_updates_wildcard(namespace=ns)),
        # the hub's ``registry_identity`` factory, loaded into this process, takes a hub-minted token
        # for the registry's own reads; the RBAC stack and the hub's ``registry_auth`` factories then
        # read L3 through the broker (``NatsProxyL3Backend``), which checks that token at its door.
        str(Subjects.hub_handshake(namespace=ns)),
        str(Subjects.l3_query(namespace=ns)),
        str(Subjects.l3_batch(namespace=ns)),
        f"{ns}.l3.tx.*",  # mirrors Subjects.l3_tx(op) over all its ops
        # the hub's ``usage_emitter`` factory, loaded into this process, reports each endpoint tool
        # call's usage
        str(Subjects.hub_endpoint_usage_track(namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    subscribe = (
        f"{inbox}.>",
        str(Subjects.tools_call(namespace=ns)),  # queue-grouped: registry
        str(Subjects.tools_discover(namespace=ns)),  # queue-grouped: registry
        str(Subjects.tools_register(namespace=ns)),
        str(Subjects.tools_heartbeat_wildcard(namespace=ns)),
        # each forwarded call's updates, one exact subject per call that asked for them; the family, because one
        # registry connection fronts every pod
        str(Subjects.tools_progress_wildcard(namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,  # replies to agents' tools.call / tools.discover
        inbox_prefix=inbox,
        js_resources=(
            # UNPREFIXED, and deliberately so: the registry opens its catalog with a direct
            # ``js.key_value(bucket=...)`` (``threetears.registry.server``) rather than through
            # ``kv_bucket``, so no namespace prefix is ever applied to it. The other two
            # conventions in this file both prefix; this one is the exception and is the reason
            # the enforcement test allows a bare name.
            JsResource.kv("tool_catalog", scope=None, writable=True),
            # constructed at ``threetears.registry.server`` as
            # ``ReplayGuard(nc, bucket_name="pop_nonces", ...)`` -- a live call site in this
            # repository, not the usage example in ``ReplayGuard``'s own docstring -- and
            # ``ReplayGuard`` declares it through ``ensure_kv_bucket`` as its owner (which may
            # recreate it, and FULL carries that), namespace-prefixed, so this one carries the prefix.
            JsResource.kv(f"{ns}-pop_nonces", scope=None, writable=True),
            # ADDED here, and it is a DATA-LOSS fix rather than a cache one. ``registry/server.py``
            # calls ``collection_registry.configure(l2_client=nc)`` and then builds a
            # ``HeartbeatCollection``, whose ``L3`` is ``None`` -- L2 IS its source of truth. So the
            # registry has been running a source-of-truth collection against a bucket it was never
            # granted, working only because the static ``registry`` NATS user carries ``$KV.>``.
            # This grant takes effect the moment that static user is narrowed
            # (``coll-task-05b``) or the registry moves onto the callout.
            JsResource.kv(f"{ns}-collections", scope=scope, writable=True),
            # the epoch bucket, READ ONLY, as an agent pod and a tool pod hold it (owner,
            # 2026-10-08): the registry's ``AclCache`` is derived from the four access tables, so
            # it follows their write generations (``{ns}.collections.{table}.epoch``) by watching
            # the keys, to learn that it missed a row broadcast. It writes nothing here; the hub
            # advances every generation. The whole bucket, for the reason the tool pod's grant
            # gives: nothing narrower can name a four-token key.
            JsResource.kv_bucket_keys(f"{ns}-epochs", writable=False),
            # each epoch's change record, read for an epoch whose row broadcasts it missed: its rows alone. The
            # whole log until the host names the pod's tenants (``build_permissions(epoch_change_grants=...)``)
            JsResource.kv_bucket_keys(f"{ns}-epoch-changes", writable=False),
            # the registry is on BOTH sides of durable delivery: it consumes each pod's result and
            # publishes each agent's reply, so it needs the JetStream control-plane grant for this
            # stream in both roles. it is also the process that DECLARES the stream at startup,
            # which the ``$JS.API.STREAM.*.{stream}`` entry the FULL capability mints is what
            # permits -- a live conflict with the narrowing above, and the reason capability is a
            # per-resource decision rather than a per-principal one.
            JsResource.stream(result_stream_name(ns)),
            # the tool pods' own events: the registry DECLARES this stream at startup, as it declares the result
            # stream, and reads nothing from it -- each event is for the consumers an operator granted its pod
            JsResource.stream(tool_events_stream_name(namespace=ns)),
        ),
    )


def _hub(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    # the hub is the broadest principal: trust anchor + control plane + L3 broker + router. it owns
    # the whole {ns}.hub.*, {ns}.agents.*, {ns}.l3.*, and the platform-write event streams. it is
    # still NOT granted a bare `>` -- every grant below is a named family within the namespace.
    c = _require(conn_id, name="conn_id", principal=Principal.HUB)
    inbox = inbox_prefix_for(Principal.HUB, conn_id=c)
    scope = kv_key_scope_for(Principal.HUB)
    publish = (
        f"{ns}.agents.route.*",  # routes user messages to any agent
        f"{ns}.agents.reregister_request.*.*",  # nudges any agent's pod to re-register ({agent_id}.{pod_id})
        str(Subjects.gateway_completion(namespace=ns)),  # hub-side completions (e.g. summarization)
        str(Subjects.gateway_embedding(namespace=ns)),
        str(Subjects.gateway_catalog_epoch(namespace=ns)),
        str(Subjects.mcp_rbac_epoch(namespace=ns)),
        f"{ns}.hub.channel.installs.changed",  # notifies channel adapters of install changes
        # human-in-the-loop session control plane: the hub terminates the operator's WebSocket and
        # forwards session control to whichever pod holds that display. unlike the pod side this
        # cannot be an exact family literal -- one hub connection fronts EVERY tool, so there is no
        # per-connection list to mint from. a NATS wildcard matches a whole token, so the family
        # segment is either one exact literal or ``*``; there is no prefix form. the two-token
        # pattern does not match the UNSCOPED ``{ns}.forward.{key}`` family, which stays granted to
        # nobody. publish only: the hub calls, the pod serves.
        str(Subjects.forward_scoped_any_family(namespace=ns)),
        # the byte pipe's caller half. the same reasoning as the forward family directly above: one
        # hub connection fronts EVERY tool and every pod, so there is no per-connection list to mint
        # exact literals from. what stays exact is the DIRECTION -- the hub publishes only on ``up``,
        # so no wildcard here reaches an owner's own half of any stream.
        str(Subjects.pipe_any_pod_wildcard("up", namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    subscribe = (
        f"{inbox}.>",
        str(Subjects.pipe_any_pod_wildcard("down", namespace=ns)),  # every pod's stream to it, never a pod's own half
        str(Subjects.hub_handshake(namespace=ns)),  # mints identity tokens
        str(Subjects.hub_jwks(namespace=ns)),  # serves the JWKS
        str(Subjects.hub_secrets_request(namespace=ns)),
        str(Subjects.hub_user_resolve(namespace=ns)),
        str(Subjects.hub_object_commit(namespace=ns)),  # Path-2: responds to object catalog commits
        str(Subjects.hub_object_resolve(namespace=ns)),  # Path-2: responds to object id -> key resolves
        str(
            Subjects.hub_engagement_scope(namespace=ns)
        ),  # engagement scope: responds to engagement_id -> targets resolves
        # ChannelDefaultResponder answers this: the agent runtime resolves a conversation
        # channel's default engagement at the tool-call stamp seam. The agent's publish half
        # was granted and this subscribe half was not -- latent only because the hub connects
        # as a static nats.conf user holding `>`, so this table is never consulted for it.
        # On callout-minted permissions the subscription is refused, the resolve soft-fails
        # to "unbound", and a scan that SHOULD have authorized against a configured
        # engagement is refused for a missing one.
        str(Subjects.hub_channel_engagement_default_resolve(namespace=ns)),
        # HITL approval broker: record a pending marker (agent-forwarded) + resolve an operator reply
        # (channel-router-forwarded) into an authorized approve/deny verdict on the resume rail.
        str(Subjects.hub_approval_record(namespace=ns)),
        str(Subjects.hub_approval_resolve(namespace=ns)),
        # memory bootstrap: responds to an agent's memory-namespace ensure
        str(Subjects.hub_memory_namespace_ensure(namespace=ns)),
        # person erasure: responds to an agent's request to anonymize the audit rows it published
        str(Subjects.hub_audit_anonymize(namespace=ns)),
        # platform geography: responds to a tool pod reporting reloaded shapes
        str(Subjects.hub_geo_layers_reloaded(namespace=ns)),
        # a tool pod's own Object Store: responds to its asks to declare the bucket and retire objects
        str(Subjects.hub_object_store_declare(namespace=ns)),
        str(Subjects.hub_object_store_retire(namespace=ns)),
        # a tool pod's retired collection keys: responds to its asks to purge them from its own scope
        str(Subjects.hub_collection_keys_purge(namespace=ns)),
        # a tool pod's CDN-cached index moved: responds by purging that customer's cached index
        str(Subjects.hub_cache_index_moved(namespace=ns)),
        # a tool pod wrote an owed delta file: responds by removing its cleanup hold from the pod's own schema
        str(Subjects.hub_owed_file_written(namespace=ns)),
        # a tool pod's list holds a table's kept records: responds by removing them from the epoch change log
        str(Subjects.hub_listed_records_remove(namespace=ns)),
        str(Subjects.hub_channel_installs(namespace=ns)),
        str(Subjects.namespace_discover(namespace=ns)),
        str(Subjects.agent_register(namespace=ns)),
        str(Subjects.agent_deregister(namespace=ns)),
        str(Subjects.agent_heartbeat_wildcard(namespace=ns)),  # heartbeat monitor
        str(Subjects.l3_query(namespace=ns)),
        str(Subjects.l3_batch(namespace=ns)),
        str(Subjects.l3_truncate(namespace=ns)),
        str(Subjects.l3_load_files(namespace=ns)),
        str(Subjects.l3_load_lane_files(namespace=ns)),
        str(Subjects.l3_noted_keys(namespace=ns)),
        f"{ns}.l3.tx.*",
        str(Subjects.datasource_query_wildcard(namespace=ns)),  # answers every datasource's query subject
        str(Subjects.tools_register(namespace=ns)),  # materializes tool namespace rows
        str(Subjects.workspaces_create(namespace=ns)),
        str(Subjects.knowledge_draft(namespace=ns)),
        str(Subjects.hub_usage_track(namespace=ns)),
        str(Subjects.audit_wildcard(namespace=ns)),  # unified audit consumer
        f"{ns}.hub.stream.*.*",  # subscribes to agent token streams it dispatched ({agent_id}.{correlation_id})
        str(Subjects.gateway_catalog_epoch(namespace=ns)),
        str(Subjects.mcp_rbac_epoch(namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,
        inbox_prefix=inbox,
        js_resources=(
            # the epoch counter: every EPHEMERAL config epoch counts here.
            # a missing grant does NOT raise -- the JS call blocks to its
            # deadline, which reads as an unreachable broker rather than as a
            # permission problem, so this is the kind of omission that costs a
            # day. the epoch client opens the bucket on its first bump.
            JsResource.kv(f"{ns}-epochs", scope=None, writable=True),
            # the epoch change log, written beside every generation this principal advances
            JsResource.kv(f"{ns}-epoch-changes", scope=None, writable=True),
            # THE UNDERSCORE SPELLING IS NOT NECESSARILY A TYPO, and that is the whole reason
            # these are here. A bucket created by a DIRECT ``js.create_key_value(bucket=...)``
            # never receives the ``{ns}-`` prefix ``kv_bucket`` layers on, so a component that
            # builds its own ``f"{namespace}_thing"`` name owns that name verbatim.
            #
            # PROVEN for ``agent_config`` only: the hub's ``AgentConfigKV`` creates it that way
            # and its own docstring calls it platform-historical, and the agent router reads it
            # back. Every OTHER underscore-spelled entry below is kept on PRECAUTION rather than
            # on evidence: no opener was found for it in either repository, but "not found" is not
            # "absent", and the two failure directions are not symmetric. A grant naming a bucket
            # nothing opens costs permission surface; removing one that something does open costs
            # a JetStream operation that blocks to its deadline instead of raising, which reads as
            # an unreachable broker. Removing them on absence-of-evidence is the mistake that was
            # already made here once.
            #
            # Do not "normalise" any of these to ``{ns}-``: that renames a live bucket.
            JsResource.kv(f"{ns}_agent_config", scope=None, writable=True),
            JsResource.kv(f"{ns}_agent_sessions", scope=None, writable=True),
            JsResource.kv(f"{ns}_revoked_tokens", scope=None, writable=True),
            JsResource.kv(f"{ns}_login_lockouts", scope=None, writable=True),
            JsResource.kv(f"{ns}_rate_limits", scope=None, writable=True),
            # ADDED rather than corrected, and the distinction matters. The hub's own router rate
            # limiter creates ``f"{namespace}_ratelimit"`` -- singular, no trailing ``s`` -- with a
            # direct ``js.create_key_value``, and no grant named it, so the limiter's first
            # operation blocked to its deadline instead of raising. ``{ns}_rate_limits`` above is
            # NOT removed in the same breath: nothing proves it dead, and this file has already
            # been burned once by treating "no opener found" as "no opener".
            JsResource.kv(f"{ns}_ratelimit", scope=None, writable=True),
            # THE DECLARING IDENTITY, and the ONLY resource anywhere in this file that carries the
            # declare capability. ``coll-task-04a`` makes hub bootstrap the canonical declarer of
            # the collections bucket -- it must run ``ensure_kv_bucket`` at lifespan and on every
            # NATS reconnect to keep ``allow_direct: true``, which needs ``STREAM.CREATE`` and
            # ``STREAM.UPDATE``. No pod principal may ever hold this: on a SHARED stream ``UPDATE``
            # is a read-all primitive, since ``republish`` / ``sources`` mirror every key to a
            # subject the caller names. ``tests/enforcement/test_kv_grant_capability.py`` refuses
            # the capability anywhere but here.
            #
            # WHAT THIS RESOURCE DOES NOT COVER, recorded so ``coll-task-05b`` does not discover it
            # in production: ``hub/admin/backup_engine.py``'s ``_flush_nats_kv`` enumerates
            # ``js.key_value_store_names()`` and then WATCHES (``kv.keys()`` -> ``watchall()`` ->
            # a JetStream consumer) and per-key DELETES every bucket, collections included. Neither
            # the consumer create nor an out-of-scope ``$KV.`` delete is grantable under a scoped
            # capability. The hub reaches both today through its static ``>``; the moment that ``>``
            # is enumerated, that restore path breaks -- silently, because its ``try:`` opens before
            # ``key_value_store_names()`` and its ``except Exception: log.warning`` closes after the
            # whole nested loop, so one refused bucket aborts every REMAINING bucket mid-flush at
            # WARNING. Fix the hub, not this grant.
            JsResource.kv(f"{ns}-collections", scope=scope, writable=True, declare=True),
            JsResource.stream(f"{ns}-channels-deliver"),
            # THE SHARED BUCKETS EVERY POD BINDS, declared here because no pod may create one: a pod
            # holds no stream-management verb (``STREAM.CREATE`` carries ``sources``, a read of any
            # stream). The hub declares each at startup and after every NATS reconnect. Each agent's
            # own coordination buckets (``{ns}-agent_pod-<hex>-<suffix>``) are declared by the hub
            # too, at agent create, on a change to the declaration and at the agent's handshake; they
            # are per-agent names, so they are not enumerable here -- the hub reaches them through the
            # unrestricted static user the hub's static-grant module records as a residual. The hub
            # holds each whole: pods' keys in them are owner-scoped, and the hub is the one identity
            # that must reach every owner's (a purge, an operator's inspection).
            JsResource.kv(f"{ns}-ratelimits", scope=None, writable=True),
            JsResource.kv(f"{ns}-proxy_assertion_nonces", scope=None, writable=True),
            JsResource.kv(f"{ns}-leases", scope=None, writable=True),
            JsResource.kv(f"{ns}-{POD_STATE_BUCKET}", scope=None, writable=True),
            # the hub's parked writes: extra writes that failed, done again under a lease until they land
            # (``threetears.core.coordination.parked_writes``); the hub alone parks and works them
            JsResource.kv(f"{ns}-{PARKED_WRITES_BUCKET}", scope=None, writable=True),
        ),
    )


def _gateway(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    c = _require(conn_id, name="conn_id", principal=Principal.GATEWAY)
    inbox = inbox_prefix_for(Principal.GATEWAY, conn_id=c)
    scope = kv_key_scope_for(Principal.GATEWAY)
    publish = (
        f"{ns}.gateway.stream.*.*",  # streams tokens back for any in-flight completion ({agent_id}.{correlation_id})
        str(Subjects.hub_usage_track(namespace=ns)),
        # Path-2 consume: a completion carrying a media reference forwards the
        # CALLER'S identity token to the hub's object-resolve responder, which
        # verifies it and returns the customer-scoped key (the same forwarded-token
        # auth a consuming tool pod uses). the gateway cannot verify the caller's
        # session itself -- sessions live in the hub's own kv scope -- so this is
        # the seam that keeps media resolution customer-safe. NOT hub_object_commit:
        # the gateway produces no objects.
        str(Subjects.hub_object_resolve(namespace=ns)),
        str(Subjects.hub_jwks(namespace=ns)),  # verifies the caller's hub-minted token against the hub's key set
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    subscribe = (
        f"{inbox}.>",
        str(Subjects.gateway_completion(namespace=ns)),  # queue-grouped: ai-gateway
        str(Subjects.gateway_embedding(namespace=ns)),  # queue-grouped: ai-gateway
        str(Subjects.gateway_health(namespace=ns)),
        str(Subjects.gateway_catalog_epoch(namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,  # replies to completion / embedding / health requests
        inbox_prefix=inbox,
        js_resources=(
            # the epoch counter: every EPHEMERAL config epoch counts here.
            # a missing grant does NOT raise -- the JS call blocks to its
            # deadline, which reads as an unreachable broker rather than as a
            # permission problem, so this is the kind of omission that costs a
            # day. the epoch client opens the bucket on its first bump.
            JsResource.kv(f"{ns}-epochs", scope=None, writable=True),
            # the epoch change log, written beside every generation this principal advances
            JsResource.kv(f"{ns}-epoch-changes", scope=None, writable=True),
            # the gateway builds two registries that carry L2 collections (``gateway/acl.py`` and
            # ``gateway/service.py``), so it is a full participant in the shared bucket.
            JsResource.kv(f"{ns}-collections", scope=scope, writable=True),
            # the completion and embedding doors' single-use ledger of proof ids (``ReplayGuard``,
            # declared by the gateway at start): one bucket every replica of the queue group shares,
            # so a proof answered by one replica is refused by the next
            JsResource.kv(f"{ns}-{GATEWAY_DOOR_PROOF_NONCE_BUCKET}", scope=None, writable=True),
        ),
    )


def _channel_adapter(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    c = _require(conn_id, name="conn_id", principal=Principal.CHANNEL_ADAPTER)
    inbox = inbox_prefix_for(Principal.CHANNEL_ADAPTER, conn_id=c)
    scope = kv_key_scope_for(Principal.CHANNEL_ADAPTER)
    # NO ``agents.route.*``: the adapter has dispatched a turn as a JetStream publish of
    # ``agents.turn.{agent}`` since the hub's router-mediated delivery (2026-07-10), and nothing
    # subscribes ``agents.route`` any more.
    # NO ``channels.room.*`` either way: ``RoomFanout`` is constructed by no process in any repository.
    publish = (
        str(Subjects.hub_channel_installs(namespace=ns)),  # fetches its bot installs
        str(Subjects.hub_user_resolve(namespace=ns)),  # resolves a channel sender to a platform user
        # HITL: the router (in this sandboxed adapter) forwards an operator reply to the approval
        # broker, which authorizes + resolves it into a resume verdict. reply only; no marker write.
        str(Subjects.hub_approval_resolve(namespace=ns)),
        # dispatches a resolved channel message as a turn, a JetStream publish of ``agents.turn.{agent}``.
        # One token: the adapter fronts every agent a workspace binds, so there is no list of agent
        # ids to mint literals from. The router and the agent run a turn only on the hub's turn
        # assertion, which the adapter gets from the hub and cannot sign.
        f"{ns}.agents.turn.*",
        f"{ns}.hub.channel.installs.changed",  # best-effort orphan-reload signal
        # the delivery worker verifies the hub's turn assertion on each answer against the hub's keys
        str(Subjects.hub_jwks(namespace=ns)),
        # the delivery consumer's dead-letter once an answer exhausts its budget (NatsClient's
        # redelivery policy publishes it); a stream grant does not cover a publish of its subjects
        str(Subjects.channels_deliver("deadletter", namespace=ns)),
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    # NOT ``channels.deliver.*``: the delivery worker drains it through a JetStream PULL consumer,
    # whose fetches arrive on the inbox; the stream grant below is what that consumer needs.
    subscribe = (
        f"{inbox}.>",
        f"{ns}.hub.channel.installs.changed",  # reconcile live connections on install changes
        # ``dispatch_to_agent`` waits for the agent's answer on a random-token reply subject
        f"{ns}.agents.reply.*",  # one token: Subjects.agent_reply of a random hex token
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,
        inbox_prefix=inbox,
        js_resources=(
            JsResource.kv(f"{ns}-collections", scope=scope, writable=True),
            JsResource.stream(f"{ns}-channels-deliver"),
        ),
    )


def _agent_router(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    # the sticky router: it drains the durable inbound-turn stream, forwards each turn to whichever
    # pod currently owns the conversation, and awaits the pod's completion signal before acking.
    #
    # ADOPTED HERE (``coll-task-05a`` GRANT-11) rather than in the plan chunk that also claims it,
    # because two downstream shards block on the enum value and that chunk sits behind ten unbuilt
    # ones. This process connects as the STATIC ``agent_router`` NATS user today and never reaches
    # the auth callout, so what this resolver buys immediately is a legal, pinnable
    # ``kv_key_scope_for`` value plus the source ``coll-task-05b`` generates its conf from. That
    # shard OWNS re-verifying this subject list against the running process before it narrows the
    # static user; the list below is what ``aibots/agent_router/`` demonstrably uses today.
    c = _require(conn_id, name="conn_id", principal=Principal.AGENT_ROUTER)
    inbox = inbox_prefix_for(Principal.AGENT_ROUTER, conn_id=c)
    scope = kv_key_scope_for(Principal.AGENT_ROUTER)
    publish = (
        f"{ns}.agents.internal.*.*",  # forwards a turn to the sticky pod ({agent_id}.{pod_id})
        f"{ns}.agents.reregister_request.*.*",  # nudges a pod to re-register
        str(Subjects.agent_turn_deadletter(namespace=ns)),  # parks a turn that exhausted its redelivery budget
        # the agent's answer, an early ack or a routing error, to the turn's own reply subject; the
        # router refuses any reply subject but one token under ``agents.reply``, and so does this
        f"{ns}.agents.reply.*",  # one token: Subjects.agent_reply of a random hex token
        str(Subjects.hub_jwks(namespace=ns)),  # ``CachedHubJwksProvider``: verifies the hub's turn assertion
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    subscribe = (
        f"{inbox}.>",
        str(Subjects.agent_register(namespace=ns)),
        str(Subjects.agent_deregister(namespace=ns)),
        str(Subjects.agent_heartbeat_wildcard(namespace=ns)),  # liveness monitor over every agent + pod
        # NOT ``agents.turn.*``: the turn consumer is a JetStream PUSH consumer, which nats-py
        # delivers on a ``new_inbox()`` subject; the stream grant below is what it needs.
        f"{ns}.agents.complete.*",  # the per-turn completion signal it awaits before acking
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,  # answers the hub's route request
        inbox_prefix=inbox,
        js_resources=(
            # UNPREFIXED: opened with a direct ``js.key_value(bucket=...)`` in
            # ``aibots/agent_router/server.py``, whose default is the bare ``agent_router_catalog``,
            # so no namespace prefix is ever applied -- the same exception the registry's
            # ``tool_catalog`` is.
            JsResource.kv("agent_router_catalog", scope=None, writable=True),
            # ALSO UNPREFIXED, and ALSO a direct bind: ``agent_router/proxy.py``'s ``start`` does
            # ``js.key_value(bucket=f"{namespace}_agent_config")`` for the per-agent turn-timeout
            # lookup, so the name is underscore-spelled verbatim and never receives the ``{ns}-``
            # that ``kv_bucket`` layers on. Matches the live ``aibots_agent_config`` bucket.
            #
            # READ-ONLY, and that is a rule rather than a trim: CLAUDE.md's Config Source-of-Truth
            # makes the hub's ``agents`` table the source and this bucket a hot cache over it, written
            # ONLY by the hub's admin endpoints. The router resolves a timeout from it and never
            # puts (``_config_kv`` is read at one site), and a KV read is a ``$JS.API`` request
            # rather than a ``$KV.`` publish, so withholding write authority costs it nothing.
            #
            # ADDED here (evidence-ledger bug 21) because the resolver is the canonical model and
            # the omission was already being papered over downstream: the hub's static-conf
            # generator carries this same bucket in its ``_EXTRA_RESOURCES`` table with the note
            # "``_agent_router`` in the canonical model does not declare it; reported upstream".
            # That entry must be dropped when this lands, or the rendered conf declares the bucket
            # twice.
            JsResource.kv(f"{ns}_agent_config", scope=None, writable=False),
            # ``PodAffinityCollection`` -- sticky conversation-to-pod routing, and another
            # ``L3 = None`` collection, so a key that no longer resolves is a lost route rather
            # than a cache miss.
            JsResource.kv(f"{ns}-collections", scope=scope, writable=True),
            # the durable inbound-turn stream it consumes and dead-letters into.
            JsResource.stream(f"{ns}-agents-turn"),
        ),
    )


def _dataset_executor(
    *,
    agent_id: str | None,
    pod_id: str | None,
    conn_id: str | None,
    tool_namespaces: Sequence[str] | None,
    coordination_buckets: Sequence[str] | None,
    agent_table_grants: Sequence[AgentTableGrant] | None,
    agent_bucket_grants: Sequence[AgentBucketGrant] | None,
    ns: str,
) -> PrincipalPermissions:
    # D14's separate deployment of the hub image: it drains dataset build work, holds a KVLease for
    # the run it owns, and releases the admission slots the hub took.
    #
    # ADOPTED for the same reason as :func:`_agent_router`, and with the same caveat: it connects as
    # the STATIC ``dataset_executor`` user today.
    #
    # ITS LEASE AND ADMISSION BUCKETS ARE NOT NAMED HERE, and the omission is deliberate rather than
    # an oversight. ``aibots/hub/datasets/executor/__main__.py`` reads both names out of the
    # ENVIRONMENT (``configured_admission_bucket(os.environ)`` and the configured lease bucket), so
    # there is no literal in either repository to pin them to and a guessed name would be a grant
    # for a bucket nothing opens while the real one stays ungranted -- a JetStream call that blocks
    # to its deadline and reads as an unreachable broker. ``coll-task-05b`` enumerates this user's
    # static conf and must take those two names from the deployment's own configuration.
    c = _require(conn_id, name="conn_id", principal=Principal.DATASET_EXECUTOR)
    inbox = inbox_prefix_for(Principal.DATASET_EXECUTOR, conn_id=c)
    scope = kv_key_scope_for(Principal.DATASET_EXECUTOR)
    # NO ``hub.usage.track``: the executor publishes no usage event, and never has.
    publish = (CROSS_PLATFORM_CACHE_INVALIDATE,)
    subscribe = (
        f"{inbox}.>",
        CROSS_PLATFORM_CACHE_INVALIDATE,
    )
    return PrincipalPermissions(
        publish=(*publish, *_deadletters(subscribe, inbox=inbox, ns=ns)),
        subscribe=subscribe,
        allow_responses=True,
        inbox_prefix=inbox,
        js_resources=(JsResource.kv(f"{ns}-collections", scope=scope, writable=True),),
    )


#: one resolver per :class:`Principal` member. the mapping is total by construction --
#: ``build_permissions`` indexes it directly, so a member added without a resolver raises a
#: ``KeyError`` at the first connect rather than silently resolving to nothing.
_RESOLVERS = {
    Principal.AGENT_POD: _agent_pod,
    Principal.TOOL_POD: _tool_pod,
    Principal.REGISTRY: _registry,
    Principal.HUB: _hub,
    Principal.GATEWAY: _gateway,
    Principal.CHANNEL_ADAPTER: _channel_adapter,
    Principal.AGENT_ROUTER: _agent_router,
    Principal.DATASET_EXECUTOR: _dataset_executor,
}
