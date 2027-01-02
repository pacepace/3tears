"""JetStream Key-Value bucket primitive.

:class:`NatsKvBucket` is the canonical wrapper around one JetStream KV
bucket. consumers never call ``js.create_key_value`` /
``js.key_value`` directly; they go through
:meth:`threetears.nats.NatsClient.kv_bucket` which returns a
:class:`NatsKvBucket` bound to the connected client's namespace prefix.

design notes
------------

- bucket names are auto-prefixed with the connected client's
  namespace (``{namespace}-{name}``). callers pass the unprefixed
  suffix; the wrapper produces the full bucket name. a declaration of a
  bucket whose bare name its grants already carry passes
  ``prefix_namespace=False`` to
  :meth:`threetears.nats.NatsClient.ensure_kv_bucket` and names it exactly.
- CAS semantics: :meth:`update` returns the new revision on success,
  ``None`` on revision mismatch. transport / bucket-existence
  failures raise :class:`KvError` (distinct from CAS-conflict); a bucket
  the server answered is absent raises the narrower
  :class:`~threetears.nats.errors.KvBucketNotFoundError`, still a ``KvError``.
- :meth:`get_entry` returns ``(value, revision)`` for read-modify-write
  patterns; :meth:`get` returns just the value for read-only sites.
- ``ttl=None`` means entries never expire. :class:`timedelta` (not
  raw seconds) for self-documentation.
- opening is CREATE-OR-RECONCILE, not create-or-bind. the bucket's
  JetStream stream shape is built here (:func:`build_kv_stream_config`)
  rather than delegated to ``js.create_key_value``, because
  ``create_key_value`` cannot express every field the platform needs and
  offers no way to reconcile a bucket that already exists. see
  :func:`open_kv_stream`.
- a key is watched through :meth:`NatsKvBucket.watch_key`, never through
  nats-py's ``KeyValue.watch``: the stock watch creates an UNNAMED consumer,
  which a grant narrowed to one key cannot admit. see
  :mod:`threetears.nats.kv_watch`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Protocol, runtime_checkable
from uuid import NAMESPACE_OID, uuid5, uuid7

from nats.errors import ConnectionClosedError as _NatsConnectionClosedError
from nats.errors import ConnectionDrainingError as _NatsConnectionDrainingError
from nats.errors import Error as NatsError
from nats.errors import MaxPayloadError as _NatsMaxPayloadError
from nats.errors import NotJSMessageError
from nats.js.api import (
    AckPolicy,
    ConsumerConfig,
    DeliverPolicy,
    DiscardPolicy,
    Header,
    StorageType,
    StreamConfig,
    StreamInfo,
)
from nats.js.errors import (
    APIError,
    KeyDeletedError,
    KeyNotFoundError,
    KeyWrongLastSequenceError,
    ServiceUnavailableError,
)
from nats.js.errors import NoStreamResponseError as NatsNoStreamResponseError
from nats.js.errors import NotFoundError as NatsNotFoundError
from threetears.observe import BuildOnce, cancel_and_wait, contain, get_logger
from threetears.observe.resilience import retry_bounded

from threetears.nats.diagnostics import kv_grant_remedy, kv_timeout_remedy
from threetears.nats._stream_listing import stream_subjects
from threetears.nats._kv_markers import KV_OPERATION_HEADER, is_kv_removal
from threetears.nats._publish import publish_bounded, run_bounded
from threetears.nats._nats_py_internals import take_queued_messages
from threetears.nats.errors import (
    ChangeLogKeyMovedError,
    ChangeLogUpdateRefusedError,
    KvBucketNotFoundError,
    KvConfigMismatch,
    KvError,
    KvFullError,
    KvReadRefusedError,
    KvRollupRefusedError,
    KvStoreExhaustedError,
    KvValueTooLargeError,
    NatsClientError,
    PublishError,
    PublishTimeoutError,
    RequestError,
    StreamSubjectsOverlapError,
)
from threetears.nats import kv_watch
from threetears.nats.capabilities import ChangeLogBinder, KvPublisher, TypedSubscriber
from threetears.nats.change_log import (
    BEGAN_BEFORE,
    CHANGE_LOG_AGED_OUT_THROUGH_METADATA,
    CHANGE_LOG_BEGAN_METADATA,
    CHANGE_LOG_CLEANUP_FLOOR_METADATA,
    CHANGE_LOG_CONTINUES_METADATA,
    CHANGE_LOG_RESTORING_METADATA,
    CHANGE_LOG_COVERED_FROM_METADATA,
    CHANGE_LOG_INCARNATION_METADATA,
    KEPT_RECORD_TTL,
    ChangeLogEntry,
    ChangeLogState,
    aged_out_through_metadata,
    cleanup_floor_metadata,
    published_aged_out_through,
    published_cleanup_floor,
)
from threetears.nats.kv_watch import DEFAULT_KEY_WATCH_HEARTBEAT, DEFAULT_KEY_WATCH_RETRY, KvKeyUpdate
from threetears.nats.own_consumer import delivered_by_own_consumer, random_consumer_name
from threetears.nats.raw_errors import api_description, api_err_code, is_bucket_not_found
from threetears.nats.subject_permissions import kv_stream_name
from threetears.nats.subjects import Subject

if TYPE_CHECKING:
    from nats.aio.client import Client as _NatsPyClient
    from nats.aio.msg import Msg
    from nats.aio.subscription import Subscription as _NatsSubscription
    from nats.js.kv import KeyValue

    from threetears.nats.client import NatsClient, PublishPin
    from threetears.nats.read_windows import ReadWindow

__all__ = [
    "DEFAULT_KV_TIMINGS",
    "AgedMarkerPurge",
    "RECONCILED_KV_STREAM_FIELDS",
    "REQUESTABLE_KV_STREAM_FIELDS",
    "KvDeclaring",
    "KvDeclaringClient",
    "KvRestoredHook",
    "KvStreamClient",
    "KvStreamOpening",
    "KvTimings",
    "NatsChangeLog",
    "NatsClientLike",
    "NatsKvBucket",
    "build_kv_stream_config",
    "kv_stream_differences",
    "open_kv_stream",
    "reconcile_kv_stream",
]


log = get_logger(__name__)

#: Subject tree a KV bucket owns. Mirrors nats-py's ``KV_PRE_TEMPLATE``.
_KV_SUBJECT_TEMPLATE = "$KV.{bucket}.>"

#: JetStream's own duplicate-tracking window for a KV stream, in seconds.
#: nats-py hardcodes two minutes and narrows it to the bucket TTL when the TTL is
#: shorter; both halves are mirrored by :func:`build_kv_stream_config`.
_KV_DUPLICATE_WINDOW_SECONDS = 120.0

#: JetStream API error code for "stream name already in use with a different
#: configuration". The server answers with this ONLY when it looked at the
#: request and disagreed, which is what makes it usable to tell an existing
#: bucket from a REFUSED one: a refusal is never answered at all, so it arrives
#: as a deadline rather than as an API error. ``ensure_jetstream_stream`` does
#: not make that distinction -- it falls through to ``update_stream`` for every
#: non-overlap failure, refusals included -- so the arm is built here.
_JS_ERR_STREAM_NAME_IN_USE = 10058

#: JetStream's "replicas > 1 not supported in non-clustered mode": a single-node broker
_JS_ERR_REPLICAS_UNSUPPORTED: Final = 10074

#: JetStream API error codes that say the server is up but cannot serve the stream RIGHT NOW: the
#: answers a broker gives while it restarts or rolls, until the stream's replicas recover and a
#: leader is elected. Each is the server ANSWERING, which a missing grant never produces -- an
#: ungranted request is refused at the publish and never answered -- so none of them may be met with
#: the grant remedy. From nats-server's ``server/errors.json``:
#:
#: - ``10118`` ``JSStreamOfflineErr`` (500, "stream is offline");
#: - ``10194`` ``JSStreamOfflineReasonErrF`` (500, "stream is offline: {err}");
#: - ``10008`` ``JSClusterNotAvailErr`` (503, "JetStream system temporarily unavailable");
#: - ``10009`` ``JSClusterNotLeaderErr`` (500, "JetStream cluster can not handle request").
#:
#: Deliberately absent: the other 503s (``10039`` JetStream not enabled for the account, ``10023``
#: insufficient resources, ...). They are answers too, so they are not blamed on a grant either, but
#: they are configuration and capacity, which do not end on their own.
_JS_ERR_STREAM_TEMPORARILY_UNAVAILABLE: Final[frozenset[int]] = frozenset({10008, 10009, 10118, 10194})

#: the remedy for a bind or a ``STREAM.INFO`` the server answered with an error that is no outage.
_ANSWERED_NOT_A_GRANT: Final = (
    "the server answered with an error of its own, which a missing grant never produces -- an "
    "ungranted request is never answered at all -- so granting the bucket will not fix it; the "
    "server's error above names what will"
)

#: JetStream API error code for "subjects overlap with an existing stream". A
#: subject belongs to exactly one stream, so this names a DIFFERENT stream
#: squatting ``$KV.{bucket}.>`` and is never fixed by updating this one.
#: Duplicated from ``client.py``'s private copy on purpose: the underscore there
#: is a stability contract, and importing across it is the thing the contract
#: forbids.
_JS_ERR_SUBJECTS_OVERLAP = 10065

#: JetStream's refusals of a publish whose expected last subject sequence did not match --
#: ``JSStreamWrongLastSequenceErrF`` and ``JSStreamWrongLastSequenceConstantErr``. Both mean a lost
#: compare-and-swap, the same codes nats-py maps to ``KeyWrongLastSequenceError``.
_JS_ERR_WRONG_LAST_SEQUENCE: frozenset[int] = frozenset({10071, 10164})

#: Stream-config fields a caller can actually ASK for through
#: :meth:`threetears.nats.NatsClient.kv_bucket`, and therefore the only ones
#: whose server-side value is worth reporting when an existing bucket carries
#: something else. Everything outside this set differs between the requested and
#: the server-normalised config on essentially every open (``max_bytes``,
#: ``retention``, ``max_msg_size`` ... all default one way in the dataclass and
#: another on the server), so reporting them would bury the real drift.
REQUESTABLE_KV_STREAM_FIELDS: tuple[str, ...] = (
    "max_age",
    "max_msgs_per_subject",
    "storage",
    "allow_direct",
    "allow_msg_ttl",
    "max_bytes",
    "num_replicas",
    "subject_delete_marker_ttl",
)

#: The subset of :data:`REQUESTABLE_KV_STREAM_FIELDS` an open RECONCILES -- by
#: updating the stream in place when the opener declares the bucket, and by
#: raising :class:`~threetears.nats.errors.KvConfigMismatch` when it only binds.
#:
#: Deliberately narrow (coll-task-04a KVC-07). A full comparison would raise on
#: every open forever. ``allow_direct`` is here because it is load-bearing for
#: security, not merely for performance: with it false nats-py reads a key by
#: publishing ``$JS.API.STREAM.MSG.GET.KV_{bucket}`` with the key in the request
#: BODY, and NATS authorises on subjects, so no key-scoped ``$KV.`` grant can
#: constrain a read. With it true the read is
#: ``$JS.API.DIRECT.GET.{stream}.{subject}`` and the key is pinnable.
#:
#: ``allow_msg_ttl`` is here because per-entry lifetimes are what bound L2 memory for entries
#: nothing ever deletes -- a collection's negative-cache markers -- and buckets created before
#: this module set it carry it off. Enabling it is safe on a live stream and cannot be undone,
#: which is fine: it only permits a header, it changes no existing entry.
#:
#: ``max_age``, ``max_msgs_per_subject`` and ``storage`` are NOT here, and stay out for every
#: declarer that does not claim the bucket: a bucket with several declarers asking for different
#: shapes would have them fight over it, each open rewriting the other's. A bucket whose shape has
#: exactly ONE owner has no such fight, so that owner may opt in (``owns_bucket=True`` on
#: :meth:`threetears.nats.NatsClient.ensure_kv_bucket`) and its declaration then reconciles the
#: whole requested shape -- see :data:`_OWNED_IN_PLACE_KV_STREAM_FIELDS` and
#: :data:`_OWNED_RECREATE_KV_STREAM_FIELDS`.
#:
#: ``subject_delete_marker_ttl`` is here for the same reason and on the same terms: it is what makes
#: the server tell a watcher a key went by age (NATS ADR-43 "Limit Markers", ADR-48), a declaration
#: that asks for it must get it on a bucket created before it asked, and NATS lets it be turned on
#: in place but never off (ADR-48 "can be enabled ... should not support disabling it"). It is
#: ENABLE-ONLY here: a declaration that does not ask for it asks nothing (an unsent value is never a
#: request, so nothing ever turns it off), and a live bucket that already carries a different marker
#: lifetime is changed only by a declarer that owns the bucket -- anyone else reports it, as for the
#: owned fields, so two declarers never fight over it (:func:`reconcile_kv_stream`).
#:
#: Consequence worth stating: anything outside this tuple, for a declarer that does not own the
#: bucket, is set at CREATE and never reconciled afterwards.
RECONCILED_KV_STREAM_FIELDS: tuple[str, ...] = ("allow_direct", "allow_msg_ttl", "subject_delete_marker_ttl")

#: The stream-config field that turns on the server's limit markers (NATS ADR-43, ADR-48).
_MARKER_TTL_FIELD: Final = "subject_delete_marker_ttl"

#: The shortest marker lifetime the server accepts (ADR-43 "Restrictions": "SubjectDeleteMarkerTTL setting
#: have a minimum value of 1 second"; a shorter one is refused with err_code 10052).
_MIN_MARKER_TTL_SECONDS: Final = 1

#: The fields a declaration that owns its bucket (``owns_bucket=True``) reconciles IN PLACE, in
#: addition to :data:`RECONCILED_KV_STREAM_FIELDS`: the ones JetStream accepts an update of on a
#: live stream.
#:
#: ``max_age`` because a bind-only opener refuses a bucket whose bucket-wide expiry differs from the
#: lifetime it asks for (:func:`_entry_ttl_for_bound_bucket`): a bucket created long ago with one
#: keeps refusing every such opener for as long as nothing removes it, and only the bucket's one
#: declarer may remove it. ``max_msgs_per_subject`` (the declared history) because the owner of the
#: whole shape owns that too.
#:
#: ``max_bytes`` and ``num_replicas`` because the owner sizes and places the bucket: JetStream
#: updates both on a live stream, moving a memory bucket from one server to three with its entries
#: kept, so a declaration that asks for more replicas gets them without a delete. Replicas are only
#: ever raised: a live bucket on more servers than a declaration asks for stays on them
#: (:func:`kv_stream_differences` reports no drift there).
_OWNED_IN_PLACE_KV_STREAM_FIELDS: tuple[str, ...] = ("max_age", "max_msgs_per_subject", "max_bytes", "num_replicas")

#: The fields a declaration that owns its bucket reconciles by DELETING the backing stream and
#: creating it again with the declared config: the ones JetStream refuses to change on a live stream.
#:
#: Every entry the bucket held is dropped. An owner must declare the bucket on memory storage, so
#: the bucket it recreates is one it found live on FILE -- whose entries a NATS restart would have
#: kept. That loss is never taken by default: the recreate needs the caller's second, explicit
#: opt-in (``drop_file_storage=True``), stating the bucket's contents are disposable, and without it
#: the bucket is refused and left untouched (:func:`reconcile_kv_stream`).
_OWNED_RECREATE_KV_STREAM_FIELDS: tuple[str, ...] = ("storage",)

#: The subset of :data:`RECONCILED_KV_STREAM_FIELDS` a BIND-only open refuses to run against.
#:
#: ``allow_msg_ttl`` is reconciled by the declarer but not refused by a binder. A process that
#: binds a bucket its declarer has not yet reconciled loses nothing but per-entry TTL writes, which
#: the server refuses loudly and every caller treats as an ordinary failed write; refusing the bind
#: instead would take L2 offline on every such process until the declarer rolled.
_BIND_REFUSED_KV_STREAM_FIELDS: tuple[str, ...] = ("allow_direct",)


@dataclasses.dataclass(frozen=True, slots=True)
class KvTimings:
    """the deadlines and paces a KV bucket runs its operations and binds under.

    One value per client: :meth:`threetears.nats.NatsClient.connect` takes it as ``kv_timings`` and
    every bucket the client opens carries it. The defaults are the production values; a host
    changes one only for a reason it can name (a test that must reach a deadline in milliseconds, a
    deployment whose declarer is known to come up slower).

    :ivar op_timeout_seconds: ceiling on one KV operation, ack included. Matches the JetStream
        publish ceiling because it bounds the same round trip: every KV write ends in
        ``js.publish`` (``KeyValue.put`` / ``_update`` / ``delete`` / ``purge`` all do), reached
        through the flush path that discards ``CancelledError``. Reads travel the same path and get
        the same bound.
    :ivar timeout_remedy_log_interval_seconds: how often the KV-timeout remedy may be logged, per
        bucket. The condition it explains (an ungranted bucket, or an unreachable broker) persists
        for as long as it persists, producing one timeout per operation; the remedy does not change
        between them, so repeating it verbatim buries itself.
    :ivar bind_wait_for_declarer_seconds: how long a BIND-only open waits for an absent bucket to be
        declared before it fails. A process that only binds a bucket never creates it, so a bucket
        missing at bind time is one its declarer has not declared YET: at first boot before the hub
        has run, or after a NATS restart wiped every memory-backed bucket and before the hub's
        reconnect re-declared them. Failing on the first miss left a primitive bound once at
        startup unusable until the process restarted. Long enough to cover the hub reconnecting and
        re-declaring after a broker restart; short enough that a bucket nobody will ever declare
        surfaces as an error an operator can read. Every later operation on a handle re-binds
        through the same wait, so an expiry here is never permanent.
    :ivar bind_retry_first_delay_seconds: the first pause between two binds of an absent bucket; it
        doubles up to ``bind_retry_max_delay_seconds``
    :ivar bind_retry_max_delay_seconds: the longest pause between two binds of an absent bucket
    :ivar key_listing_timeout_seconds: how long ONE key listing attempt may take, end to end, before
        it raises rather than hangs. A listing whose consumer create is ungranted is never answered,
        so without a bound it would block forever. A re-open between two attempts runs outside it,
        on ``bind_wait_for_declarer_seconds`` of its own
    """

    op_timeout_seconds: float = 10.0
    timeout_remedy_log_interval_seconds: float = 300.0
    bind_wait_for_declarer_seconds: float = 30.0
    bind_retry_first_delay_seconds: float = 0.1
    bind_retry_max_delay_seconds: float = 2.0
    key_listing_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        """refuse timings the KV paths cannot run on, naming the field, where the host builds them.

        the bind's wait for its declarer runs on
        :func:`threetears.observe.resilience.retry_bounded`, which refuses a schedule it cannot back
        off on before its first attempt -- so a bad pause carried to a bind would refuse every bind,
        of a bucket that is right there. a zero bind wait is allowed: it binds once.

        :return: nothing
        :rtype: None
        :raises ValueError: when a deadline or pause is not positive, the bind wait is negative, or
            the longest pause is shorter than the first
        """
        for name in (
            "op_timeout_seconds",
            "timeout_remedy_log_interval_seconds",
            "bind_retry_first_delay_seconds",
            "key_listing_timeout_seconds",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"KvTimings.{name} must be positive, got {getattr(self, name)!r}")
        if self.bind_wait_for_declarer_seconds < 0:
            raise ValueError(
                f"KvTimings.bind_wait_for_declarer_seconds must not be negative, got {self.bind_wait_for_declarer_seconds!r}"
            )
        if self.bind_retry_max_delay_seconds < self.bind_retry_first_delay_seconds:
            raise ValueError(
                f"KvTimings.bind_retry_max_delay_seconds ({self.bind_retry_max_delay_seconds!r}) must not be shorter "
                f"than bind_retry_first_delay_seconds ({self.bind_retry_first_delay_seconds!r})"
            )


#: the production timings every client and bucket uses unless its host passes others.
DEFAULT_KV_TIMINGS: Final[KvTimings] = KvTimings()

#: Heartbeats a key watch's consumer may miss before the watch replaces it. One missed beat is
#: ordinary scheduling jitter; three is a consumer the server no longer has.
_KEY_WATCH_MISSED_HEARTBEATS: Final[int] = 3

#: Consumers in a row a key watch may see end on a message whose stream sequence cannot be read
#: before it raises. Each replacement waits ``retry`` first; a broker that keeps sending unsequenced
#: deliveries is not one a watch can outlast, and five in a row is not chance.
_KEY_WATCH_MAX_UNSEQUENCED: Final[int] = 5

#: The status an idle heartbeat carries. Any OTHER status on a key watch's inbox is the server
#: ending the consumer.
_STATUS_IDLE_HEARTBEAT: Final[str] = "100"

#: What a one-shot read (:meth:`NatsChangeLog.records_after`) is told on its inbox besides deliveries, and how it
#: answers. nats-server v2.14.2: a flow control request is a ``100 FlowControl Request`` status frame whose reply
#: is ``$JS.FC.[{domain}.{account}.]{stream}.{consumer}.{token}`` (consumer.go ``sendFlowControl``/``fcReply``),
#: answered by an empty publish to that reply; an idle heartbeat carries the last consumer sequence it delivered
#: (``Nats-Last-Consumer``) and, while it waits on an unanswered request, that request's reply
#: (``Nats-Consumer-Stalled``; ``sendIdleHeartbeat``). nats-py 2.16 answers both the same way for its own push
#: subscriptions (``Client._process_msg``, ``JetStreamContext._JSI.check_flow_control_response``); a one-shot read
#: subscribes a core inbox, so it answers them itself.
_FLOW_CONTROL_REQUEST: Final[str] = "FlowControl Request"
_FLOW_CONTROL_PREFIX: Final[str] = "$JS.FC."

#: the ceiling on one flow control answer: a core publish, which nats-py may hold in its flush path
_FLOW_CONTROL_REPLY_TIMEOUT_SECONDS: Final[float] = 5.0

#: How long the server keeps a key watch's consumer once nothing is subscribed to its deliver subject.
#:
#: This, not a delete, is what removes a closed watch's consumer: a grant narrowed to one key
#: (``JsCapability.KV_KEY_READ``) carries ``CONSUMER.CREATE`` and nothing else, so a
#: ``CONSUMER.DELETE`` would be refused -- and a refused JetStream call does not raise, it blocks to
#: its deadline, which would turn every close into a ten-second stall. Long enough to ride out a
#: client reconnect without losing the consumer; short enough that an abandoned one is gone soon.
_KEY_WATCH_INACTIVE_THRESHOLD_SECONDS: Final[float] = 30.0

# The header a delete or purge marker a CLIENT writes carries, a marker the SERVER writes, and every read's test
# for either live in threetears.nats._kv_markers (is_kv_removal): one place, so no read knows one shape and not
# the other.


#: Consumer names a key watch mints carry this prefix, so an operator listing a stream's consumers
#: can tell a watch from anything else.
_KEY_WATCH_CONSUMER_PREFIX: Final[str] = "kw_"

#: how many keys one listing reads at once, each by the read :meth:`NatsKvBucket.get` makes
_KEY_READS_IN_FLIGHT: Final[int] = 32

#: the most keys one batched direct get names (``multi_last``): a few hundred bytes each, far under a request's
#: payload, and the server answers each key's message as its own reply
_KEYS_A_BATCH_GET: Final = 500

#: how long a bucket's first batched direct get waits for its first reply before it is taken as refused: a
#: publish the connection's grant refuses is never answered, and the read would otherwise wait out its deadline
_BATCH_GET_PROBE_SECONDS: Final = 1.0

#: the buckets whose batched direct get went unanswered in this process: read one key at a time from then on
_BATCH_GET_REFUSED: BuildOnce[str, bool] = BuildOnce()

#: the buckets whose batched direct get has been answered in this process: no probe deadline from then on
_BATCH_GET_ANSWERED: BuildOnce[str, bool] = BuildOnce()


def _say_batch_get_refused(bucket: str) -> bool:
    """WARN, once per bucket (through :data:`_BATCH_GET_REFUSED`), that its batched reads go unanswered.

    :param bucket: the bucket's full name
    :ptype bucket: str
    :return: True, the mark that it is read a key at a time from now on
    :rtype: bool
    """
    log.warning(
        "a batched KV read went unanswered (the connection's grant refuses the body-carried "
        "direct get); reading this bucket a key at a time from now on",
        extra={"extra_data": {"bucket": bucket}},
    )
    return True


#: Characters that make a subject token a wildcard or split it. A watched key must be literal: the
#: grant names it literally, and a wildcard filter would be a different consumer from the one granted.
_KEY_WATCH_FORBIDDEN: Final[frozenset[str]] = frozenset({"*", ">", " ", "\t", "\r", "\n"})

#: Last time the remedy was logged, keyed by fully-qualified bucket name.
#:
#: Module-level because :class:`NatsKvBucket` declares ``__slots__`` and because the
#: throttle should hold across bucket handles for the same name -- a re-open mints a new
#: instance, and a reconnect loop must not reset the throttle on every attempt. Replaced whole, never changed in place
#: (decision 46).
_last_timeout_remedy_log: Mapping[str, float] = MappingProxyType({})


def _msg_ttl_seconds(ttl: timedelta | None) -> float | None:
    """convert a per-entry TTL to the whole seconds the ``Nats-TTL`` header carries.

    :param ttl: the requested lifetime, or ``None`` for none
    :ptype ttl: timedelta | None
    :return: whole seconds, or ``None``
    :rtype: float | None
    :raises ValueError: when ``ttl`` is under one second, which the header cannot express
    """
    if ttl is None:
        return None
    seconds = int(ttl.total_seconds())
    if seconds < 1:
        raise ValueError(f"a per-entry KV TTL must be at least one second, got {ttl}")
    return float(seconds)


def marker_ttl_seconds(ttl: timedelta | None) -> int | None:
    """the whole seconds of a limit-marker lifetime, as :func:`build_kv_stream_config` takes it.

    Shared by :meth:`NatsKvBucket.open` and :meth:`threetears.nats.NatsClient.ensure_kv_bucket`, which builds the
    declaration it remembers for a restoration from the same value, so both round it alike. A part second is
    dropped, as a bucket's ``ttl`` is; a lifetime under one second is refused by the builder.

    :param ttl: the lifetime, or ``None`` for no markers
    :ptype ttl: timedelta | None
    :return: whole seconds, or ``None``
    :rtype: int | None
    """
    return None if ttl is None else int(ttl.total_seconds())


#: Refusals an open raises that are deliberately NOT :class:`KvError`s, because the L2 accessors catch
#: ``KvError`` and degrade: a bind-only open finding config it refuses, and a create whose subjects
#: another stream owns. An operation whose self-heal re-binds or recreates its bucket can meet either,
#: and must raise it as itself rather than through :func:`_kv_error` -- wrapped, it would be caught
#: and downgraded to a per-operation warning, and the process would run on against the bucket.
_OPEN_REFUSALS: Final[tuple[type[NatsClientError], ...]] = (KvConfigMismatch, StreamSubjectsOverlapError)

#: What a nats-py call that reaches the broker raises when the CALL failed, as opposed to the code
#: around it. Every nats-py exception -- a refusal, a deadline, a closed connection -- derives from
#: ``nats.errors.Error``. Two failures leave nats-py as something else: a socket error from the
#: inline flush a publish or request falls back to when the flusher task is gone, as an ``OSError``;
#: and a JetStream API reply that is not JSON (an API prefix or account import answered by something
#: other than JetStream), as the ``JSONDecodeError`` of nats-py's own ``json.loads``. No try body
#: that catches these does file I/O or decodes JSON of ours, so neither hides a bug. Anything else
#: raised there is a bug of ours, and propagates rather than reading as an outage.
_NATS_CALL_FAILURES: Final[tuple[type[Exception], ...]] = (NatsError, OSError, json.JSONDecodeError)

#: A nats-py call run under :func:`~threetears.nats._publish.run_bounded` (or
#: :func:`~threetears.nats._publish.publish_bounded`) fails as one of those, or as the deadline it blew.
_BOUNDED_CALL_FAILURES: Final[tuple[type[Exception], ...]] = (*_NATS_CALL_FAILURES, PublishTimeoutError)

#: What one operation's self-heal (:meth:`NatsKvBucket._run_with_reopen`) fails with: a bounded call,
#: or the re-open's own ``KvError`` (``KvBucketNotFoundError`` among them), which
#: :meth:`NatsKvBucket._run_op` wraps like any other -- :func:`_kv_error` keeps an absent bucket's type.
_OPERATION_FAILURES: Final[tuple[type[Exception], ...]] = (*_BOUNDED_CALL_FAILURES, KvError)


#: JetStream's generic "stream store failed", which carries the store's own error as its description.
_JS_ERR_STORE_FAILED: Final = 10077

#: the store error a stream at its ``max_bytes`` reports, as the description of a store failure. KV
#: streams discard NEW, so a write past the bound is refused rather than evicting an older key.
_MAX_BYTES_EXCEEDED: Final = "maximum bytes exceeded"

#: an account's own storage limit, for file and for memory storage, and its overall resource limit:
#: a configured bound reached, like the bucket's own ``max_bytes``. From nats-server's
#: ``server/errors.json``: ``10047`` ``JSStorageResourcesExceededErr``, ``10028``
#: ``JSMemoryResourcesExceededErr``, ``10002`` ``JSAccountResourcesExceededErr``.
_JS_ERR_ACCOUNT_LIMIT_REACHED: Final[frozenset[int]] = frozenset({10002, 10028, 10047})

#: ``10023`` ``JSInsufficientResourcesErr``: the server's JetStream has no storage left at all.
_JS_ERR_INSUFFICIENT_RESOURCES: Final = 10023

#: ``10054`` ``JSStreamMessageExceedsMaximumErr``: a message over the stream's ``max_msg_size``.
_JS_ERR_MESSAGE_TOO_LARGE: Final = 10054


type _RoomOrSizeRefusal = type[KvFullError] | type[KvStoreExhaustedError] | type[KvValueTooLargeError]


def _refusal_for_its_room_or_size(cause: BaseException) -> _RoomOrSizeRefusal | None:
    """the typed error a write refused for want of room, or for its size, raises; ``None`` for anything else.

    These refusals are the server answering, or the client measuring, so a re-open and a retry
    meet the same answer: :meth:`NatsKvBucket._run_with_reopen` raises them at once.

    :param cause: what the KV call raised
    :ptype cause: BaseException
    :return: :class:`KvFullError`, :class:`KvStoreExhaustedError` or :class:`KvValueTooLargeError`,
        or ``None`` when ``cause`` is none of those refusals
    :rtype: _RoomOrSizeRefusal | None
    """
    if isinstance(cause, _NatsMaxPayloadError):
        return KvValueTooLargeError
    if not isinstance(cause, APIError):
        return None
    code = api_err_code(cause)
    description = api_description(cause).lower()
    if code == _JS_ERR_STORE_FAILED and _MAX_BYTES_EXCEEDED in description:
        return KvFullError
    if code in _JS_ERR_ACCOUNT_LIMIT_REACHED:
        return KvFullError
    if code == _JS_ERR_INSUFFICIENT_RESOURCES:
        return KvStoreExhaustedError
    if code == _JS_ERR_MESSAGE_TOO_LARGE:
        return KvValueTooLargeError
    return None


def _kv_error(message: str, *, bucket: str, cause: BaseException) -> KvError:
    """the typed error a failed KV call surfaces as: an absent bucket gets its own type.

    Built here for every operation that runs through :meth:`NatsKvBucket._run_op` -- the reads, the
    writes and ``date_created`` -- and for a key listing's consumer create. A write refused for want
    of room, or for its size, gets its own type too (:func:`_refusal_for_its_room_or_size`), so a
    full bucket never reads as an outage. Other paths build their
    own error, each naming a remedy only it knows: the opens (:func:`open_kv_stream`,
    :func:`_bind_when_declared`, :func:`_live_stream_config`) name the declarer, or the remedy
    :func:`_failure_remedy` chooses for what the server answered, a key
    listing that ran out its bound names the consumer grant, and a key watch never raises a create
    failure at all. Those that classify an absence use the same predicate. ``cause`` is classified
    by type
    (:func:`~threetears.nats.raw_errors.is_bucket_not_found`), never by its message, and a
    ``KvBucketNotFoundError`` already raised further down -- a re-bind that found nothing -- keeps
    its type on the way out.

    :param message: the error's message, naming the bucket and the operation
    :ptype message: str
    :param bucket: fully-qualified bucket name
    :ptype bucket: str
    :param cause: the exception the KV call raised; the caller chains it with ``from``
    :ptype cause: BaseException
    :return: the error to raise
    :rtype: KvError
    """
    error: KvError
    if is_bucket_not_found(cause):
        error = KvBucketNotFoundError(message, bucket=bucket)
    else:
        refusal = _refusal_for_its_room_or_size(cause)
        error = KvError(message) if refusal is None else refusal(message, bucket=bucket)
    if isinstance(cause, APIError):
        error.server_error_code = api_err_code(cause)
    elif isinstance(cause, KvError):
        error.server_error_code = cause.server_error_code
    return error


def build_kv_stream_config(
    *,
    bucket: str,
    ttl_seconds: float,
    history: int,
    storage_type: StorageType,
    direct: bool | None,
    max_bytes: int | None = None,
    replicas: int | None = None,
    subject_delete_marker_ttl_seconds: int | None = None,
) -> StreamConfig:
    """build the JetStream stream shape that MAKES a stream a KV bucket.

    mirrors ``nats.js.client.JetStreamContext.create_key_value`` field for
    field, and exists because that method cannot express the whole shape the
    platform needs: it never sets ``allow_direct`` from anything but its own
    ``KeyValueConfig.direct``, it offers no reconcile for a bucket that already
    exists, and it drops the caller's config entirely on the "already exists"
    path.

    **mirroring, not enumerating.** a hand-kept list of fields goes stale
    silently and the symptom is not a config difference but a stream that stops
    being a bucket -- nats-py's ``key_value()`` validates
    ``max_msgs_per_subject >= 1`` and raises ``BadBucketError``, and everything
    else degrades even more quietly. ``test_kv_stream_shape_matches_nats_py``
    (integration) creates one bucket each way against a live broker and compares
    the resulting server-side stream configs, so drift in nats-py fails a test
    rather than a deployment.

    :param bucket: fully-qualified bucket name, namespace prefix included
    :ptype bucket: str
    :param ttl_seconds: per-entry expiry in seconds; ``0`` means never expire
    :ptype ttl_seconds: float
    :param history: per-key historical revision count
    :ptype history: int
    :param storage_type: JetStream storage backing the bucket
    :ptype storage_type: StorageType
    :param direct: request ``allow_direct``; ``None`` leaves the field unsent,
        so the server decides and no reconcile is attempted on it
    :ptype direct: bool | None
    :param max_bytes: the most bytes the bucket may hold, refusing a write past it (``discard: new``);
        ``None`` leaves it unbounded and asks nothing of a live bucket
    :ptype max_bytes: int | None
    :param replicas: how many servers hold the bucket; ``None`` creates it on one, as
        ``create_key_value`` does, and asks nothing of a live bucket
    :ptype replicas: int | None
    :param subject_delete_marker_ttl_seconds: turn on the server's limit markers: when a key's last
        message is removed by age -- a per-entry ``Nats-TTL`` running out, or the bucket's expiry -- the
        server writes a marker in its place (``Nats-Marker-Reason: MaxAge``), so a watcher is told the
        key went, and the marker itself lasts this many whole seconds (NATS ADR-43 "Limit Markers",
        ADR-48; what nats-py's ``KeyValueConfig.limit_marker_ttl`` sets). ``None`` (the default) leaves
        them off and asks nothing of a live bucket. At least one second; NATS server 2.11 or later.
        On a bucket keeping more than one revision per key the server also raises any shorter
        per-entry TTL to this one (ADR-43 "Restrictions"); with ``history=1`` it does not
    :ptype subject_delete_marker_ttl_seconds: int | None
    :return: stream config equivalent to what ``create_key_value`` would send
    :rtype: StreamConfig
    :raises ValueError: when ``subject_delete_marker_ttl_seconds`` is under one second, which the
        server refuses
    """
    if subject_delete_marker_ttl_seconds is not None and subject_delete_marker_ttl_seconds < _MIN_MARKER_TTL_SECONDS:
        raise ValueError(
            f"KV bucket {bucket!r}: subject_delete_marker_ttl_seconds must be at least {_MIN_MARKER_TTL_SECONDS} "
            f"second (NATS ADR-43: the server refuses a shorter marker lifetime), got "
            f"{subject_delete_marker_ttl_seconds!r}; pass None to leave limit markers off"
        )
    duplicate_window = _KV_DUPLICATE_WINDOW_SECONDS
    if ttl_seconds and ttl_seconds < duplicate_window:
        duplicate_window = ttl_seconds
    config = StreamConfig(
        name=kv_stream_name(bucket),
        description=None,
        subjects=[_KV_SUBJECT_TEMPLATE.format(bucket=bucket)],
        allow_direct=direct,
        # limit markers need roll-ups allowed and purges not denied (ADR-43 "Restrictions"); this shape always has
        # both, and _refuse_marker_ttl_without_its_needs below holds them should the shape ever change
        allow_rollup_hdrs=True,
        allow_msg_ttl=True,
        deny_delete=True,
        discard=DiscardPolicy.NEW,
        duplicate_window=duplicate_window,
        max_age=ttl_seconds,
        max_bytes=max_bytes,
        max_consumers=-1,
        # nats-py sends ``max_value_size`` here, which defaults to None and is
        # therefore omitted from the request. the StreamConfig default is -1, so
        # this has to be spelled out to match what create_key_value produces.
        max_msg_size=None,
        max_msgs=-1,
        max_msgs_per_subject=history,
        # unsent when not asked: the server creates the stream on one server, and a live bucket's
        # placement is no request of this caller's, so it is never reported as drift
        num_replicas=replicas,
        storage=storage_type,
        republish=None,
        # unsent when not asked: the server places no markers, and a live bucket's markers are no request of this
        # caller's. never 0: an unsent value is how "off" is said, and nothing here ever turns markers off
        subject_delete_marker_ttl=(
            float(subject_delete_marker_ttl_seconds) if subject_delete_marker_ttl_seconds is not None else None
        ),
    )
    _refuse_marker_ttl_without_its_needs(config, bucket=bucket)
    return config


def _refuse_marker_ttl_without_its_needs(config: StreamConfig, *, bucket: str) -> None:
    """refuse a stream shape asking for limit markers without the two settings the server needs for them.

    ADR-43 "Restrictions": ``AllowRollup`` must be true and ``DenyPurge`` false, or the server refuses the stream
    (err_code 10052, "subject delete marker cannot be set if roll-ups are disabled" / "roll-ups require the purge
    permission"). :func:`build_kv_stream_config` always builds both; this says so here, naming the fix, rather than
    as a server refusal at a declaration's create.

    :param config: the built stream shape
    :ptype config: StreamConfig
    :param bucket: the bucket's full name, for the error
    :ptype bucket: str
    :return: nothing
    :rtype: None
    :raises ValueError: when the shape asks for markers with roll-ups off or purges denied
    """
    if not config.subject_delete_marker_ttl:
        return
    if not config.allow_rollup_hdrs or config.deny_purge:
        raise ValueError(
            f"KV bucket {bucket!r} asks for limit markers (subject_delete_marker_ttl) with allow_rollup_hdrs="
            f"{config.allow_rollup_hdrs!r} and deny_purge={config.deny_purge!r}; NATS refuses markers unless "
            f"roll-ups are allowed and purges are not denied (ADR-43). build the shape with both"
        )


def _refuse_unapplied_marker_ttl(*, requested: StreamConfig, answered: Any, full_name: str, what: str) -> None:
    """refuse a create or update the server accepted without the limit markers it was asked for.

    A server older than 2.11 does not know ``subject_delete_marker_ttl`` (ADR-43 needs API level 1), and an
    unknown field is dropped rather than refused, so the create or update succeeds and the bucket places no
    markers: every watcher would then wait forever to hear of an expired key. The server's own answer carries
    the stream's config, so it is read here -- no extra request -- and a missing setting is raised, never left.

    :param requested: the config sent
    :ptype requested: StreamConfig
    :param answered: what ``add_stream`` / ``update_stream`` returned (a ``StreamInfo``)
    :ptype answered: Any
    :param full_name: the bucket's full name
    :ptype full_name: str
    :param what: the call, for the error (``"creating"``, ``"updating"``)
    :ptype what: str
    :return: nothing
    :rtype: None
    :raises KvError: when markers were asked for and the server's answer does not carry them
    """
    wanted = _normalised(_MARKER_TTL_FIELD, requested.subject_delete_marker_ttl)
    if not wanted:
        return
    live = getattr(answered, "config", None)
    if not isinstance(live, StreamConfig):
        # no StreamInfo to read (a caller's own JetStream double): nothing the server said to check
        return
    have = _normalised(_MARKER_TTL_FIELD, live.subject_delete_marker_ttl)
    if have != wanted:
        raise KvError(
            f"{what} KV bucket {full_name!r} with limit markers (subject_delete_marker_ttl={wanted:g}s) was accepted "
            f"but the server's answer carries subject_delete_marker_ttl={have:g}s: the server does not support them "
            f"(NATS server 2.11+, JetStream API level 1, ADR-43), so no watcher would be told a key expired. "
            f"upgrade the NATS server, or declare the bucket without subject_delete_marker_ttl"
        )


def kv_stream_differences(*, requested: StreamConfig, actual: StreamConfig) -> dict[str, tuple[Any, Any]]:
    """compare the fields a KV caller can request, ignoring the ones it cannot.

    a field the caller left unset (``None``) is not a request and is skipped:
    the server fills it and disagreeing with a value nobody asked for is noise.
    a live replica count at or above the one requested is not a difference either:
    a bucket's replicas are only ever raised.

    :param requested: config this process asked for
    :ptype requested: StreamConfig
    :param actual: config the server reports for the live stream
    :ptype actual: StreamConfig
    :return: field name -> ``(requested, actual)`` for every requested field the
        server does not match
    :rtype: dict[str, tuple[Any, Any]]
    """
    differences: dict[str, tuple[Any, Any]] = {}
    for field in REQUESTABLE_KV_STREAM_FIELDS:
        want = getattr(requested, field, None)
        if want is None:
            continue
        have = getattr(actual, field, None)
        if field == "num_replicas" and _normalised(field, have) >= _normalised(field, want):
            # never fewer servers than the bucket is live on: a count at or above the one asked is no drift
            continue
        if _normalised(field, want) != _normalised(field, have):
            differences[field] = (want, have)
    return differences


def _normalised(field: str, value: Any) -> Any:
    """map a stream-config value onto the form the server means by it.

    Two fields carry an "absent means something specific" encoding that a naive
    ``!=`` reads as drift: an unsent ``allow_direct`` IS false, and an unsent
    ``max_age`` IS zero (unlimited). Comparing the raw values would report a
    difference on every open of a bucket nats-py created, and the report would
    then be ignored -- which is how a real difference gets missed.

    :param field: the stream-config field name
    :ptype field: str
    :param value: the raw value from either side of the comparison
    :ptype value: Any
    :return: the value in its normalised form
    :rtype: Any
    """
    if field in ("allow_direct", "allow_msg_ttl"):
        return bool(value)
    if field in ("max_age", _MARKER_TTL_FIELD):
        # unset and zero both mean none: no bucket-wide expiry, no limit markers
        return float(value or 0.0)
    if field == "max_bytes":
        # unset, zero and -1 all mean unbounded
        return value if value is not None and value > 0 else -1
    if field == "num_replicas":
        # unset and zero both mean the server's one
        return value if value else 1
    return value


class KvStreamOpening(NamedTuple):
    """what one :func:`open_kv_stream` produced: the bound handle, and whether this call created the stream.

    ``created`` is the signal a declarer needs to know its bucket came back EMPTY: true when an
    owning declaration deleted the stream and created it again to change its storage, and -- for an
    open asked to ``detect_creation`` -- when a ``STREAM.INFO`` just before the create found the
    stream absent and the create then succeeded. JetStream's create is idempotent for an identical
    config, so a create that succeeds says nothing by itself about whether the stream was there; the
    lookup is what does. False for a bind, for a stream that was live (it survived, or another process
    put it back first), for a create nobody answered, and for an open that did not ask.

    :ivar kv: the bound nats-py KeyValue handle
    :ivar created: whether this call created the bucket's backing stream, empty
    """

    kv: KeyValue
    created: bool


async def open_kv_stream(
    *,
    js: Any,
    full_name: str,
    config: StreamConfig,
    create_if_missing: bool,
    timings: KvTimings = DEFAULT_KV_TIMINGS,
    owns_bucket: bool = False,
    drop_file_storage: bool = False,
    detect_creation: bool = False,
) -> KvStreamOpening:
    """create, reconcile or bind the JetStream stream behind a KV bucket.

    the two modes are the declarer's and the reader's, and they differ on what
    they do about a bucket that already carries a different config:

    - ``create_if_missing=True`` DECLARES. the stream is created when absent;
      when it exists carrying a different value for one of
      :data:`RECONCILED_KV_STREAM_FIELDS`, it is updated in place. drift on any
      other requested field is bound to as-is and logged at WARNING -- the
      previous behaviour dropped it with nothing above DEBUG -- unless the
      declarer ``owns_bucket``, when the whole requested shape is reconciled
      (:func:`reconcile_kv_stream`).
    - ``create_if_missing=False`` BINDS. a reader has no authority to change a
      shared bucket, so drift on the reconciled set raises
      :class:`~threetears.nats.errors.KvConfigMismatch`, which the L2 accessors
      deliberately do not catch. an ABSENT bucket is waited for, with bounded
      backoff, since only its declarer can create it (:func:`_bind_when_declared`).

    a create failure the server answered as "name in use" is reconciled; any
    other create failure falls through to the bind, and when the bind fails too
    the remedy is :func:`_failure_remedy`'s, chosen from what the server
    answered -- only a failure nothing answered names the grant.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name, namespace prefix included
    :ptype full_name: str
    :param config: the KV stream shape from :func:`build_kv_stream_config`
    :ptype config: StreamConfig
    :param create_if_missing: declare the bucket when absent, rather than bind
    :ptype create_if_missing: bool
    :param timings: how long a bind waits for an absent bucket's declarer, and how it paces itself
    :ptype timings: KvTimings
    :param owns_bucket: this declarer is the ONE owner of the bucket's whole shape, so drift on
        any requested field is reconciled -- in place where JetStream allows it, by deleting and
        recreating the stream where it does not -- rather than reported and left. only a
        declaration of a memory-storage bucket may own it
    :ptype owns_bucket: bool
    :param drop_file_storage: the owner may recreate a bucket it finds live on FILE storage,
        dropping entries a NATS restart would have kept. without it such a bucket is refused
        (:func:`reconcile_kv_stream`). only with ``owns_bucket``
    :ptype drop_file_storage: bool
    :param detect_creation: look the stream up (one ``STREAM.INFO``) before a declaring create, so
        ``created`` can say whether this call made it. a self-heal re-open whose declarer refills
        the bucket asks; a declaration does not, as its caller fills a bucket it just declared
    :ptype detect_creation: bool
    :return: the bound nats-py KeyValue handle, and whether this call created the stream (empty)
    :rtype: KvStreamOpening
    :raises ValueError: ``owns_bucket`` on a bind-only open, which has no authority over the bucket,
        or on a bucket declared on file storage, whose contents are not ephemeral; or
        ``drop_file_storage`` without ``owns_bucket``
    :raises StreamSubjectsOverlapError: a different stream already owns ``$KV.{bucket}.>``
    :raises KvConfigMismatch: bind-only open found drift on the reconciled set, or an owner found
        the bucket live on file storage without ``drop_file_storage``
    :raises KvError: creation or binding failed, or the lookup ``detect_creation`` asked for failed
        for a reason other than the stream's absence
    """
    _refuse_unownable_kv_bucket(
        full_name=full_name,
        owns_bucket=owns_bucket,
        create_if_missing=create_if_missing,
        storage="file" if config.storage == StorageType.FILE else "memory",
        drop_file_storage=drop_file_storage,
    )
    if not create_if_missing:
        return KvStreamOpening(
            kv=await _bind_kv_stream(js=js, full_name=full_name, config=config, timings=timings), created=False
        )

    absent_before = False
    if detect_creation:
        try:
            await _live_stream_config(js=js, full_name=full_name, stream=config.name)
        except KvBucketNotFoundError:
            # NOSILENT: the answer itself -- the stream is absent, so a create that succeeds made it
            absent_before = True
    add_exc: Exception | None = None
    created = False
    try:
        answered = await js.add_stream(config)
        _refuse_unapplied_marker_ttl(requested=config, answered=answered, full_name=full_name, what="creating")
    except _NATS_CALL_FAILURES as exc:  # classified below, never swallowed
        _raise_if_subjects_overlap(exc, full_name=full_name, config=config)
        if getattr(exc, "err_code", None) != _JS_ERR_STREAM_NAME_IN_USE:
            # name-in-use is the expected answer for an existing bucket and is reconciled below; anything
            # else is a create that failed, absorbed by falling through to the bind
            contain(exc, log=log, what=f"JetStream KV stream {full_name} was not created; binding instead")
        add_exc = exc
    if add_exc is None:
        created = absent_before
        log.info(
            "JetStream KV bucket declared (created when absent; an identical live stream is left as it is)",
            extra={"extra_data": {"bucket": full_name, "allow_direct": config.allow_direct, "created": created}},
        )
    elif getattr(add_exc, "err_code", None) == _JS_ERR_STREAM_NAME_IN_USE:
        created = await reconcile_kv_stream(
            js=js,
            full_name=full_name,
            config=config,
            owns_bucket=owns_bucket,
            drop_file_storage=drop_file_storage,
        )
        if owns_bucket:
            # an owner's reconcile may have deleted and recreated the stream, and a second owner
            # declaring at the same moment may delete it again between that create and this bind,
            # creating it again a moment later. a single bind would report that window as a bucket
            # this principal could not create -- the wrong remedy for a bucket that is coming back
            # -- so the bind waits for the declarer, as every binder does.
            return KvStreamOpening(
                kv=await _bind_when_declared(js=js, full_name=full_name, timings=timings), created=created
            )
    # else: the create failed for any other reason -- unanswered (a permissions refusal, or an
    # unreachable broker), or answered with an error of its own (an offline stream, a capacity
    # limit). None of those is reconcilable, and falling through to update_stream would only fail
    # again, turning one deadline into two. Fall through to the bind instead: a bucket this
    # principal may read but not create binds fine, and when the bind fails too the remedy is
    # chosen by _failure_remedy from what the server answered.
    kv: KeyValue
    try:
        kv = await js.key_value(full_name)
    except _NATS_CALL_FAILURES as bind_exc:
        if is_bucket_not_found(bind_exc):
            # the server ANSWERED the bind: the bucket is absent, so the create before it is the call
            # that decides the remedy -- unanswered, it is the shape a principal refused STREAM.CREATE
            # produces; answered, the server's own error says why it did not create the bucket.
            raise KvBucketNotFoundError(
                f"open KV bucket failed: bucket={full_name} does not exist and this principal could not "
                f"create it: create={add_exc!r}: {add_exc} bind={bind_exc!r}. "
                f"{_failure_remedy(add_exc, full_name=full_name, answered=_ANSWERED_NOT_A_GRANT)}",
                bucket=full_name,
            ) from bind_exc
        raise KvError(
            f"open KV bucket failed: bucket={full_name}: create={add_exc!r}: {add_exc} bind={bind_exc!r}: {bind_exc}. "
            f"{_failure_remedy(bind_exc, full_name=full_name, answered=_ANSWERED_NOT_A_GRANT)}"
        ) from bind_exc
    return KvStreamOpening(kv=kv, created=created)


async def _bind_when_declared(*, js: Any, full_name: str, timings: KvTimings) -> KeyValue:
    """bind a KV bucket, waiting with bounded backoff while it is absent.

    **Absent and refused are two different answers, and only one is worth waiting for.** A bucket
    that does not exist is ANSWERED -- the server replies not-found -- and for a process that only
    binds, that means its declarer has not declared it yet; the hub re-declares every pod bucket
    when it reconnects after a broker restart, so waiting is what recovers. A bucket this principal
    may not read is NEVER answered: the request dies on its deadline, and no amount of waiting grants
    it, so that failure is raised at once.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param timings: the wait for the declarer and the pace of the binds within it
    :ptype timings: KvTimings
    :return: bound nats-py KeyValue handle
    :rtype: KeyValue
    :raises KvBucketNotFoundError: the bucket stayed absent for
        :attr:`KvTimings.bind_wait_for_declarer_seconds`
    :raises KvError: the bind failed for any other reason
    """
    binds = 1

    def _absent_again(exc: Exception, attempt: int, pause: float) -> None:
        nonlocal binds
        del exc, pause
        binds = attempt + 1
        if attempt == 1:
            log.warning(
                "KV bucket %s does not exist yet; waiting up to %gs for its declarer to declare it",
                full_name,
                timings.bind_wait_for_declarer_seconds,
                extra={"extra_data": {"bucket": full_name}},
            )

    try:
        kv: KeyValue = await retry_bounded(
            lambda: js.key_value(full_name),
            retry_on=is_bucket_not_found,
            first_delay=timings.bind_retry_first_delay_seconds,
            max_delay=timings.bind_retry_max_delay_seconds,
            deadline_seconds=timings.bind_wait_for_declarer_seconds,
            on_retry=_absent_again,
        )
    except _NATS_CALL_FAILURES as exc:
        if is_bucket_not_found(exc):
            raise KvBucketNotFoundError(
                f"bind KV bucket failed: bucket={full_name} does not exist, and its declarer did not "
                f"declare it within {timings.bind_wait_for_declarer_seconds:g}s ({binds} binds). this process "
                f"only binds it; the declaring identity (the hub, for every pod bucket) creates it at "
                f"startup and after every NATS reconnect -- check that it is running and connected.",
                bucket=full_name,
            ) from exc
        # Hedged: an unanswered bind is what a refused one looks like, and what an unreachable
        # broker looks like too.
        raise KvError(
            f"bind KV bucket failed: bucket={full_name}: {exc}. "
            f"{_failure_remedy(exc, full_name=full_name, answered=_ANSWERED_NOT_A_GRANT, certain=False)}"
        ) from exc
    if binds > 1:
        log.info(
            "KV bucket %s bound once its declarer declared it",
            full_name,
            extra={"extra_data": {"bucket": full_name, "binds": binds}},
        )
    return kv


async def _bind_kv_stream(*, js: Any, full_name: str, config: StreamConfig, timings: KvTimings) -> KeyValue:
    """bind to an existing KV bucket, refusing one whose reconciled config differs.

    A bucket that is ABSENT is waited for (:func:`_bind_when_declared`): a process that only binds
    never creates one, so it waits for the declarer rather than failing the first time it looks.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param config: the config this reader requires
    :ptype config: StreamConfig
    :param timings: the wait for an absent bucket's declarer
    :ptype timings: KvTimings
    :return: bound nats-py KeyValue handle
    :rtype: KeyValue
    :raises KvConfigMismatch: the live bucket differs on the reconciled field set
    :raises KvError: binding failed
    """
    kv = await _bind_when_declared(js=js, full_name=full_name, timings=timings)
    if any(getattr(config, field, None) is not None for field in _BIND_REFUSED_KV_STREAM_FIELDS):
        live = await _live_stream_config(js=js, full_name=full_name, stream=config.name)
        drift = {
            field: value
            for field, value in kv_stream_differences(requested=config, actual=live).items()
            if field in _BIND_REFUSED_KV_STREAM_FIELDS
        }
        if drift:
            raise KvConfigMismatch(
                f"KV bucket {full_name!r} is live with a configuration this process refuses to run "
                f"against: {_render_differences(drift)}. this process opened the bucket read-only "
                f"(create_if_missing=False), so it cannot reconcile it. the DECLARING identity -- "
                f"the one that calls ensure_kv_bucket at startup -- must run first and reconcile "
                f"the bucket, or the bucket must be recreated with the declared configuration."
            )
    return kv


async def _entry_ttl_for_bound_bucket(*, js: Any, full_name: str, ttl: timedelta) -> timedelta | None:
    """the per-entry lifetime a BIND-only opener must write with, so its entries still expire.

    A bucket's TTL is a property of its stream, set by whoever CREATES it. A pod never creates
    one: the hub declares every bucket a pod binds, uniformly, with no bucket-wide expiry and
    per-entry TTLs allowed -- because the hub cannot know which lifetime each primitive a pod runs
    over its bucket wants. The opener still knows. So a bind-only open that asks for ``ttl`` on a
    bucket with no bucket-wide expiry carries ``ttl`` onto every entry it writes instead, and its
    entries expire exactly as they would in a bucket created with that TTL.

    Anything else is refused rather than bound: a live bucket-wide expiry that differs from the
    request would expire this opener's entries early or late -- a quota count forgotten, a
    replay nonce remembered past its window, a credential outliving its lifetime -- with nothing
    to say so.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param ttl: the lifetime this opener wants every entry to have
    :ptype ttl: timedelta
    :return: ``None`` when the live bucket already expires entries at ``ttl``, else ``ttl`` itself
        as the default per-entry lifetime
    :rtype: timedelta | None
    :raises KvConfigMismatch: when the live bucket expires entries at another age, or has no
        bucket-wide expiry and refuses per-entry TTLs
    :raises KvError: when the live configuration cannot be read
    """
    live = await _live_stream_config(js=js, full_name=full_name, stream=kv_stream_name(full_name))
    requested = float(int(ttl.total_seconds()))
    live_age = float(_normalised("max_age", live.max_age))
    entry_ttl: timedelta | None = None
    if live_age == requested:
        log.debug(
            "KV bucket bound with the bucket-wide lifetime it asked for", extra={"extra_data": {"bucket": full_name}}
        )
    elif live_age != 0.0:
        raise KvConfigMismatch(
            f"KV bucket {full_name!r} expires entries after {live_age:g}s and this process opened it "
            f"read-only (create_if_missing=False) expecting {requested:g}s; its entries would expire at "
            f"the wrong age. the bucket's declarer (the hub) must create it with no bucket-wide expiry, "
            f"so each opener's entries carry their own lifetime; a bucket created earlier with one keeps "
            f"it until that declarer declares it with ensure_kv_bucket(ttl=None, owns_bucket=True), "
            f"which removes it in place."
        )
    elif not live.allow_msg_ttl:
        raise KvConfigMismatch(
            f"KV bucket {full_name!r} has no bucket-wide expiry and refuses per-entry TTLs "
            f"(allow_msg_ttl is off), so this read-only opener cannot give its entries the {requested:g}s "
            f"lifetime it needs. the declarer (the hub) must reconcile the bucket with allow_msg_ttl."
        )
    else:
        entry_ttl = ttl
        log.info(
            "KV bucket bound with a per-entry lifetime standing in for a bucket-wide one",
            extra={"extra_data": {"bucket": full_name, "entry_ttl_seconds": requested}},
        )
    return entry_ttl


async def reconcile_kv_stream(
    *,
    js: Any,
    full_name: str,
    config: StreamConfig,
    owns_bucket: bool = False,
    drop_file_storage: bool = False,
) -> bool:
    """bring a live KV stream to its declaration, or say loudly which request was dropped.

    the declaring half of :func:`open_kv_stream`, run when the create found the stream live with
    another configuration; also run by :class:`~threetears.nats.NatsClient`'s restoration after a
    reconnect for a bucket whose declarer owns it, so the restoration declares the same shape the
    declaration did.

    the previous opener bound to whatever existed and logged the fact at DEBUG,
    so a bucket carrying somebody else's config was indistinguishable from one
    carrying yours. everything outside :data:`RECONCILED_KV_STREAM_FIELDS` is
    still bound to as-is -- reconciling every field would let two declarers with
    different requests fight over one bucket -- but it is now reported at
    WARNING rather than dropped in silence.

    **a declarer that owns the bucket** (``owns_bucket=True``) has nobody to fight, so the whole
    requested shape is reconciled:

    - drift JetStream can update on a live stream (:data:`_OWNED_IN_PLACE_KV_STREAM_FIELDS`:
      ``max_age``, the history) is updated in place with the rest, logged at INFO naming the old and
      new values. the duplicate window comes with ``max_age``, because JetStream refuses a window
      longer than it.
    - drift JetStream refuses to update (:data:`_OWNED_RECREATE_KV_STREAM_FIELDS`: the storage) is
      reconciled by deleting the backing stream and creating it again with the declared config,
      logged at WARNING naming the bucket, the old and new values, and that its entries were
      dropped. an owner always declares MEMORY, so the bucket it finds is live on FILE, and a
      restart does NOT wipe a file bucket: its entries survive one, so dropping them is a loss no
      restart would cause. the recreate therefore needs a second, explicit opt-in,
      ``drop_file_storage=True``, by which the caller states the bucket's contents are disposable;
      without it the bucket is refused with :class:`~threetears.nats.errors.KvConfigMismatch`
      and left untouched, entries and all.

    **two owners may declare at once** (two replicas of the declaring service). a delete of a stream
    a concurrent owner already deleted is not an error; a create that finds the name taken re-reads
    the live config, and a bucket that now carries the declared storage is a concurrent owner's
    finished recreate -- it is never deleted a second time, and anything else it differs on is
    reconciled in place.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param config: the config this process asked for
    :ptype config: StreamConfig
    :param owns_bucket: this declarer is the one owner of the bucket's whole shape, so drift on
        every requested field is reconciled rather than reported and left
    :ptype owns_bucket: bool
    :param drop_file_storage: the owner may recreate a bucket it finds live on file storage,
        dropping entries that would have survived a restart; only meaningful with ``owns_bucket``
    :ptype drop_file_storage: bool
    :return: whether THIS call deleted the stream and created it again, empty -- an owner's storage
        reconcile; ``False`` when it was reconciled in place, left as it is, or recreated by a
        concurrent owner
    :rtype: bool
    :raises KvConfigMismatch: an owner found the bucket live on file storage and was not given
        ``drop_file_storage``; the bucket is left as it is
    :raises KvError: the live config could not be read, or the update, delete or create was refused,
        or a concurrent process recreated the bucket with a storage other than the declared one
    :raises StreamSubjectsOverlapError: a recreate found the bucket's subjects owned by another stream
    """
    try:
        live = await _live_stream_config(js=js, full_name=full_name, stream=config.name)
    except KvBucketNotFoundError:
        if not owns_bucket:
            raise
        # an owner's create found the name taken, and the stream is gone by the time it reads it: a concurrent
        # owner deleted it to recreate it, and is between its delete and its create. the bucket is coming back,
        # so this owner creates it with the declared shape -- or, when the other owner's create lands first,
        # re-reads it and reconciles what it finds
        created, live = await _create_owned_after_concurrent_delete(js=js, full_name=full_name, config=config)
        if created:
            return True
    differences = kv_stream_differences(requested=config, actual=live)
    recreated = False
    if owns_bucket and any(field in differences for field in _OWNED_RECREATE_KV_STREAM_FIELDS):
        if live.storage == StorageType.FILE and not drop_file_storage:
            raise KvConfigMismatch(
                f"KV bucket {full_name!r} is live on file storage and its owner declares it on "
                f"{_storage_label(config.storage)}. JetStream cannot change a live stream's storage, so "
                f"reconciling it means deleting the bucket and every entry in it -- entries a NATS "
                f"restart would have kept -- and this declaration was not told it may. it is left as it "
                f"is. if its contents are disposable, declare it with "
                f"ensure_kv_bucket(owns_bucket=True, drop_file_storage=True) once; otherwise migrate "
                f"its entries first."
            )
        # created again on no fewer servers than it was live on: replicas are only ever raised
        if _normalised("num_replicas", live.num_replicas) > _normalised("num_replicas", config.num_replicas):
            config = dataclasses.replace(config, num_replicas=live.num_replicas)
        live, recreated = await _recreate_owned_kv_stream(
            js=js, full_name=full_name, config=config, differences=differences
        )
        differences = kv_stream_differences(requested=config, actual=live)
    reconciled_fields = RECONCILED_KV_STREAM_FIELDS + (_OWNED_IN_PLACE_KV_STREAM_FIELDS if owns_bucket else ())
    if not owns_bucket and _normalised(_MARKER_TTL_FIELD, live.subject_delete_marker_ttl):
        # enable-only for a declarer that does not own the bucket: markers already on are some declarer's choice,
        # and changing their lifetime is the owner's alone, so a second declarer asking for another one is
        # reported (below), never applied -- two declarers would otherwise rewrite it on every open
        reconciled_fields = tuple(field for field in reconciled_fields if field != _MARKER_TTL_FIELD)
    await _reconcile_in_place(
        js=js,
        full_name=full_name,
        config=config,
        live=live,
        differences=differences,
        reconciled_fields=reconciled_fields,
    )
    return recreated


async def _create_owned_after_concurrent_delete(
    *, js: Any, full_name: str, config: StreamConfig
) -> tuple[bool, StreamConfig]:
    """create an owned bucket a concurrent owner deleted mid-recreate, or read the one its create made.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param config: the declared config
    :ptype config: StreamConfig
    :return: whether this call created the stream, and the stream's config (the declared one when it did, the
        live one the concurrent owner's create made when it did not)
    :rtype: tuple[bool, StreamConfig]
    :raises KvError: the create was refused for any reason but the name being taken again
    :raises StreamSubjectsOverlapError: another stream owns the bucket's subjects
    """
    created = True
    live = config
    try:
        answered = await js.add_stream(config)
        _refuse_unapplied_marker_ttl(requested=config, answered=answered, full_name=full_name, what="creating")
    except _NATS_CALL_FAILURES as exc:
        _raise_if_subjects_overlap(exc, full_name=full_name, config=config)
        if getattr(exc, "err_code", None) != _JS_ERR_STREAM_NAME_IN_USE:
            raise _kv_error(
                f"declaring KV bucket {full_name!r} failed: a concurrent declarer deleted its stream to recreate "
                f"it, and creating it here was refused: {exc}. {_refusal_remedy(exc, full_name=full_name)}",
                bucket=full_name,
                cause=exc,
            ) from exc
        # the concurrent owner's create landed first: its bucket is the one that stands, reconciled from here
        created = False
        live = await _live_stream_config(js=js, full_name=full_name, stream=config.name)
    log.info(
        "JetStream KV bucket was mid-recreate by a concurrent declarer when this declarer read it",
        extra={"extra_data": {"bucket": full_name, "created_here": created}},
    )
    return created, live


async def _recreate_owned_kv_stream(
    *, js: Any, full_name: str, config: StreamConfig, differences: dict[str, tuple[Any, Any]]
) -> tuple[StreamConfig, bool]:
    """delete an owned bucket's backing stream and create it again with the declared config.

    Only for drift JetStream will not update on a live stream (:data:`_OWNED_RECREATE_KV_STREAM_FIELDS`),
    only for an owner, and -- for a bucket live on file storage -- only with the caller's explicit
    ``drop_file_storage``, which :func:`reconcile_kv_stream` checks before calling this. Safe against
    a concurrent owner doing the same: a stream it already deleted is not an error, and a name it
    already took again is re-read rather than deleted again.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param config: the declared config
    :ptype config: StreamConfig
    :param differences: the live drift that called for the recreate, for the log
    :ptype differences: dict[str, tuple[Any, Any]]
    :return: the stream's config once it carries the declared storage -- the declared one when this
        call created it, the live one when a concurrent owner did -- and whether this call created it
    :rtype: tuple[StreamConfig, bool]
    :raises KvError: the delete or create was refused, or a concurrent process recreated the bucket
        with a storage other than the declared one
    :raises StreamSubjectsOverlapError: another stream owns the bucket's subjects
    """
    recreated = {field: value for field, value in differences.items() if field in _OWNED_RECREATE_KV_STREAM_FIELDS}
    try:
        await js.delete_stream(config.name)
    except _NATS_CALL_FAILURES as exc:
        if not is_bucket_not_found(exc):
            raise _kv_error(
                f"recreating KV bucket {full_name!r} failed: deleting its stream was refused: {exc}. it is "
                f"live with {_render_differences(recreated)}, which JetStream cannot change in place. "
                f"{_refusal_remedy(exc, full_name=full_name)}",
                bucket=full_name,
                cause=exc,
            ) from exc
        # answered "not found": a concurrent owner deleted it first, and is recreating it.
        log.debug(
            "JetStream KV bucket's stream was already deleted by a concurrent declarer",
            extra={"extra_data": {"bucket": full_name}},
        )
    result = config
    try:
        answered = await js.add_stream(config)
        _refuse_unapplied_marker_ttl(requested=config, answered=answered, full_name=full_name, what="recreating")
    except _NATS_CALL_FAILURES as exc:
        _raise_if_subjects_overlap(exc, full_name=full_name, config=config)
        if getattr(exc, "err_code", None) != _JS_ERR_STREAM_NAME_IN_USE:
            raise _kv_error(
                f"recreating KV bucket {full_name!r} failed: its stream was deleted and creating it again "
                f"was refused: {exc}. {_refusal_remedy(exc, full_name=full_name)}",
                bucket=full_name,
                cause=exc,
            ) from exc
        # a concurrent owner created it between this delete and this create. its recreate is the
        # one that stands: re-read it, and never delete a freshly correct bucket a second time.
        result = await _live_stream_config(js=js, full_name=full_name, stream=config.name)
        still = {
            field: value
            for field, value in kv_stream_differences(requested=config, actual=result).items()
            if field in _OWNED_RECREATE_KV_STREAM_FIELDS
        }
        if still:
            raise KvError(
                f"recreating KV bucket {full_name!r} failed: between this declarer's delete and its create, "
                f"another process created the bucket again with {_render_differences(still)}. this "
                f"declaration does not delete it again, which two disagreeing declarers would do forever; "
                f"find the process that declares {full_name!r} with another shape -- this bucket should "
                f"have one declarer -- and the next declaration will reconcile it."
            )
        log.info(
            "JetStream KV bucket was recreated with its declared configuration by a concurrent declarer",
            extra={"extra_data": {"bucket": full_name, "recreated": _render_differences(recreated)}},
        )
        return result, False
    log.warning(
        "JetStream KV bucket %s recreated with its declared configuration (%s); JetStream cannot change "
        "that on a live stream, so its stream was deleted and created again and every entry it held was "
        "dropped",
        full_name,
        _render_differences(recreated),
        extra={
            "extra_data": {"bucket": full_name, "recreated": _render_differences(recreated), "entries_dropped": True}
        },
    )
    return result, True


async def _reconcile_in_place(
    *,
    js: Any,
    full_name: str,
    config: StreamConfig,
    live: StreamConfig,
    differences: dict[str, tuple[Any, Any]],
    reconciled_fields: tuple[str, ...],
) -> None:
    """update the reconciled fields of a live KV stream in place, reporting every other difference.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param config: the declared config
    :ptype config: StreamConfig
    :param live: the stream's live config
    :ptype live: StreamConfig
    :param differences: requested-versus-live drift, from :func:`kv_stream_differences`
    :ptype differences: dict[str, tuple[Any, Any]]
    :param reconciled_fields: the fields this declaration updates in place
    :ptype reconciled_fields: tuple[str, ...]
    :return: nothing
    :rtype: None
    :raises KvError: the update was refused
    """
    reconcilable = {field: value for field, value in differences.items() if field in reconciled_fields}
    dropped = {field: value for field, value in differences.items() if field not in reconciled_fields}
    if dropped:
        remedy = ""
        if any(field in dropped for field in _OWNED_IN_PLACE_KV_STREAM_FIELDS + _OWNED_RECREATE_KV_STREAM_FIELDS):
            remedy = (
                " -- the bucket's expiry, history and storage are reconciled only by a declarer that owns "
                "the bucket; when this declarer is its only one, declare it with "
                "ensure_kv_bucket(owns_bucket=True)"
            )
        log.warning(
            "JetStream KV bucket bound to an existing stream whose configuration differs from the "
            "requested one; the requested values were NOT applied: bucket=%s %s%s",
            full_name,
            _render_differences(dropped),
            remedy,
            extra={"extra_data": {"bucket": full_name, "dropped": _render_differences(dropped)}},
        )
    if reconcilable:
        # Built from the LIVE config with only the reconciled fields changed. Sending the
        # requested config would also ask for every other difference, and some of those the
        # server refuses to change at all: a legacy file-backed bucket opened by a declarer that
        # asks for memory would fail the whole update over storage, and with it the in-place
        # enable this update exists for.
        changes: dict[str, Any] = {field: want for field, (want, _have) in reconcilable.items()}
        if "max_age" in changes:
            # the window the declared shape carries (build_kv_stream_config): the server refuses a
            # duplicate window longer than a non-zero max_age, so the old window cannot stay.
            changes["duplicate_window"] = config.duplicate_window
        update = dataclasses.replace(live, **changes)
        try:
            answered = await js.update_stream(update)
            _refuse_unapplied_marker_ttl(requested=update, answered=answered, full_name=full_name, what="updating")
        except _NATS_CALL_FAILURES as exc:
            raise _kv_error(
                f"reconciling KV bucket {full_name!r} failed: {exc}. it is live with "
                f"{_render_differences(reconcilable)} and this principal could not update it. "
                f"{_refusal_remedy(exc, full_name=full_name)}",
                bucket=full_name,
                cause=exc,
            ) from exc
        log.info(
            "JetStream KV bucket reconciled in place",
            extra={"extra_data": {"bucket": full_name, "applied": _render_differences(reconcilable)}},
        )
    elif not dropped:
        log.debug(
            "JetStream KV bucket bound (already existed)",
            extra={"extra_data": {"bucket": full_name}},
        )


def _refusal_remedy(exc: BaseException, *, full_name: str) -> str:
    """what to do about a stream-management call that failed, read from whether the server answered.

    A principal may be granted ``STREAM.CREATE`` and refused ``STREAM.UPDATE`` or ``STREAM.DELETE``
    -- exactly the shape a pod's grant has -- and an ungranted request is never answered: it arrives
    as a deadline, so the remedy is the grant. A refusal the server ANSWERED, with its own error
    code, is never that: it names a configuration the server will not accept, and the grant remedy
    would send an operator the wrong way.

    :param exc: what the call raised
    :ptype exc: BaseException
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :return: the remedy sentence for the error message
    :rtype: str
    """
    return _failure_remedy(
        exc,
        full_name=full_name,
        answered="the server refused it itself, so the declared configuration is one it will not apply",
    )


def _is_stream_temporarily_unavailable(exc: BaseException | None) -> bool:
    """whether the server answered that the bucket's stream cannot serve right now.

    Classified by nats-py's exception TYPE and the server's error CODE, never by message text:

    - an :class:`~nats.js.errors.APIError` carrying a code in
      :data:`_JS_ERR_STREAM_TEMPORARILY_UNAVAILABLE` -- the server's own JSON error body, which
      nats-py raises through ``APIError.from_error``;
    - a :class:`~nats.js.errors.ServiceUnavailableError` carrying NO code -- what nats-py raises
      for a JetStream API request nothing answered with no responders (``JetStreamManager.
      _api_request`` converts the core ``NoRespondersError``), and for a reply whose only content
      is a 503 status: JetStream is not serving yet, the shape of a broker mid-restart. A 503 that
      DOES carry a code is the server naming a specific condition, and is judged by that code.

    A deadline is not here: an unanswered request is what a missing grant looks like, and stays
    the grant's (:func:`~threetears.nats.diagnostics.kv_timeout_remedy`).

    :param exc: what the KV call raised, or ``None``
    :ptype exc: BaseException | None
    :return: ``True`` when the stream is temporarily unavailable
    :rtype: bool
    """
    return isinstance(exc, APIError) and (
        api_err_code(exc) in _JS_ERR_STREAM_TEMPORARILY_UNAVAILABLE
        or (isinstance(exc, ServiceUnavailableError) and api_err_code(exc) is None)
    )


def _failure_remedy(exc: BaseException | None, *, full_name: str, answered: str, certain: bool = True) -> str:
    """the remedy for a KV call that failed, chosen by whether a missing grant can be its cause: the ONE owner.

    Every site in this module that names a remedy for a failure reads it from here, because the grant
    remedy is right for only one of three shapes -- given for a NATS restart's ``stream is offline``,
    it tells the operator to grant a bucket the principal already holds:

    - **the stream is temporarily unavailable** (:func:`_is_stream_temporarily_unavailable`): the
      server answered, the condition ends on its own, and nothing needs granting;
    - **the server answered with any other error code**: an answer is never a missing grant, so the
      caller's own ``answered`` sentence says what the code does mean at that site;
    - **nothing answered** (a deadline, a dropped connection): the shape a refused request takes,
      so the grant is named -- as the cause, or as the leading candidate when ``certain`` is false.

    :param exc: what the KV call raised; ``None`` where nothing was raised to read, which is no answer
    :ptype exc: BaseException | None
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param answered: the remedy for an answered error that is not an outage, specific to the site
    :ptype answered: str
    :param certain: whether an unanswered failure is certainly the grant, or only most likely
        (:func:`~threetears.nats.diagnostics.kv_grant_remedy`)
    :ptype certain: bool
    :return: the remedy sentence for the error message
    :rtype: str
    """
    remedy = kv_grant_remedy(full_name, certain=certain)
    if _is_stream_temporarily_unavailable(exc):
        remedy = (
            f"This is NOT a missing grant: the server answered that KV bucket {full_name!r}'s stream is "
            f"temporarily unavailable -- what a NATS restart or rolling update looks like while the "
            f"stream's replicas recover and a leader is elected. It recovers on its own, and the next "
            f"operation retries; nothing needs granting. Only if it persists well past the restart, "
            f"look at the stream itself (`nats stream info {kv_stream_name(full_name)}`) and the "
            f"JetStream cluster's health."
        )
    elif getattr(exc, "err_code", None) is not None:
        remedy = answered
    return remedy


def _refuse_unownable_kv_bucket(
    *, full_name: str, owns_bucket: bool, create_if_missing: bool, storage: str, drop_file_storage: bool = False
) -> None:
    """refuse an ownership of a bucket that no open may claim.

    Only a declaration may own a bucket: a bind-only open has no authority over it. Only a MEMORY
    bucket may be owned, because a bucket declared on file storage was declared durable on purpose.
    And ``drop_file_storage`` -- permission to drop a live file bucket's entries -- means nothing
    without ownership, so asking for it alone is refused rather than ignored.

    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param owns_bucket: whether the open claims ownership
    :ptype owns_bucket: bool
    :param create_if_missing: whether the open declares
    :ptype create_if_missing: bool
    :param storage: the declared storage, ``"memory"`` or ``"file"``
    :ptype storage: str
    :param drop_file_storage: whether the open may drop a live file bucket's entries
    :ptype drop_file_storage: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when the open claims an ownership, or a permission, it may not have
    """
    if drop_file_storage and not owns_bucket:
        raise ValueError(
            f"KV bucket {full_name!r}: drop_file_storage=True needs owns_bucket=True -- only the bucket's "
            f"owner may recreate it"
        )
    if not owns_bucket:
        return
    if not create_if_missing:
        raise ValueError(
            f"KV bucket {full_name!r}: owns_bucket=True needs create_if_missing=True -- only the bucket's "
            f"declarer may own it, and a bind-only open declares nothing"
        )
    if storage != "memory":
        raise ValueError(
            f"KV bucket {full_name!r}: owns_bucket=True needs storage='memory' -- an owner reconciles "
            f"storage drift by deleting the stream and its entries, which is safe only for a bucket whose "
            f"contents are ephemeral by design"
        )


async def _live_stream_config(*, js: Any, full_name: str, stream: str | None) -> StreamConfig:
    """read the server's config for a KV bucket's backing stream.

    wraps the lookup so a failed ``STREAM.INFO`` leaves the opener as a typed
    :class:`KvError` carrying the remedy :func:`_failure_remedy` chooses, rather
    than as whatever nats-py happened to raise.

    :param js: connected JetStream context
    :ptype js: Any
    :param full_name: fully-qualified bucket name, for the message
    :ptype full_name: str
    :param stream: the backing stream's name
    :ptype stream: str | None
    :return: the live stream config
    :rtype: StreamConfig
    :raises KvBucketNotFoundError: the server answered that the stream does not exist
    :raises KvError: the lookup failed for any other reason
    """
    try:
        info = await js.stream_info(stream)
    except _NATS_CALL_FAILURES as exc:
        if is_bucket_not_found(exc):
            # answered: the stream is gone, which no grant would fix.
            raise KvBucketNotFoundError(
                f"reading the live configuration of KV bucket {full_name!r} failed: it does not exist ({exc})",
                bucket=full_name,
            ) from exc
        raise KvError(
            f"reading the live configuration of KV bucket {full_name!r} failed: {exc}. "
            f"{_failure_remedy(exc, full_name=full_name, answered=_ANSWERED_NOT_A_GRANT)}"
        ) from exc
    config: StreamConfig = info.config
    return config


def _raise_if_subjects_overlap(exc: Exception, *, full_name: str, config: StreamConfig) -> None:
    """re-raise a subjects-overlap add failure as its own typed error.

    a subject belongs to exactly one stream, so this names a DIFFERENT stream
    squatting the bucket's subject tree. updating ``KV_{bucket}`` cannot fix it
    and would report a confusing not-found instead.

    :param exc: the exception ``add_stream`` raised
    :ptype exc: Exception
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param config: the config that was refused
    :ptype config: StreamConfig
    :return: nothing
    :rtype: None
    :raises StreamSubjectsOverlapError: when ``exc`` is the overlap refusal
    """
    if getattr(exc, "err_code", None) != _JS_ERR_SUBJECTS_OVERLAP and "subjects overlap" not in str(exc).lower():
        return
    raise StreamSubjectsOverlapError(
        f"cannot create KV bucket {full_name!r} over subjects {config.subjects}: they overlap "
        f"subjects already claimed by a different stream on this NATS account (a subject belongs "
        f"to exactly one stream). the usual cause is another connection using the wrong subject "
        f"namespace; resolve the conflicting stream or correct the namespace."
    ) from exc


def _storage_label(storage: StorageType | None) -> str:
    """name a stream's storage as a caller declares it.

    :param storage: the stream config's storage; ``None`` is the server's default, file
    :ptype storage: StorageType | None
    :return: ``"memory"`` or ``"file"``
    :rtype: str
    """
    return "memory" if storage == StorageType.MEMORY else "file"


def _render_differences(differences: dict[str, tuple[Any, Any]]) -> str:
    """format a drift map for a log line or an exception message.

    :param differences: field name -> ``(requested, actual)``
    :ptype differences: dict[str, tuple[Any, Any]]
    :return: human-readable one-line summary
    :rtype: str
    """
    return ", ".join(
        f"{field}: requested={want!r} live={have!r}" for field, (want, have) in sorted(differences.items())
    )


@runtime_checkable
class KvStreamClient(Protocol):
    """What a bucket holds its client for: the slice of :class:`~threetears.nats.NatsClient` that
    :meth:`NatsKvBucket.open`, the bucket's own operations and its key watches use.

    The bucket binds a nats-py KV handle through the client's current connection (``raw``), runs its
    stream and consumer calls on a JetStream context (``jetstream_context``), re-binds when ``raw`` has
    moved to a successor connection, and asks ``is_closed`` whether a watch's closed connection means
    the client itself is gone; listing its keys and removal markers asks the stream's subjects with a raw
    request (``request_raw``). A caller that opens a bucket by its full name types its client by this
    (with whatever other slices it uses) rather than by the whole client.
    """

    @property
    def raw(self) -> _NatsPyClient: ...

    @property
    def is_closed(self) -> bool: ...

    def jetstream_context(self) -> Any: ...

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta = ...) -> bytes: ...


class _KvHandleBinding(NamedTuple):
    """what one open of a bucket produces, before it is put on a :class:`NatsKvBucket`.

    :ivar kv: the nats-py handle
    :ivar entry_ttl: the per-entry TTL a bind-only open stamps on its writes, or ``None``
    :ivar bound_to: the connection the handle was bound through
    :ivar created: whether this open created the bucket's stream, empty (:class:`KvStreamOpening`)
    """

    kv: KeyValue
    entry_ttl: timedelta | None
    bound_to: Any
    created: bool


async def _bind_kv_handle(
    *,
    client: KvStreamClient,
    full_name: str,
    ttl: timedelta | None,
    storage: str,
    create_if_missing: bool,
    history: int,
    direct: bool | None,
    timings: KvTimings,
    owns_bucket: bool = False,
    drop_file_storage: bool = False,
    detect_creation: bool = False,
    max_bytes: int | None = None,
    replicas: int | None = None,
    subject_delete_marker_ttl: timedelta | None = None,
) -> _KvHandleBinding:
    """open, create or reconcile a bucket and return the handle it yields.

    The one opener behind :meth:`NatsKvBucket.open`, which wraps the result in a new bucket, and
    :meth:`NatsKvBucket._reopen`, which refreshes an existing bucket in place with it.

    :param client: connected wrapper client
    :ptype client: KvStreamClient
    :param full_name: fully-qualified bucket name
    :ptype full_name: str
    :param ttl: TTL for entries; ``None`` for no expiry
    :ptype ttl: timedelta | None
    :param storage: ``"file"`` or ``"memory"``
    :ptype storage: str
    :param create_if_missing: create (and reconcile) bucket rather than bind read-only
    :ptype create_if_missing: bool
    :param history: per-key historical revision count
    :ptype history: int
    :param direct: request ``allow_direct`` on the backing stream; ``None`` neither requests nor compares it
    :ptype direct: bool | None
    :param timings: the bucket's deadlines, of which a bind uses the wait for its declarer
    :ptype timings: KvTimings
    :param owns_bucket: the declarer owns the bucket's whole shape and reconciles every requested
        field (:func:`reconcile_kv_stream`); only with ``create_if_missing`` on memory storage
    :ptype owns_bucket: bool
    :param drop_file_storage: the owner may recreate a bucket it finds live on file storage,
        dropping entries a NATS restart would have kept; only with ``owns_bucket``
    :ptype drop_file_storage: bool
    :param detect_creation: look the stream up before a declaring create, so the binding can say
        whether this open created it (:func:`open_kv_stream`)
    :ptype detect_creation: bool
    :param max_bytes: the bucket's byte bound, or ``None`` for none
    :ptype max_bytes: int | None
    :param replicas: how many servers hold the bucket, or ``None`` to ask nothing of its placement
    :ptype replicas: int | None
    :param subject_delete_marker_ttl: the lifetime of the markers the server places when a key goes by age
        (:func:`build_kv_stream_config`), or ``None`` to ask for none
    :ptype subject_delete_marker_ttl: timedelta | None
    :return: the handle, its per-entry TTL, the connection it was bound through, and whether this
        open created the bucket's stream
    :rtype: _KvHandleBinding
    :raises ValueError: if ``owns_bucket`` is asked of a bind-only open or a file bucket, or
        ``drop_file_storage`` without ``owns_bucket``, or the marker lifetime is under one second
    :raises KvError: if bucket creation or binding fails
    :raises KvConfigMismatch: if a bind-only open finds a reconciled field differing, or an owner
        finds the bucket live on file storage without ``drop_file_storage``
    :raises StreamSubjectsOverlapError: if a different stream owns the bucket's subjects
    """
    # the connection is read with the context, with no await between, so the handle records
    # the connection it was actually bound on even when a renewal lands while it opens.
    bound_to = client.raw
    js = client.jetstream_context()
    storage_type = StorageType.FILE if storage == "file" else StorageType.MEMORY
    ttl_seconds = int(ttl.total_seconds()) if ttl is not None else 0

    opening = await open_kv_stream(
        js=js,
        full_name=full_name,
        config=build_kv_stream_config(
            bucket=full_name,
            ttl_seconds=ttl_seconds,
            history=history,
            storage_type=storage_type,
            direct=direct,
            max_bytes=max_bytes,
            replicas=replicas,
            subject_delete_marker_ttl_seconds=marker_ttl_seconds(subject_delete_marker_ttl),
        ),
        create_if_missing=create_if_missing,
        timings=timings,
        owns_bucket=owns_bucket,
        drop_file_storage=drop_file_storage,
        detect_creation=detect_creation,
    )
    entry_ttl: timedelta | None = None
    if not create_if_missing and ttl is not None and ttl_seconds > 0:
        entry_ttl = await _entry_ttl_for_bound_bucket(js=js, full_name=full_name, ttl=ttl)
    return _KvHandleBinding(kv=opening.kv, entry_ttl=entry_ttl, bound_to=bound_to, created=opening.created)


class ReconnectSignal:
    """told of each reconnect of a client's current connection; hands each key watch a future for the next one.

    :class:`threetears.nats.NatsClient` owns one, fires it from its reconnect hook, and gives it to every bucket it
    opens. A key watch takes the future when it creates a consumer and ends that consumer when it resolves, so the
    replacement redelivers each watched key's latest message: nothing heard on a timer or by asking, and the future
    resolves once for every watch waiting on it.

    **Why a watch needs it.** Its consumer acknowledges nothing (``AckPolicy.NONE``): a message the server pushed
    while the connection was down is counted delivered and never sent again. A blip shorter than the consumer's
    inactivity threshold keeps the consumer, and its heartbeats resume, so the missed-heartbeat replacement never
    runs and the watcher would never hear of a key that changed -- or expired -- in the gap.

    **It also knows every live watch, so a credential renewal can move them.** A renewal opens a successor connection
    and retires the old one (:meth:`threetears.nats.NatsClient.renew_connection`). A watch's consumer pushes to an
    inbox subscribed on one connection; left there, the watch would hear nothing from the old connection's drain
    until it noticed the close, which nats-py reports only when its wait for a frame runs out -- up to three
    heartbeats (about 14 s with the default heartbeat, at every renewal). So the renewal subscribes each watch's
    inbox on the successor too (:meth:`move_watches_onto`), before it makes the successor current, and later moves
    the watch onto it (:class:`KeyWatchMove`): the same consumer keeps delivering, to a listener on both connections
    and then on the successor, and the watch takes each delivery once, by the consumer's delivery number.
    """

    __slots__ = ("_next", "_watches")

    def __init__(self) -> None:
        self._next: asyncio.Future[None] | None = None
        #: the live watch consumers a renewal moves; replaced whole, so the renewal's walk never sees it change
        self._watches: frozenset[_KeyWatchConsumer] = frozenset()

    def watching(self, consumer: _KeyWatchConsumer) -> None:
        """count ``consumer`` among the live watches a renewal moves.

        :param consumer: a key watch's freshly created consumer
        :ptype consumer: _KeyWatchConsumer
        :return: nothing
        :rtype: None
        """
        self._watches = self._watches | {consumer}

    def unwatched(self, consumer: _KeyWatchConsumer) -> None:
        """stop counting ``consumer``: its watch ended or replaced it.

        :param consumer: the consumer being closed
        :ptype consumer: _KeyWatchConsumer
        :return: nothing
        :rtype: None
        """
        self._watches = self._watches - {consumer}

    async def move_watches_onto(self, connection: _NatsPyClient, moves: list[KeyWatchMove]) -> None:
        """subscribe every live watch's inbox on a renewal's successor connection, recording each in ``moves``.

        The first half of each move, made before the successor becomes current: from its ``SUB`` the consumer's
        deliveries reach the successor as well as the old connection, so something is always listening. Each is
        appended as it is made, so a subscribe that raises part way leaves ``moves`` naming every inbox the
        renewal has to give up again.

        :param connection: the successor nats-py connection
        :ptype connection: nats.aio.client.Client
        :param moves: where each subscribed watch is recorded, for :meth:`KeyWatchMove.move_to` or
            :meth:`KeyWatchMove.give_up`
        :ptype moves: list[KeyWatchMove]
        :return: nothing
        :rtype: None
        :raises Exception: whatever subscribing on the successor raised
        """
        for consumer in self._watches:
            # sender-posture: own-consumer -- each watch's own inbox, where an update counts only with its own ack reply
            incoming = await consumer.subscribe_on(connection)
            if incoming is not None:
                moves.append(KeyWatchMove(consumer, incoming))

    def next_reconnect(self) -> asyncio.Future[None]:
        """the future the next reconnect resolves; every caller before it gets the same one.

        :return: a future, resolved with ``None`` at the next reconnect
        :rtype: asyncio.Future[None]
        """
        pending = self._next
        if pending is None or pending.done():
            pending = asyncio.get_running_loop().create_future()
            self._next = pending
        return pending

    def reconnected(self) -> None:
        """resolve the pending future: the connection just reconnected.

        :return: nothing
        :rtype: None
        """
        pending, self._next = self._next, None
        if pending is not None and not pending.done():
            pending.set_result(None)


class KeyWatchMove:
    """one key watch's inbox, subscribed on a credential renewal's successor, to be moved there or given up.

    Made by :meth:`ReconnectSignal.move_watches_onto`. The renewal calls :meth:`move_to` once the successor is
    current, as it moves each plain subscription (``Subscription.move_to``), and :meth:`give_up` when it will not
    complete.

    :param consumer: the watch's consumer
    :ptype consumer: _KeyWatchConsumer
    :param incoming: its inbox's subscription on the successor
    :ptype incoming: nats.aio.subscription.Subscription
    """

    __slots__ = ("_consumer", "_incoming")

    def __init__(self, consumer: _KeyWatchConsumer, incoming: _NatsSubscription) -> None:
        self._consumer = consumer
        self._incoming = incoming

    def move_to(self, *, hold: float) -> asyncio.Task[None]:
        """move the watch onto the successor once ``hold`` is over, in the background.

        The old inbox stays subscribed for ``hold`` -- the same hold a plain subscription's old half keeps in its
        group -- so a delivery the server matched to the old connection alone, before the successor's interest
        reached it, still lands there. Then the watch takes what the old inbox holds and reads the successor's from
        there on (:meth:`_KeyWatchConsumer.move`).

        :param hold: seconds the old inbox stays subscribed beside the successor's
        :ptype hold: float
        :return: the task; the renewal retires the old connection only after it
        :rtype: asyncio.Task[None]
        """
        return asyncio.create_task(
            self._consumer.move(self._incoming, hold=hold), name=f"nats-key-watch-handover:{self._consumer.name}"
        )

    async def give_up(self) -> None:
        """drop the successor's inbox subscription of a renewal that will not complete; the watch reads on as it was.

        :return: nothing
        :rtype: None
        """
        await self._consumer.give_up(self._incoming)


@dataclasses.dataclass(frozen=True, slots=True)
class AgedMarkerPurge:
    """what one page of :meth:`NatsKvBucket.purge_aged_removal_markers` read and purged.

    :ivar read: the messages the page read, the one that stopped it included
    :ivar purged: the removal markers stored before the cutoff that it purged (without ``apply``, found)
    :ivar oldest_marker: when the oldest of those markers was stored; ``None`` when the page found none
    :ivar next_sequence: the stream sequence the next page starts at. Every message below it the page read
        is a value it kept or a marker it purged, and a marker is never written below a sequence already read
        (a delete appends), so a walk resumed here misses no marker the cutoff covers
    :ivar done: the page reached the end of the stream or a message stored at or after the cutoff, past which
        every message is younger; ``False`` when it stopped at its message budget with more left to read
    """

    read: int
    purged: int
    oldest_marker: datetime | None
    next_sequence: int
    done: bool


class NatsKvBucket:
    """one JetStream KV bucket.

    instances are produced by :meth:`NatsClient.kv_bucket`; the bare
    constructor is internal. instances are reusable for the client's
    lifetime; do not cache across client recreations.

    :param client: connected wrapper client owning this bucket
    :ptype client: KvStreamClient
    :param full_name: fully-qualified bucket name (``{namespace}-{suffix}``)
    :ptype full_name: str
    :param kv: underlying nats-py KeyValue handle
    :ptype kv: KeyValue
    :param ttl: configured time-to-live, or ``None`` for no expiry
    :ptype ttl: timedelta | None
    :param bound_to: the client's nats-py connection ``kv`` was bound through, which the handle
        follows across a credential renewal; ``None`` for a handle the client does not move
    :ptype bound_to: Any
    :param timings: the deadlines its operations and re-binds run under
    :ptype timings: KvTimings
    :param owns_bucket: the declaration this handle was opened by owns the bucket's whole shape,
        which a self-heal re-open declares again
    :ptype owns_bucket: bool
    :param drop_file_storage: the owner may recreate a bucket it finds live on file storage,
        dropping entries a NATS restart would have kept; only with ``owns_bucket``
    :ptype drop_file_storage: bool
    :param on_recreated: called, with no arguments, each time a self-heal re-open of this handle
        CREATED the bucket's stream -- it had vanished and came back empty. The declaring client
        passes it to learn that the declaration owes its bucket a refill; ``None`` for a handle
        nobody refills
    :ptype on_recreated: Callable[[], None] | None
    :param max_bytes: the bucket's byte bound as declared, kept for a self-heal re-open; ``None``
        for none
    :ptype max_bytes: int | None
    :param replicas: how many servers hold the bucket as declared, kept for a self-heal re-open;
        ``None`` for not asked
    :ptype replicas: int | None
    :param subject_delete_marker_ttl: the lifetime of the server's limit markers as declared, kept for a
        self-heal re-open; ``None`` for not asked
    :ptype subject_delete_marker_ttl: timedelta | None
    :param reconnects: told of every reconnect of the client's connection, so each key watch catches up after one;
        ``None`` for a handle no client tells
    :ptype reconnects: ReconnectSignal | None
    """

    __slots__ = (
        "_bound_to",
        "_client",
        "_create_if_missing",
        "_direct",
        "_drop_file_storage",
        "_entry_ttl",
        "_full_name",
        "_history",
        "_kv",
        "_marker_ttl",
        "_max_bytes",
        "_on_recreated",
        "_owns_bucket",
        "_reconnects",
        "_replicas",
        "_storage",
        "_timings",
        "_ttl",
    )

    def __init__(
        self,
        *,
        client: KvStreamClient,
        full_name: str,
        kv: KeyValue,
        ttl: timedelta | None,
        storage: str = "memory",
        create_if_missing: bool = True,
        history: int = 1,
        direct: bool | None = None,
        entry_ttl: timedelta | None = None,
        bound_to: Any = None,
        timings: KvTimings = DEFAULT_KV_TIMINGS,
        owns_bucket: bool = False,
        drop_file_storage: bool = False,
        on_recreated: Callable[[], None] | None = None,
        max_bytes: int | None = None,
        replicas: int | None = None,
        subject_delete_marker_ttl: timedelta | None = None,
        reconnects: ReconnectSignal | None = None,
    ) -> None:
        self._client = client
        # each key watch ends its consumer at the client's next reconnect and catches up (ReconnectSignal); None for a
        # handle no client tells, whose watches replace a consumer only when it goes quiet or the server ends it
        self._reconnects = reconnects
        # retained for self-heal with the rest of the shape: a re-open that forgot it would recreate a wiped
        # memory bucket with no limit markers, and every watcher of it would stop hearing that a key expired
        self._marker_ttl = subject_delete_marker_ttl
        # retained for self-heal with the bound: a re-open that forgot it would recreate a
        # replicated bucket on one server, and lose it with that server
        self._replicas = replicas
        # retained for self-heal, as ``direct`` is: a re-open that forgot it would recreate the bucket
        # unbounded, and one pod could then fill the server's memory store through it
        self._max_bytes = max_bytes
        self._timings = timings
        self._full_name = full_name
        self._kv = kv
        # the nats-py connection ``kv`` issues its operations on. a credential renewal replaces the
        # client's connection and later retires this one, so every operation first checks it is
        # still the current one (:meth:`_follow_connection`). :meth:`open` -- the only way the
        # client builds a bucket -- always records it; ``None`` is a handle built around a caller's
        # own KeyValue, which is not the client's to move.
        self._bound_to = bound_to
        self._ttl = ttl
        # Retained for self-heal: if the underlying stream/bucket vanishes (a NATS restart
        # on ephemeral storage wipes JetStream), an op can re-open the bucket with its
        # original config and retry instead of failing forever on a dead cached handle.
        self._storage = storage
        self._create_if_missing = create_if_missing
        self._history = history
        # Retained for the same reason, and load-bearing for security rather than
        # for shape: a re-open that forgot ``direct`` would recreate the wiped
        # bucket with allow_direct unset, silently putting every read back on the
        # body-carried form no key-scoped grant can constrain.
        self._direct = direct
        # Retained for the same self-heal: a re-open that forgot it would bind a bucket another
        # process put back first with its own shape -- an expiry, a storage -- and every bind-only
        # opener asking for a per-entry lifetime would be refused until this process restarted.
        self._owns_bucket = owns_bucket
        # with it: the permission to drop a live file bucket, which a self-heal re-open needs as much
        # as the declaration did.
        self._drop_file_storage = drop_file_storage
        # the lifetime every write carries when its caller names none: a bind-only open's stand-in
        # for a bucket-wide TTL the declarer did not set (``_entry_ttl_for_bound_bucket``).
        self._entry_ttl = entry_ttl
        # told when a self-heal re-open created the stream: the bucket came back empty, and only its
        # declarer knows what belongs in it (NatsClient.ensure_kv_bucket's ``on_restored``).
        self._on_recreated = on_recreated

    @property
    def name(self) -> str:
        """fully-qualified bucket name (with namespace prefix).

        :return: bucket name as registered with JetStream
        :rtype: str
        """
        return self._full_name

    @property
    def ttl(self) -> timedelta | None:
        """configured time-to-live for entries in this bucket.

        :return: TTL or ``None`` for no expiry
        :rtype: timedelta | None
        """
        return self._ttl

    # ------------------------------------------------------------------
    # opener (internal — used by NatsClient.kv_bucket)
    # ------------------------------------------------------------------

    @classmethod
    async def open(
        cls,
        *,
        client: KvStreamClient,
        full_name: str,
        ttl: timedelta | None,
        storage: str,
        create_if_missing: bool,
        history: int,
        direct: bool | None = None,
        timings: KvTimings = DEFAULT_KV_TIMINGS,
        owns_bucket: bool = False,
        drop_file_storage: bool = False,
        on_recreated: Callable[[], None] | None = None,
        max_bytes: int | None = None,
        replicas: int | None = None,
        subject_delete_marker_ttl: timedelta | None = None,
        reconnects: ReconnectSignal | None = None,
    ) -> NatsKvBucket:
        """open, create or reconcile a JetStream KV bucket.

        called by :meth:`NatsClient.kv_bucket` and
        :meth:`NatsClient.ensure_kv_bucket`. excluded from
        ``threetears.nats.__all__`` because callers should not bypass
        the client's bucket cache; the public path is the client.

        the create branch goes through :func:`open_kv_stream` rather than
        ``js.create_key_value``, and that matters most for :meth:`_reopen`:
        after a NATS restart wipes JetStream, a re-open on
        ``create_key_value`` would silently recreate the bucket with
        ``allow_direct`` unset -- putting every read back on the body-carried
        form and racing whatever startup hook reconciles it.

        :param client: connected wrapper client
        :ptype client: KvStreamClient
        :param full_name: fully-qualified bucket name
        :ptype full_name: str
        :param ttl: TTL for entries; ``None`` for no expiry
        :ptype ttl: timedelta | None
        :param storage: ``"file"`` or ``"memory"``
        :ptype storage: str
        :param create_if_missing: create (and reconcile) bucket rather than bind read-only
        :ptype create_if_missing: bool
        :param history: per-key historical revision count
        :ptype history: int
        :param direct: request ``allow_direct`` on the backing stream; ``None``
            neither requests nor compares it
        :ptype direct: bool | None
        :param timings: the deadlines the bucket's operations and binds run under
        :ptype timings: KvTimings
        :param owns_bucket: the declarer owns the bucket's whole shape and reconciles every
            requested field (:func:`reconcile_kv_stream`), here and on every self-heal re-open. only
            :meth:`NatsClient.ensure_kv_bucket` passes it
        :ptype owns_bucket: bool
        :param drop_file_storage: the owner may recreate a bucket it finds live on file storage,
            dropping entries a NATS restart would have kept; only with ``owns_bucket``
        :ptype drop_file_storage: bool
        :param on_recreated: called each time a later self-heal re-open of the handle creates the
            bucket's stream. NOT called for this open: a declaration that creates its bucket is
            answered by the handle it gets back. only :meth:`NatsClient.ensure_kv_bucket` passes it
        :ptype on_recreated: Callable[[], None] | None
        :param max_bytes: the bucket's byte bound; ``None`` for none. only a declaring open sets it
        :ptype max_bytes: int | None
        :param replicas: how many servers hold the bucket; ``None`` asks nothing of its placement.
            only a declaring open sets it
        :ptype replicas: int | None
        :param subject_delete_marker_ttl: turn on the server's limit markers with this lifetime
            (:func:`build_kv_stream_config`); ``None`` asks for none. only a declaring open sets it
        :ptype subject_delete_marker_ttl: timedelta | None
        :param reconnects: the client's reconnect signal, which every key watch on the handle follows
        :ptype reconnects: ReconnectSignal | None
        :return: ready bucket
        :rtype: NatsKvBucket
        :raises ValueError: if ``owns_bucket`` is asked of a bind-only open or a file bucket, or
            ``drop_file_storage`` without ``owns_bucket``
        :raises KvBucketNotFoundError: if the bucket does not exist -- a bind-only open once its wait for
            the declarer is spent, or a declaring open whose create was not answered
        :raises KvError: if bucket creation or binding fails for any other reason
        :raises KvConfigMismatch: if a bind-only open finds a reconciled field differing, or a
            bucket-wide expiry that would expire its entries at the wrong age; or if an owner finds
            the bucket live on file storage without ``drop_file_storage``
        :raises StreamSubjectsOverlapError: if a different stream owns the bucket's subjects
        """
        binding = await _bind_kv_handle(
            client=client,
            full_name=full_name,
            ttl=ttl,
            storage=storage,
            create_if_missing=create_if_missing,
            history=history,
            direct=direct,
            timings=timings,
            owns_bucket=owns_bucket,
            drop_file_storage=drop_file_storage,
            max_bytes=max_bytes,
            replicas=replicas,
            subject_delete_marker_ttl=subject_delete_marker_ttl,
        )
        return cls(
            client=client,
            full_name=full_name,
            kv=binding.kv,
            ttl=ttl,
            storage=storage,
            create_if_missing=create_if_missing,
            history=history,
            direct=direct,
            entry_ttl=binding.entry_ttl,
            bound_to=binding.bound_to,
            timings=timings,
            owns_bucket=owns_bucket,
            drop_file_storage=drop_file_storage,
            on_recreated=on_recreated,
            max_bytes=max_bytes,
            replicas=replicas,
            subject_delete_marker_ttl=subject_delete_marker_ttl,
            reconnects=reconnects,
        )

    # ------------------------------------------------------------------
    # self-heal
    # ------------------------------------------------------------------

    async def _reopen(self) -> None:
        """Rebind ``self._kv`` after the underlying stream/bucket vanished.

        A single-node NATS restart on ephemeral JetStream storage wipes every stream and
        KV bucket. The client caches this bucket handle, so without a re-open every op on
        it fails forever ("nats: no response from stream") until the process restarts --
        which is what silenced the wake scheduler in production. Re-running the opener with
        the bucket's original config recreates the bucket (when ``create_if_missing``) and
        refreshes the handle in place, so the cached bucket self-heals; no client-cache
        flush is needed because the same object is mutated.

        ``direct`` rides along with the rest of the stored config, so a self-heal
        recreates the bucket with the same ``allow_direct`` it was declared with
        rather than with the field unset. so does ``owns_bucket``: a bucket another
        process put back first, with an expiry or storage of its own, is reconciled
        to the declared shape rather than bound as-is.

        a re-open that CREATED the stream tells ``on_recreated``: the bucket is back
        but empty, and this is the one place that learns so on a path no reconnect
        runs -- a put after a wipe, or the first operation after a move to a
        successor connection. a handle given one looks the stream up before the
        create, since a create that succeeds does not say whether the stream was
        already there.

        :return: nothing
        :rtype: None
        :raises KvError: if the bucket could not be created or bound again
        """
        binding = await _bind_kv_handle(
            client=self._client,
            full_name=self._full_name,
            ttl=self._ttl,
            storage=self._storage,
            create_if_missing=self._create_if_missing,
            history=self._history,
            direct=self._direct,
            timings=self._timings,
            owns_bucket=self._owns_bucket,
            drop_file_storage=self._drop_file_storage,
            detect_creation=self._on_recreated is not None,
            max_bytes=self._max_bytes,
            replicas=self._replicas,
            subject_delete_marker_ttl=self._marker_ttl,
        )
        self._kv = binding.kv
        self._entry_ttl = binding.entry_ttl
        self._bound_to = binding.bound_to
        if binding.created and self._on_recreated is not None:
            self._on_recreated()

    async def _follow_connection(self) -> None:
        """rebind the handle when a credential renewal has replaced the connection it was bound on.

        The nats-py handle issues every operation on the connection it was bound through, and a
        renewal retires that connection once the work it carries has finished. Rebinding before
        the next operation moves the bucket without an operation ever failing on the retired
        connection. A bind is one ``STREAM.INFO``, which every principal that opened the bucket
        holds, and it changes nothing about the bucket -- unlike :meth:`_reopen`, which declares.

        :return: nothing
        :rtype: None
        :raises Exception: when the bind fails; :meth:`_run_with_reopen` treats it as the transport
            failure it is
        """
        if self._bound_to is None:
            return
        current = self._client.raw
        if current is self._bound_to:
            return
        js = self._client.jetstream_context()
        self._kv = await self._bounded(lambda: js.key_value(self._full_name))
        self._bound_to = current

    async def _run_with_reopen(self, op: Any, *, passthrough: tuple[type[BaseException], ...]) -> Any:
        """Run a KV op; on a TRANSPORT failure, re-open the bucket once and retry.

        ``passthrough`` exceptions (KeyNotFound / CAS-mismatch) are normal control flow and
        are re-raised immediately -- only an unexpected failure (a vanished stream, a
        transient transport error) triggers the single re-open + retry. A second failure
        propagates to the caller's ``KvError`` wrap. A value over the server's ``max_payload`` is
        not a transport failure and is never retried: nothing about the second attempt is smaller.
        """
        try:
            await self._follow_connection()
            return await self._bounded(op)
        except passthrough:
            raise
        except _NatsMaxPayloadError:
            # An oversized value is refused client-side, before anything leaves the process, against
            # the max_payload the server advertised. Re-opening the bucket changes neither number,
            # so the retry could only fail the same way after a second round trip and a misleading
            # "transport error" line. The caller's KvError wrap still names it.
            raise
        except PublishTimeoutError:
            # A wedged operation is not a vanished bucket. Re-opening runs another KV call
            # against the same unresponsive broker, so the retry wedges too -- one deadline
            # becomes two, and the caller waits twice as long to learn the same thing.
            #
            # Logged here rather than left to the caller because the deadline is where the
            # ambiguity lives: an ungranted bucket and a dead broker produce the identical
            # timeout, and only this frame knows which bucket to name in the fix.
            #
            # Rate-limited per bucket. The remedy is long and it is the same remedy every
            # time; the condition that produces it produces one per operation, for as long
            # as it lasts. Emitting it unthrottled would bury the diagnosis inside its own
            # repetitions -- the failure the caller still hits every time is the raised
            # PublishTimeoutError, not this line.
            self._log_timeout_remedy()
            raise
        except KeyNotFoundError, KeyDeletedError:
            # A key's absence is the server's answer about the key, never a transport failure: a re-open finds the
            # same bucket and the same absence, after a misleading "transport error" line. An operation that expects
            # it passes it through; one that does not gets it as its KvError, without the re-open.
            raise
        except _NATS_CALL_FAILURES as exc:  # transport failure: self-heal once, then let it surface
            if _refusal_for_its_room_or_size(exc) is not None:
                # a full bucket, an exhausted server or a value over the stream's size limit: the
                # server ANSWERED, and answers the same after a re-open. The caller's KvError wrap
                # gives it its type.
                raise
            contain(
                exc, log=log, what="KV operation failed on a transport error; reopening the bucket and retrying once"
            )
            await self._reopen()
            return await self._bounded(op)

    async def _run_op(self, op: Any, *, passthrough: tuple[type[BaseException], ...], failure: str) -> Any:
        """Run a KV op through :meth:`_run_with_reopen` and translate what it raises: the ONE owner.

        Every operation's failure leaves through here, so a rule about what a caller sees is applied
        once rather than in each operation's own ``except`` chain -- the refusal arm this module once
        had to add to nine methods, one at a time, is that rule:

        - ``passthrough`` exceptions are the operation's own documented outcomes (a missing key, a
          lost compare-and-swap), raised unchanged for the operation to turn into its result;
        - an open's refusals (:data:`_OPEN_REFUSALS`) are raised as themselves, never as a
          ``KvError`` the L2 accessors would catch and degrade;
        - anything else becomes the typed error :func:`_kv_error` builds, chained to its cause.

        :param op: builds the KV coroutine to run
        :ptype op: Any
        :param passthrough: exceptions the operation handles itself
        :ptype passthrough: tuple[type[BaseException], ...]
        :param failure: what failed, naming the operation and the bucket; the cause is appended
        :ptype failure: str
        :return: whatever the operation returned
        :rtype: Any
        :raises KvError: on any failure that is neither passed through nor an open's refusal
        """
        try:
            return await self._run_with_reopen(op, passthrough=passthrough)
        except passthrough:
            raise
        except _OPEN_REFUSALS:
            # NOSILENT: re-raised as itself -- a refusal the re-bind found is not a KvError
            raise
        except _OPERATION_FAILURES as exc:
            raise _kv_error(f"{failure}: {exc}", bucket=self._full_name, cause=exc) from exc

    def _log_timeout_remedy(self) -> None:
        """Emit the ungranted-bucket-or-dead-broker remedy, at most once per window per bucket.

        :return: nothing
        :rtype: None
        """
        global _last_timeout_remedy_log
        now = time.monotonic()
        last = _last_timeout_remedy_log.get(self._full_name)
        # ABSENCE means never logged, not ``0.0``. ``time.monotonic()`` is time since
        # BOOT on Linux, so on a freshly-started machine it is a small number and
        # ``now - 0.0`` is under the interval -- which suppressed the FIRST remedy for
        # the first five minutes of a process's life, exactly when a missing grant is
        # most likely to be the thing that is wrong. It reads as correct on any
        # long-lived developer machine and fails only where it matters.
        if last is not None and now - last < self._timings.timeout_remedy_log_interval_seconds:
            log.debug("KV operation timed out on %s (remedy already logged)", self._full_name)
            return
        _last_timeout_remedy_log = MappingProxyType({**_last_timeout_remedy_log, self._full_name: now})
        log.error(kv_timeout_remedy(self._full_name), extra={"extra_data": {"bucket": self._full_name}})

    async def _bounded(self, op: Any) -> Any:
        """Run one KV op under a deadline the operation cannot swallow.

        **Every KV operation reaches the broker through the same path a JetStream publish
        does**, and that path discards ``CancelledError`` (see
        :mod:`threetears.nats._publish`). So an unresponsive broker hangs a KV call forever
        and the caller's own ``asyncio.wait_for`` cannot break it -- the identical defect
        that froze a downstream fleet through ``jetstream_publish``, at a different call
        site. ``KeyValue.put`` is literally ``await self._js.publish(...)`` with no timeout.

        This matters most for :func:`~threetears.core.coordination.nats_distributed_lock`,
        which is KV-backed: a wedged renewal or release holds the lock for the length of
        the wedge, so ONE stuck pod blocks every other pod's turn at it.

        :param op: builds the KV coroutine to run
        :ptype op: Any
        :return: whatever the operation returned
        :rtype: Any
        :raises PublishTimeoutError: the operation blew its deadline or ignored cancellation
        """
        return await run_bounded(
            op, timeout=self._timings.op_timeout_seconds, what=f"kv operation on {self._full_name}"
        )

    # ------------------------------------------------------------------
    # operations
    # ------------------------------------------------------------------

    async def get(self, *, key: str) -> bytes | None:
        """get value for a key.

        returns ``None`` on miss. transport failures raise
        :class:`KvError`.

        :param key: key to read
        :ptype key: str
        :return: stored bytes or ``None`` if absent
        :rtype: bytes | None
        :raises KvError: on transport failure
        """
        try:
            entry = await self._run_op(
                lambda: self._kv.get(key),
                passthrough=(KeyNotFoundError,),
                failure=f"KV get failed: bucket={self._full_name} key={key}",
            )
        except KeyNotFoundError:
            # NOSILENT: a miss is this method's documented result, reported to the caller as None
            return None
        return bytes(entry.value) if entry.value is not None else None

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        """get value + revision for CAS read-modify-write.

        :param key: key to read
        :ptype key: str
        :return: tuple of (value bytes, revision) or ``None`` if absent
        :rtype: tuple[bytes, int] | None
        :raises KvError: on transport failure
        """
        try:
            entry = await self._run_op(
                lambda: self._kv.get(key),
                passthrough=(KeyNotFoundError,),
                failure=f"KV get_entry failed: bucket={self._full_name} key={key}",
            )
        except KeyNotFoundError:
            # NOSILENT: a miss is this method's documented result, reported to the caller as None
            return None
        if entry.value is None or entry.revision is None:
            return None
        return (bytes(entry.value), int(entry.revision))

    async def get_latest(self, *, key: str) -> tuple[bytes | None, int]:
        """the key's latest message: its value, and its revision even when that message is a deletion.

        :meth:`get_entry` answers "is there a live value" and reports a deleted key as absent,
        dropping the revision of the deletion marker. That revision is what a writer needs to
        write ONLY IF NOTHING HAS HAPPENED to the key since it looked: an :meth:`update` at the
        revision this returns lands only while the key's history is unchanged, where
        :meth:`create` would also land over a deletion made in between. A read that seeds a value
        from another tier depends on exactly that difference.

        :param key: key to read
        :ptype key: str
        :return: ``(value, revision)`` for a live value; ``(None, revision)`` for a key whose latest
            message is a delete or purge marker; ``(None, 0)`` for a key with no message at all.
            An :meth:`update` at the returned revision lands only if no message has been written
            to the key since
        :rtype: tuple[bytes | None, int]
        :raises KvError: on transport failure
        """
        try:
            entry = await self._run_op(
                lambda: self._kv.get(key),
                passthrough=(KeyNotFoundError,),
                failure=f"KV get_latest failed: bucket={self._full_name} key={key}",
            )
        except KeyNotFoundError as exc:
            # nats-py raises this for a missing key AND for a deleted one; only the second carries
            # the marker entry, whose revision is the key's latest.
            marker = getattr(exc, "entry", None)
            marker_revision = getattr(marker, "revision", None)
            return (None, int(marker_revision) if marker_revision else 0)
        # a marker the SERVER placed when the key expired (Nats-Marker-Reason, ADR-43) carries no KV-Operation, so
        # nats-py's get returns it rather than raising -- with no body, which it reads as ``value=None``. so it
        # already answers here, as in get and get_entry, as a removal at the marker's revision (ADR-48)
        revision = int(entry.revision) if entry.revision is not None else 0
        return (bytes(entry.value) if entry.value is not None else None, revision)

    async def get_latest_many(
        self, *, keys: Sequence[str], batched: bool = False
    ) -> dict[str, tuple[bytes | None, int]]:
        """:meth:`get_latest` of many keys: a few at a time, or, ``batched``, a batched direct get of each key's
        latest message.

        Batched, one ``$JS.API.DIRECT.GET`` request names up to :data:`_KEYS_A_BATCH_GET` keys (``multi_last``)
        and the server answers every one's latest message, then an end-of-batch status: a request a few hundred
        keys, not one a key (NATS 2.11 and later, on a bucket that allows direct gets; 1,000 keys in 16 ms against
        103 ms read 32 at a time, measured). **Only for a connection granted the body-carried read:** the batched
        request names its keys in the body, on ``$JS.API.DIRECT.GET.<stream>`` with no subject tail, which a pod's
        scoped grant refuses by design (:mod:`threetears.nats.user_jwt`), and a refused publish is never answered:
        the read would wait out its deadline. Where the server or the bucket answers it cannot (an older server,
        a bucket without direct gets), or the handle has no connection of the client's, each key is read with
        :meth:`get_latest`: the same answers, more requests.

        :param keys: the keys to read
        :ptype keys: Sequence[str]
        :param batched: read in batched direct gets; only on a connection granted the body-carried read
        :ptype batched: bool
        :return: each key -> ``(value, revision)`` exactly as :meth:`get_latest` answers it
        :rtype: dict[str, tuple[bytes | None, int]]
        :raises KvError: on transport failure
        """
        named = list(dict.fromkeys(keys))
        found: dict[str, tuple[bytes | None, int]] = {}
        for start in range(0, len(named), _KEYS_A_BATCH_GET):
            chunk = named[start : start + _KEYS_A_BATCH_GET]
            usable = batched and self._bound_to is not None and _BATCH_GET_REFUSED.peek(self._full_name) is None
            answered = await self._batch_get_latest(chunk) if usable else None
            if answered is None:
                limit = asyncio.Semaphore(_KEY_READS_IN_FLIGHT)

                async def one(key: str) -> tuple[str, tuple[bytes | None, int]]:
                    async with limit:
                        return key, await self.get_latest(key=key)

                answered = dict(await asyncio.gather(*(one(key) for key in chunk)))
            found.update(answered)
        return found

    async def _batch_get_latest(self, keys: Sequence[str]) -> dict[str, tuple[bytes | None, int]] | None:
        """one batched direct get of ``keys``' latest messages, or ``None`` when the server answers it cannot.

        :param keys: the keys, at most :data:`_KEYS_A_BATCH_GET`
        :ptype keys: Sequence[str]
        :return: each key -> ``(value, revision)``; ``None`` to read them one at a time instead
        :rtype: dict[str, tuple[bytes | None, int]] | None
        :raises KvError: on transport failure
        """
        prefix = f"$KV.{self._full_name}."
        request = json.dumps({"multi_last": [prefix + key for key in keys], "batch": len(keys)}).encode()

        async def ask() -> dict[str, tuple[bytes | None, int]] | None:
            connection = self._bound_to
            if connection is None:
                return None
            replies: asyncio.Queue[Any] = asyncio.Queue()
            inbox = connection.new_inbox()
            # sender-posture: request-reply -- the batch's replies, on an inbox made for it and ended with it
            subscription = await connection.subscribe(inbox, cb=replies.put)
            try:
                await connection.publish(f"$JS.API.DIRECT.GET.KV_{self._full_name}", request, reply=inbox)
                answered: dict[str, tuple[bytes | None, int]] = dict.fromkeys(keys, (None, 0))
                probing = _BATCH_GET_ANSWERED.peek(self._full_name) is None
                while True:
                    if probing:
                        # the first reply of a bucket's first batch is a probe: a refused publish is never
                        # answered, so it is waited for briefly
                        try:
                            message = await asyncio.wait_for(replies.get(), _BATCH_GET_PROBE_SECONDS)
                        except TimeoutError:
                            _BATCH_GET_REFUSED.get(self._full_name, lambda: _say_batch_get_refused(self._full_name))
                            return None
                        _BATCH_GET_ANSWERED.get(self._full_name, lambda: True)
                        probing = False
                    else:
                        message = await replies.get()
                    headers = message.headers or {}
                    status = headers.get("Status")
                    if status in ("204", "404"):
                        # the end of the batch, or no key of it holds a message
                        return answered
                    if status is not None:
                        # a server or bucket that cannot answer a batch: the keys are read one at a time
                        return None
                    subject = str(headers.get("Nats-Subject", ""))
                    revision = int(headers.get("Nats-Sequence", 0))
                    # a client's DEL/PURGE marker, or one the server placed when the key expired (ADR-43/48)
                    removed = is_kv_removal(headers)
                    if subject.startswith(prefix):
                        answered[subject[len(prefix) :]] = (None if removed else bytes(message.data), revision)
            finally:
                await subscription.unsubscribe()

        result: dict[str, tuple[bytes | None, int]] | None = await self._run_op(
            ask, passthrough=(), failure=f"KV batched get failed: bucket={self._full_name} keys={len(keys)}"
        )
        return result

    async def put(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int:
        """unconditional write. returns new revision.

        :param key: key to write
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :param ttl: a server-side lifetime for THIS entry, after which the server removes it;
            ``None`` keeps the bucket's own expiry -- or, for a bucket bound read-only whose
            declarer set none, the lifetime the opener asked for. Whole seconds, at least one.
            Needs the stream's ``allow_msg_ttl``: a stream without it refuses the write, which raises
        :ptype ttl: timedelta | None
        :return: new revision number
        :rtype: int
        :raises KvError: on transport failure, or when the stream does not allow per-entry TTLs
        :raises ValueError: when ``ttl`` is under one second
        """
        msg_ttl = _msg_ttl_seconds(ttl if ttl is not None else self._entry_ttl)
        if msg_ttl is not None:
            return await self._put_with_ttl(key=key, value=value, msg_ttl=msg_ttl)
        revision = await self._run_op(
            lambda: self._kv.put(key, value),
            passthrough=(),
            failure=f"KV put failed: bucket={self._full_name} key={key}",
        )
        return int(revision)

    async def _put_with_ttl(self, *, key: str, value: bytes, msg_ttl: float) -> int:
        """unconditional write carrying a per-entry TTL.

        nats-py's public ``KeyValue.put`` takes no TTL, so this sends what it would -- a publish
        to the key's subject -- with the ``Nats-TTL`` header added. The sibling of
        :meth:`_update_with_ttl`, without the expected-sequence header, because an unconditional
        write fences on nothing.

        :param key: key to write
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :param msg_ttl: server-side lifetime in whole seconds
        :ptype msg_ttl: float
        :return: new revision number
        :rtype: int
        :raises KvError: on transport failure or any refusal
        """
        js = self._client.jetstream_context()
        subject = f"$KV.{self._full_name}.{key}"
        ack = await self._run_op(
            lambda: js.publish(subject, value, msg_ttl=msg_ttl),
            passthrough=(),
            failure=f"KV put failed: bucket={self._full_name} key={key}",
        )
        return int(ack.seq)

    async def create(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int | None:
        """create-if-absent (SET NX). returns new revision or ``None`` on conflict.

        :param key: key to create
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :param ttl: a server-side lifetime for THIS entry, after which the server removes it;
            ``None`` keeps the bucket's own expiry. Whole seconds, at least one. Needs the stream's
            ``allow_msg_ttl``: a stream without it refuses the write, which raises
        :ptype ttl: timedelta | None
        :return: new revision number, or ``None`` if key already exists
        :rtype: int | None
        :raises KvError: on transport failure, or when the stream does not allow per-entry TTLs
        :raises ValueError: when ``ttl`` is under one second
        """
        msg_ttl = _msg_ttl_seconds(ttl if ttl is not None else self._entry_ttl)

        def _do_create() -> Any:
            # the keyword is sent only when a lifetime was asked for, so the call an untimed
            # create makes is exactly the call it has always made.
            if msg_ttl is None:
                return self._kv.create(key, value)
            return self._kv.create(key, value, msg_ttl=msg_ttl)

        try:
            revision = await self._run_op(
                _do_create,
                passthrough=(KeyWrongLastSequenceError, KeyNotFoundError),
                failure=f"KV create failed: bucket={self._full_name} key={key}",
            )
        except KeyNotFoundError:
            # NOSILENT: the key is absent now, and the create is retried once. nats-py's create (2.16) writes
            # expecting no message; refused, it reads the key to tell a deleted key from a live one, and when the
            # key's last message expired between the two (a lease's TTL) that read raises KeyNotFoundError out of
            # create. The retry writes expecting no message again, directly: a refusal now is a key written since,
            # the lost create below.
            log.debug(
                "KV create met the key's last message expiring; retrying it as absent",
                extra={"extra_data": {"bucket": self._full_name, "key": key}},
            )
            return await self.update(key=key, value=value, revision=0, ttl=ttl)
        except KeyWrongLastSequenceError:
            # a marker the SERVER placed when the key expired (Nats-Marker-Reason: MaxAge, ADR-43) carries no
            # KV-Operation, so nats-py's create reads it as a live value and is refused, while every read here answers
            # the key absent (get_latest): a lease whose holder died could not be taken until the marker itself aged
            # out (test_landed_cuts_live, 2026-12-14). The create lands over it at its revision, as nats-py's does
            # over a client's deletion; refused there, the key was written since, and the create is lost
            latest_value, latest = await self.get_latest(key=key)
            if latest_value is None and latest > 0:
                return await self.update(key=key, value=value, revision=latest, ttl=ttl)
            # A lost create is a documented result (None), but a burst of them is contention on
            # one key -- two writers racing a lock or a leader election -- which only shows up
            # here. The value is not logged; the key is structural, the same identifier already
            # carried by the KvError below.
            log.debug(
                "KV create lost: key already exists",
                extra={"extra_data": {"bucket": self._full_name, "key": key}},
            )
            return None
        return int(revision)

    async def update(self, *, key: str, value: bytes, revision: int, ttl: timedelta | None = None) -> int | None:
        """compare-and-swap update. returns new revision or ``None`` on revision-mismatch.

        :param key: key to update
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :param revision: expected current revision -- the key's latest message, a deletion marker
            included (:meth:`get_latest`); ``0`` expects the key to have no message at all
        :ptype revision: int
        :param ttl: a server-side lifetime for the new entry; ``None`` keeps the bucket's own
            expiry. Whole seconds, at least one. Needs the stream's ``allow_msg_ttl``
        :ptype ttl: timedelta | None
        :return: new revision number, or ``None`` if expected revision did not match
        :rtype: int | None
        :raises KvError: on transport failure, or when the stream does not allow per-entry TTLs
        :raises ValueError: when ``ttl`` is under one second
        """
        msg_ttl = _msg_ttl_seconds(ttl if ttl is not None else self._entry_ttl)
        if msg_ttl is not None:
            return await self._update_with_ttl(key=key, value=value, revision=revision, msg_ttl=msg_ttl)
        try:
            new_revision = await self._run_op(
                lambda: self._kv.update(key, value, revision),
                passthrough=(KeyWrongLastSequenceError,),
                failure=f"KV update failed: bucket={self._full_name} key={key} rev={revision}",
            )
        except KeyWrongLastSequenceError:
            # A lost CAS is a documented result (None), but a burst of them is contention on one
            # key, and a caller that never retries would otherwise drop the write in silence.
            log.debug(
                "KV update lost: revision mismatch",
                extra={"extra_data": {"bucket": self._full_name, "key": key, "expected_revision": revision}},
            )
            return None
        return int(new_revision)

    async def _update_with_ttl(self, *, key: str, value: bytes, revision: int, msg_ttl: float) -> int | None:
        """compare-and-swap update carrying a per-entry TTL.

        nats-py's public ``KeyValue.update`` takes no TTL, so this sends what it would -- a
        publish to the key's subject expecting ``revision`` as the subject's last sequence -- with
        the ``Nats-TTL`` header added. The server's two wrong-last-sequence codes are the lost
        compare-and-swap; anything else it refuses is a failure.

        **This path deliberately does not self-heal a vanished stream, and :meth:`update` does.**
        ``update`` reopens and retries on any exception it did not pass through, so a stream wiped
        and recreated under it heals silently. Here the whole of ``APIError`` is passed through --
        ``_run_with_reopen`` selects by exception TYPE, and the lost compare-and-swap is an
        ``APIError`` distinguished only by its ``err_code``, so passing the code's class through
        is the only way to reach the branch below. ``stream not found`` rides the same class and
        therefore surfaces as a ``KvError`` rather than reopening.

        Accepted rather than overlooked. The window is the gap after the ``get_entry`` that
        produced ``revision`` succeeded, and a compare-and-swap against a recreated stream has
        lost by definition -- so the caller retrying is the correct outcome either way. Closing it
        would mean giving ``_run_with_reopen`` a predicate instead of a type tuple, which is a
        change to the machinery every KV operation runs through.

        :param key: key to update
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :param revision: expected current revision
        :ptype revision: int
        :param msg_ttl: server-side lifetime in whole seconds
        :ptype msg_ttl: float
        :return: new revision number, or ``None`` if expected revision did not match
        :rtype: int | None
        :raises KvError: on transport failure or any other refusal
        """
        js = self._client.jetstream_context()
        subject = f"$KV.{self._full_name}.{key}"
        headers = {Header.EXPECTED_LAST_SUBJECT_SEQUENCE: str(revision)}
        failure = f"KV update failed: bucket={self._full_name} key={key} rev={revision}"
        try:
            ack = await self._run_op(
                lambda: js.publish(subject, value, headers=headers, msg_ttl=msg_ttl),
                passthrough=(APIError,),
                failure=failure,
            )
        except APIError as exc:
            if api_err_code(exc) in _JS_ERR_WRONG_LAST_SEQUENCE:
                log.debug(
                    "KV update lost: revision mismatch",
                    extra={"extra_data": {"bucket": self._full_name, "key": key, "expected_revision": revision}},
                )
                return None
            raise _kv_error(f"{failure}: {exc}", bucket=self._full_name, cause=exc) from exc
        return int(ack.seq)

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: timedelta | None = None) -> bool:
        """delete a key, optionally guarded by a CAS revision.

        when ``revision`` is supplied the underlying nats-py call
        becomes a compare-and-swap delete: the delete only succeeds if
        the stored revision matches. on revision mismatch the method
        returns ``False`` (analogous to :meth:`update` returning
        ``None``); on a missing key it returns ``True`` (delete is
        idempotent). transport failures raise :class:`KvError`.

        A delete publishes a marker, and on a bucket with no expiry that marker is the key's one
        message forever: a writer of a fresh key per unit of work fills a bounded bucket with them.
        ``marker_ttl`` gives the marker a lifetime, after which the server removes it and the key
        holds nothing. Any ``revision`` given fences it, ``0`` included. The marker is then a PURGE marker (it rolls the key's earlier revisions up),
        so its going never brings an older revision back on a bucket that keeps history. The
        lifetime is the marker's alone: a write that lands on the key before it lapses replaces it,
        and lives as long as that write asks. A stream that refuses the marker (no
        ``allow_msg_ttl``, or no rollups) gets the plain delete, under the same revision, and keeps
        its marker, and the refusal's code and description are logged.

        :param key: key to delete
        :ptype key: str
        :param revision: expected current revision for CAS delete; ``None`` performs an unconditional delete
        :ptype revision: int | None
        :param marker_ttl: how long the delete's marker lives before the server removes it; ``None``
            keeps it as long as the bucket keeps messages. Whole seconds, at least one
        :ptype marker_ttl: timedelta | None
        :return: ``True`` on success or absent key, ``False`` only on revision mismatch
        :rtype: bool
        :raises KvError: on transport failure
        :raises ValueError: when ``marker_ttl`` is under one second
        """
        msg_ttl = _msg_ttl_seconds(marker_ttl)
        if msg_ttl is not None:
            lapsing = await self._purge_with_marker_ttl(key=key, revision=revision, msg_ttl=msg_ttl)
            if lapsing is not None:
                return lapsing

        async def _do_delete() -> None:
            if revision is None:
                await self._kv.delete(key)
            else:
                await self._kv.delete(key, last=revision)

        failure = f"KV delete failed: bucket={self._full_name} key={key} revision={revision}"
        try:
            await self._run_op(_do_delete, passthrough=(APIError,), failure=failure)
        except KeyNotFoundError:
            return True
        except KeyWrongLastSequenceError:
            return False
        except APIError as exc:
            # nats-py maps a lost compare-and-set to KeyWrongLastSequenceError on put and update
            # but not on delete, where the server's refusal arrives as a bare BadRequestError
            if api_err_code(exc) in _JS_ERR_WRONG_LAST_SEQUENCE:
                log.debug(
                    "KV delete lost: revision mismatch",
                    extra={"extra_data": {"bucket": self._full_name, "key": key, "expected_revision": revision}},
                )
                return False
            raise _kv_error(f"{failure}: {exc}", bucket=self._full_name, cause=exc) from exc
        return True

    async def _purge_with_marker_ttl(self, *, key: str, revision: int | None, msg_ttl: float) -> bool | None:
        """remove ``key`` with a purge marker the server itself removes after ``msg_ttl`` seconds.

        nats-py's ``KeyValue.purge`` takes no expected revision, so this sends what it would -- a
        publish to the key's subject with ``KV-Operation: PURGE`` and a subject rollup -- with the
        ``Nats-TTL`` header and, when ``revision`` is given, the expected-last-subject-sequence
        header :meth:`delete` fences on.

        :param key: key to remove
        :ptype key: str
        :param revision: expected current revision, or ``None`` for an unconditional removal
        :ptype revision: int | None
        :param msg_ttl: the marker's lifetime in whole seconds
        :ptype msg_ttl: float
        :return: ``True`` when removed, ``False`` on a revision mismatch, ``None`` when the stream
            refused a marker with a lifetime (the caller deletes plainly)
        :rtype: bool | None
        :raises KvError: on transport failure
        """
        js = self._client.jetstream_context()
        subject = f"$KV.{self._full_name}.{key}"
        headers = {KV_OPERATION_HEADER: "PURGE", Header.ROLLUP: "sub"}
        if revision is not None:
            # every given revision fences, 0 included (the key must hold nothing): a fence is never
            # dropped for a falsy value, as nats-py's own delete drops ``last=0``
            headers[Header.EXPECTED_LAST_SUBJECT_SEQUENCE] = str(revision)
        failure = f"KV delete failed: bucket={self._full_name} key={key} revision={revision}"
        try:
            await self._run_op(
                lambda: js.publish(subject, b"", headers=headers, msg_ttl=msg_ttl),
                passthrough=(APIError,),
                failure=failure,
            )
        except APIError as exc:
            if api_err_code(exc) in _JS_ERR_WRONG_LAST_SEQUENCE:
                log.debug(
                    "KV delete lost: revision mismatch",
                    extra={"extra_data": {"bucket": self._full_name, "key": key, "expected_revision": revision}},
                )
                return False
            log.warning(
                "KV delete: the stream refused the lapsing purge marker (err_code=%s: %s), so the key is "
                "deleted plainly and its marker stays until the bucket's owner sweeps it",
                api_err_code(exc),
                api_description(exc),
                extra={
                    "extra_data": {
                        "bucket": self._full_name,
                        "key": key,
                        "err_code": api_err_code(exc),
                        "description": api_description(exc),
                    }
                },
            )
            return None
        return True

    async def date_created(self) -> datetime:
        """when the bucket's backing stream was created, read fresh from the server.

        Never cached, deliberately. A handle carries only names, so after another pod
        recreates a wiped stream every operation on this handle keeps succeeding against
        the new, empty stream without raising -- a creation time remembered at open would
        go stale with nothing to say so. Asking the server each time is what lets a caller
        detect that the bucket it wrote to is younger than something it trusts.

        A vanished stream takes the same self-heal as every other operation, so the answer
        describes the stream the next write will land in.

        :return: timezone-aware UTC creation time of the backing stream
        :rtype: datetime
        :raises KvError: on transport failure, or when the server reports no creation time
        """
        js = self._client.jetstream_context()
        stream = kv_stream_name(self._full_name)
        info: StreamInfo = await self._run_op(
            lambda: js.stream_info(stream), passthrough=(), failure=f"KV stream info failed: bucket={self._full_name}"
        )
        if info.created is None:
            raise KvError(f"KV stream info carries no creation time: bucket={self._full_name}")
        return info.created

    async def date_begun(self) -> datetime:
        """since when the bucket has held what was written to it, read fresh from the server: no earlier than :meth:`date_created`.

        Servers of a cluster keep a stream's place and its creation time on disk, and a memory stream's messages
        nowhere. When all of them restart the stream is back empty and as old as before. Its sequence starts again
        at 1 then, so the time of the message with sequence 1 is when this life of the stream began, for as long as that message
        is kept. Once it has expired, everything that did not expire yet was written in this life.

        :return: the creation time; the time of the first message while the stream still holds it; or now, for a
            stream nothing was written to
        :rtype: datetime
        :raises KvError: on transport failure, or when the server's answer holds no such times
        """
        created, first_sequence, first_at = await self._stream_life()
        if first_sequence > 1:
            return created
        return datetime.now(UTC) if first_at is None else max(created, first_at)

    async def first_message(self) -> tuple[int, datetime] | None:
        """the sequence and the time of the oldest message the bucket holds, read fresh from the server.

        :return: both, or ``None`` when it holds none
        :rtype: tuple[int, datetime] | None
        :raises KvError: on transport failure, or when the server's answer holds no such times
        """
        _, sequence, at = await self._stream_life()
        return None if at is None else (sequence, at)

    async def _stream_life(self) -> tuple[datetime, int, datetime | None]:
        """when the stream was created, and its first message, by one request.

        :return: the creation time, the first sequence, and that message's time; no time when the stream holds nothing
        :rtype: tuple[datetime, int, datetime | None]
        :raises KvError: on transport failure, or when the server's answer holds no such times
        """
        stream = kv_stream_name(self._full_name)

        async def ask() -> dict[str, Any]:
            return await _stream_info_body(self._client, stream, self._timings.op_timeout_seconds)

        info = await self._run_op(ask, passthrough=(), failure=f"KV stream info failed: bucket={self._full_name}")
        try:
            created, state = datetime.fromisoformat(info["created"]), info["state"]
            first_at = datetime.fromisoformat(state["first_ts"]) if state["messages"] else None
            return created, int(state["first_seq"]), first_at
        except (KeyError, TypeError, ValueError) as exc:
            raise KvError(f"KV stream info carries no times: bucket={self._full_name}") from exc

    def next_reconnect(self) -> asyncio.Future[None] | None:
        """the future the client's next reconnect resolves (:class:`ReconnectSignal`), the one each key watch on this
        handle takes; ``None`` for a handle built without the client's signal.

        :return: the future, or ``None``
        :rtype: asyncio.Future[None] | None
        """
        return None if self._reconnects is None else self._reconnects.next_reconnect()

    @property
    def connection_lost(self) -> bool:
        """whether the client's current connection is down and reconnecting: not connected, and not closed for good
        (the client reconnects without limit, so only a close ends it).

        :return: ``True`` while a reconnect is awaited
        :rtype: bool
        """
        return not self._client.is_closed and not self._client.raw.is_connected

    async def limit_marker_ttl(self) -> timedelta | None:
        """the lifetime of the server's limit markers on this bucket (``subject_delete_marker_ttl``), read fresh from
        the server; ``None`` when it places none.

        One ``STREAM.INFO``: the request every bind makes, so a pod's grant on a bucket the hub declared admits it
        (``user_jwt``: ``$JS.API.STREAM.INFO.{stream}`` in every KV grant). For a follower that must hear a key expire
        (``KvPrefixWatching``): without markers a key that lapses under its per-key TTL leaves no message, and no
        watcher is told.

        :return: the marker lifetime, or ``None``
        :rtype: timedelta | None
        :raises KvError: on transport failure
        """
        js = self._client.jetstream_context()
        stream = kv_stream_name(self._full_name)
        info: StreamInfo = await self._run_op(
            lambda: js.stream_info(stream), passthrough=(), failure=f"KV stream info failed: bucket={self._full_name}"
        )
        seconds = float(_normalised(_MARKER_TTL_FIELD, info.config.subject_delete_marker_ttl))
        return timedelta(seconds=seconds) if seconds else None

    async def watch_key(
        self,
        *,
        key: str,
        heartbeat: timedelta = DEFAULT_KEY_WATCH_HEARTBEAT,
        retry: timedelta = DEFAULT_KEY_WATCH_RETRY,
        token_wildcards: bool = False,
        on_open: Callable[[], None] | None = None,
        on_gone: Callable[[], None] | None = None,
    ) -> AsyncGenerator[KvKeyUpdate]:
        """the key's latest message, then every later one, until the caller stops iterating.

        Watches through a push consumer created by NAME with its filter in the create subject
        (``$JS.API.CONSUMER.CREATE.{stream}.{name}.$KV.{bucket}.{key}``) -- the one consumer shape a
        grant narrowed to a single key can admit. nats-py's ``KeyValue.watch`` creates an unnamed
        consumer, which such a grant refuses by blocking to its deadline.

        The consumer delivers the key's last message first and acknowledges nothing. Every consumer
        gets a FRESH name: a name still held by a consumer the server has not yet reaped would
        refuse the create. It sends a heartbeat while the key is quiet, and when three go missing --
        a broker restart emptied the stream, or the consumer was reaped during a long disconnect --
        or the server says it ended the consumer, or a delivered message's stream sequence cannot be read, the watch
        replaces it. The replacement redelivers the key's latest message, so nothing written in between is missed; a redelivery of the message this watch
        last yielded is not yielded again.

        A consumer create that fails is logged, naming the grant to check, and retried after
        ``retry``; it is never raised, because the watch's whole job is to outlast the conditions
        that make a create fail. One the server answers "stream not found" is the bucket being absent
        -- a broker restart took it, until its declarer creates it again -- and is said once at INFO,
        then once at WARNING if it lasts, rather than on every retry. A closed consumer's server-side state is left to the server to
        reap -- a key-scoped grant carries no ``CONSUMER.DELETE``.

        Close it by stopping iteration -- ``aclose()``, or leaving an ``aclosing`` block -- which
        drops the subscription behind the current consumer.

        :param key: the key to watch; one literal key, never a wildcard
        :ptype key: str
        :param heartbeat: how often a quiet consumer proves it is alive
        :ptype heartbeat: timedelta
        :param retry: the pause after a consumer create failed
        :ptype retry: timedelta
        :param on_open: called each time the watch has a consumer the server took. What hears nothing else of a quiet
            key knows by it that a later message would come
        :ptype on_open: Callable[[], None] | None
        :param on_gone: called each time that consumer is gone: nothing comes until ``on_open`` is called again
        :ptype on_gone: Callable[[], None] | None
        :return: the key's messages, in order; a delete or purge arrives with ``value=None``
        :rtype: AsyncGenerator[KvKeyUpdate]
        :raises ValueError: when ``key`` is empty or not a literal subject token sequence
        :raises KvError: when the NATS connection is closed, so no consumer can ever deliver again, or
            when five consumers in a row (:data:`_KEY_WATCH_MAX_UNSEQUENCED`) each ended on a message
            whose stream sequence could not be read -- each replacement waits ``retry`` first
        """
        forbidden = _KEY_WATCH_FORBIDDEN - {"*"} if token_wildcards else _KEY_WATCH_FORBIDDEN
        if not key or any(char in forbidden for char in key):
            raise ValueError(f"watch_key needs one literal key, got {key!r}")
        subject = f"$KV.{self._full_name}.{key}"
        stream = kv_stream_name(self._full_name)
        last: KvKeyUpdate | None = None
        unsequenced = 0
        absence = _StreamAbsence(subject=subject, stream=stream)
        while True:
            consumer = await _KeyWatchConsumer.open(
                client=self._client,
                stream=stream,
                subject=subject,
                heartbeat=heartbeat,
                retry=retry,
                op_timeout_seconds=self._timings.op_timeout_seconds,
                absence=absence,
                reconnects=self._reconnects,
            )
            if consumer is None:
                await asyncio.sleep(retry.total_seconds())
                continue
            try:
                if on_open is not None:
                    on_open()
                async with aclosing(consumer.updates(key=key)) as updates:
                    async for update in updates:
                        unsequenced = 0
                        if update == last:
                            continue
                        last = update
                        yield update
            finally:
                if on_gone is not None:
                    on_gone()
                await consumer.close()
            unsequenced = await _pause_after_unsequenced(consumer, unsequenced, retry=retry, subject=subject)

    async def watch_prefix(
        self,
        *,
        prefix: str,
        heartbeat: timedelta = DEFAULT_KEY_WATCH_HEARTBEAT,
        retry: timedelta = DEFAULT_KEY_WATCH_RETRY,
    ) -> AsyncGenerator[KvKeyUpdate | None]:
        """every key under ``prefix`` as it stands, then every later change, until the caller stops.

        :meth:`watch_key` for a family of keys: one NAMED push consumer filtered in its create
        subject (``$JS.API.CONSUMER.CREATE.{stream}.{name}.$KV.{bucket}.{prefix}>``), the shape a
        pod's grant on its own bucket admits. It delivers each key's latest message first, and once
        every one of those has arrived the watch yields ``None``: from there the caller has seen the
        prefix's whole current state and every update is a change.

        **It stays a true picture across a lost consumer.** When the consumer goes quiet (a broker
        restart, a reaped consumer) or the server ends it, a replacement redelivers every key's
        latest message; a message already yielded -- the same revision AND the same value, since a
        wiped bucket starts its sequence again -- is not yielded again, and once the replacement has
        caught up, a key this watch had yielded that is no longer there -- a restart that wiped a
        memory bucket leaves no delete marker -- is yielded as deleted (``value=None``, revision
        ``0``), and ``None`` is yielded again. A delete or purge marker of a key never yielded is not
        yielded.

        A consumer create that fails is logged and retried after ``retry``, never raised, as
        :meth:`watch_key` does. Close it by stopping iteration.

        :param prefix: the keys to watch: ``""`` for every key, or a prefix ending on a token
            boundary (``"snap."``); a key is ``{prefix}{rest}``
        :ptype prefix: str
        :param heartbeat: how often a quiet consumer proves it is alive
        :ptype heartbeat: timedelta
        :param retry: the pause after a consumer create failed
        :ptype retry: timedelta
        :return: each key's updates, and ``None`` each time the watch has caught up with the prefix
        :rtype: AsyncGenerator[KvKeyUpdate | None]
        :raises ValueError: when ``prefix`` carries a wildcard or whitespace, or does not end on a
            token boundary
        :raises KvError: when the NATS connection is closed, so no consumer can ever deliver again, or
            when five consumers in a row each ended on a message whose stream sequence could not be read
        """
        if any(char in _KEY_WATCH_FORBIDDEN for char in prefix) or (prefix and not prefix.endswith(".")):
            raise ValueError(f"watch_prefix needs '' or a literal prefix ending in '.', got {prefix!r}")
        key_prefix = f"$KV.{self._full_name}."
        subject = f"{key_prefix}{prefix}>"
        stream = kv_stream_name(self._full_name)
        # each yielded key's (revision, value). the value is part of the identity: a wiped bucket
        # starts its sequence again, so a NEW value can arrive on the revision the old one had.
        known: dict[str, tuple[int, bytes]] = {}
        unsequenced = 0
        absence = _StreamAbsence(subject=subject, stream=stream)
        while True:
            consumer = await _KeyWatchConsumer.open(
                client=self._client,
                stream=stream,
                subject=subject,
                heartbeat=heartbeat,
                retry=retry,
                op_timeout_seconds=self._timings.op_timeout_seconds,
                absence=absence,
                reconnects=self._reconnects,
            )
            if consumer is None:
                await asyncio.sleep(retry.total_seconds())
                continue
            remaining = consumer.pending
            seen: set[str] = set()
            try:
                if remaining == 0:
                    for gone in _forget_unseen(known, seen):
                        yield gone
                    yield None
                async with aclosing(consumer.updates(key=None, key_prefix=key_prefix)) as updates:
                    async for update in updates:
                        unsequenced = 0
                        seen.add(update.key)
                        if update.deleted:
                            if known.pop(update.key, None) is not None:
                                yield update
                        elif known.get(update.key) != (update.revision, update.value):
                            known[update.key] = (update.revision, update.value or b"")
                            yield update
                        if remaining > 0:
                            remaining -= 1
                            if remaining == 0:
                                for gone in _forget_unseen(known, seen):
                                    yield gone
                                yield None
            finally:
                await consumer.close()
            unsequenced = await _pause_after_unsequenced(consumer, unsequenced, retry=retry, subject=subject)

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        """every live key in the bucket that starts with ``prefix``.

        Lists with no consumer: the keys are the stream's subjects, from ``STREAM.INFO`` (paged past
        the server's cap on one answer), and each key's latest message is read by a subject-carried
        ``DIRECT.GET`` -- a key whose latest message is a delete or purge marker is not listed. A
        replay of the bucket through a consumer stalls part way under load
        (:mod:`threetears.nats._stream_listing`); nats-py's ``KeyValue.keys`` and ``watchall`` create
        an UNNAMED consumer besides, whose filter rides only in the request body, and a pod is never
        granted that. Both verbs used here are a bucket grant's own (bind, and a read by subject).

        A prefix that ends on a token boundary (``""``, or ending in ``.``) narrows the filter
        itself, so only matching keys are read; any other prefix filters the whole bucket and keeps
        the matching keys here.

        Like every other operation, it first follows the client onto its current connection
        (:meth:`_follow_connection`), so a handle held across a credential renewal or a move off a
        lame-duck server is bound on the connection the listing runs on.

        :param prefix: keep keys starting with this; ``""`` lists every key
        :ptype prefix: str
        :return: the live keys, in stream order
        :rtype: list[str]
        :raises ValueError: when ``prefix`` carries a wildcard or whitespace
        :raises KvBucketNotFoundError: when the bucket's stream is gone and could not be bound again --
            a declaring handle could not recreate it, or a bind-only handle's declarer did not return
            within ``KvTimings.bind_wait_for_declarer_seconds``
        :raises KvError: when the stream or a key cannot be read, or the listing does not finish within
            its bound -- an ungranted read is never answered, so it arrives here as a timeout -- or
            binding the bucket on the current connection failed for a reason other than its absence
        """
        if any(char in _KEY_WATCH_FORBIDDEN for char in prefix):
            raise ValueError(f"list_keys needs a literal prefix, got {prefix!r}")
        subject_prefix = f"$KV.{self._full_name}."
        narrowed = prefix == "" or prefix.endswith(".")
        filter_subject = f"{subject_prefix}{prefix}>" if narrowed else f"{subject_prefix}>"
        stream = kv_stream_name(self._full_name)
        try:
            # like every other operation: a handle whose connection was replaced (a credential
            # renewal, a move off a lame-duck server) is bound again on the current one first.
            await self._follow_connection()
        except _BOUNDED_CALL_FAILURES as exc:
            if not is_bucket_not_found(exc):
                raise _kv_error(
                    f"listing keys of {self._full_name} failed binding it on the current connection: {exc}",
                    bucket=self._full_name,
                    cause=exc,
                ) from exc
            # the bucket is gone on the connection it moved to: the listing below re-opens it.
            log.info(
                "KV bucket %s is absent on the connection its handle moved to; the listing re-opens it",
                self._full_name,
                extra={"extra_data": {"bucket": self._full_name}},
            )
        try:
            found = await self._list_keys_within_bound(stream=stream, filter_subject=filter_subject)
        except KvBucketNotFoundError:
            # the stream is gone: re-open once, as every other operation does -- a declaring handle
            # recreates its bucket, a bind-only one waits for its declarer -- then list again. the
            # re-open runs OUTSIDE the listing's bound, on its own wait for the declarer. a second
            # absence is raised.
            await self._reopen()
            found = await self._list_keys_within_bound(stream=stream, filter_subject=filter_subject)
        return [key[len(subject_prefix) :] for key in found if key[len(subject_prefix) :].startswith(prefix)]

    async def _list_keys_within_bound(self, *, stream: str, filter_subject: str) -> list[str]:
        """one listing attempt, bounded by :attr:`KvTimings.key_listing_timeout_seconds`.

        :param stream: the bucket's backing stream
        :ptype stream: str
        :param filter_subject: the subject filter, inside this bucket
        :ptype filter_subject: str
        :return: the subjects of the live keys, in stream order
        :rtype: list[str]
        :raises KvBucketNotFoundError: the server answered that the stream does not exist
        :raises KvError: the attempt did not finish within its bound -- an ungranted read is never
            answered -- or a read failed for another reason
        """
        bound = self._timings.key_listing_timeout_seconds
        try:
            async with asyncio.timeout(bound):
                found = await self._list_keys_through(stream=stream, filter_subject=filter_subject)
        except TimeoutError as exc:
            raise KvError(
                f"listing keys of {self._full_name} did not finish within {bound:g}s. "
                f"an ungranted read blocks to its deadline -- check this principal's grant on "
                f"$JS.API.STREAM.INFO.{stream} and $JS.API.DIRECT.GET.{stream}.{filter_subject}"
            ) from exc
        return found

    async def _list_keys_through(self, *, stream: str, filter_subject: str) -> list[str]:
        """the keys' subjects from one ``STREAM.INFO``, each kept when its latest message is a value.

        No consumer: a replay of the bucket through one stalls part way under load
        (:mod:`threetears.nats._stream_listing`). A key whose latest message is a delete or purge marker is still a
        subject of the stream, so each subject's latest message is read (a subject-carried ``DIRECT.GET``, the read
        :meth:`get` makes) and a marker is left out.

        :param stream: the bucket's backing stream
        :ptype stream: str
        :param filter_subject: the subject filter, inside this bucket
        :ptype filter_subject: str
        :return: the subjects of the live keys, in stream order
        :rtype: list[str]
        :raises KvBucketNotFoundError: the server answered that the stream does not exist
        :raises KvError: when the stream or a key cannot be read
        """
        return [
            subject for subject, _sequence, removed in await self._latest_by_key(stream, filter_subject) if not removed
        ]

    async def _latest_by_key(self, stream: str, filter_subject: str) -> list[tuple[str, int, bool]]:
        """each key's subject under ``filter_subject``, its latest message's sequence, and whether that message is a
        delete or purge marker; in stream order.

        :param stream: the bucket's backing stream
        :ptype stream: str
        :param filter_subject: the subject filter, inside this bucket
        :ptype filter_subject: str
        :return: (subject, sequence, removed) per key
        :rtype: list[tuple[str, int, bool]]
        :raises KvBucketNotFoundError: the server answered that the stream does not exist
        :raises KvError: when the stream or a key cannot be read
        """

        def failure(message: str, cause: BaseException | None) -> Exception:
            return KvError(message) if cause is None else _kv_error(message, bucket=self._full_name, cause=cause)

        timeout = self._timings.op_timeout_seconds
        prefix = f"$KV.{self._full_name}."
        limit = asyncio.Semaphore(_KEY_READS_IN_FLIGHT)
        js = self._client.jetstream_context()
        # whether the stream allows direct reads, asked of the stream at most once a listing, and only when an empty
        # body has to be re-read: a handle opened with ``direct`` already knows (a declarer reconciles it, a binder
        # refuses a bucket that differs)
        allows_direct: list[bool] = [] if self._direct is None else [self._direct]
        asking = asyncio.Lock()

        async def _reads_direct() -> bool:
            async with asking:
                if not allows_direct:
                    info = await run_bounded(
                        lambda: js.stream_info(stream), timeout=timeout, what=f"stream info of {stream}"
                    )
                    allows_direct.append(bool(info.config.allow_direct))
            return allows_direct[0]

        async def _with_headers(subject: str) -> tuple[str, int, bool] | None:
            # the key's latest message with its headers, by the read nats-py's handle makes on this stream (a
            # subject-carried direct get where the stream allows it, a message get where it does not)
            direct = await _reads_direct()
            try:
                message = await run_bounded(
                    lambda: js.get_last_msg(stream, subject, direct=direct),
                    timeout=timeout,
                    what=f"kv read of {subject}",
                )
            except NatsNotFoundError:
                # NOSILENT: the key's messages went since it was listed; the listing leaves it out
                return None
            return (subject, int(message.seq or 0), is_kv_removal(message.headers))

        async def _latest(subject: str) -> tuple[str, int, bool] | None:
            # the handle's own read: a direct get on a bucket that runs allow_direct, a message get on one that does
            # not -- the same read get() makes
            async with limit:
                try:
                    entry = await run_bounded(
                        lambda: self._kv.get(subject[len(prefix) :], validate_keys=False),
                        timeout=timeout,
                        what=f"kv read of {subject}",
                    )
                except KeyNotFoundError as exc:
                    # NOSILENT: a marker is reported with its sequence; a key gone since it was listed is left out
                    marker = getattr(exc, "entry", None)
                    return None if marker is None else (subject, int(marker.revision or 0), True)
                if entry.value is None:
                    # an empty body: a value written empty, or a marker the SERVER placed when the key expired
                    # (Nats-Marker-Reason, ADR-43). nats-py's get reads only KV-Operation, so both reach here alike and
                    # only the message's own headers tell them apart (ADR-48: the second is a removal)
                    return await _with_headers(subject)
                return (subject, int(entry.revision or 0), False)

        try:
            subjects = await stream_subjects(
                self._client, stream=stream, subjects_filter=filter_subject, timeout_seconds=timeout, failure=failure
            )
            read = await asyncio.gather(*(_latest(subject) for subject in subjects), return_exceptions=True)
        except KvError:
            raise
        except Exception as exc:
            # a stream that is gone keeps its type (KvBucketNotFoundError), which list_keys re-opens on
            raise _kv_error(
                f"listing keys of {self._full_name} failed: {exc}", bucket=self._full_name, cause=exc
            ) from exc
        failed = next((outcome for outcome in read if isinstance(outcome, BaseException)), None)
        if failed is not None:
            raise _kv_error(
                f"listing keys of {self._full_name} failed reading a key: {failed}",
                bucket=self._full_name,
                cause=failed,
            ) from failed
        found = [outcome for outcome in read if outcome is not None and not isinstance(outcome, BaseException)]
        return sorted(found, key=lambda latest: latest[1])

    async def purge_removal_markers(self, *, apply: bool = True) -> int:
        """purge every key whose latest message is a delete or purge marker: the bucket OWNER's sweep.

        A delete publishes a marker, and on a bucket with no expiry the marker is the key's one message
        forever: a writer that removes a fresh key per unit of work (a lease per computed answer) fills a
        bounded bucket with them until every write to it is refused. A delete given ``marker_ttl`` leaves
        nothing behind; this removes the markers a bucket already holds, from before that, or from a writer
        still on a release that predates it.

        A stream purge is a management verb, which only the bucket's owner (the hub, for the pod buckets)
        is granted: through any other principal's handle it is refused, or never answered. Each marker is
        purged by its exact subject and only BELOW its own sequence plus one, so a write that lands on the
        key after this read the marker has a higher sequence and is kept: a live entry is never removed,
        however the sweep and a writer interleave.

        :param apply: purge; ``False`` only counts what would be purged
        :ptype apply: bool
        :return: how many markers were purged (or, without ``apply``, found)
        :rtype: int
        :raises KvError: when the listing or a purge fails
        """
        stream = kv_stream_name(self._full_name)
        markers = [
            (subject, sequence)
            for subject, sequence, removed in await self._latest_by_key(stream, f"$KV.{self._full_name}.>")
            if removed
        ]
        if apply:
            js = self._client.jetstream_context()
            for subject, sequence in markers:
                # below the marker's own sequence plus one: the marker and anything older, never a write
                # that landed on the key since the marker was read
                await self._run_op(
                    lambda subject=subject, sequence=sequence: js.purge_stream(
                        stream, subject=subject, seq=sequence + 1
                    ),
                    passthrough=(),
                    failure=f"KV marker purge failed: bucket={self._full_name} subject={subject}",
                )
        log.info(
            "KV removal markers %s",
            "purged" if apply else "found",
            extra={"extra_data": {"bucket": self._full_name, "markers": len(markers)}},
        )
        return len(markers)

    async def purge_aged_removal_markers(
        self, *, before: datetime, from_sequence: int = 1, max_messages: int, apply: bool = True
    ) -> AgedMarkerPurge:
        """purge the delete and purge markers stored before ``before``, one page of the stream walked by sequence.

        The paged form of :meth:`purge_removal_markers` for a bucket whose markers must outlive every read that
        may still hold their revision (the collections L2: :mod:`threetears.core.collections.marker_purge`), and
        whose keys are too many to list at once. ``STREAM.INFO``'s subject listing of a 180,000-key bucket is two
        answers of up to 9 MB, each one ``json.loads`` of about 40 ms on the caller's event loop; this walk asks for
        one message at a time instead (a ``DIRECT.GET`` of the next message at or after a sequence), so no reply
        is larger than one entry and the loop runs between every two.

        In a bucket keeping one revision per key every message is its key's latest, so a marker met by sequence
        is the key's marker. Messages are stored in sequence order, so the walk stops at the first message stored
        at or after ``before``: every message past it is younger. Each marker is purged by its exact subject and
        only below its own sequence plus one, so a write that lands on the key after the walk read it has a
        higher sequence and is kept.

        A stream purge is a management verb only the bucket's OWNER is granted (the hub, for the pod buckets);
        the reads are ``DIRECT.GET``, which the bucket must allow (every bucket the platform declares does).

        :param before: markers stored before this instant are purged; it must carry a timezone
        :ptype before: datetime
        :param from_sequence: the stream sequence to start at: ``1``, or the ``next_sequence`` of the page before
        :ptype from_sequence: int
        :param max_messages: the most messages this page reads
        :ptype max_messages: int
        :param apply: purge; ``False`` only counts what would be purged
        :ptype apply: bool
        :return: what the page read and purged, and where the next page starts
        :rtype: AgedMarkerPurge
        :raises ValueError: when ``before`` is naive or ``max_messages`` is under one
        :raises KvError: when a read or a purge fails, or the server answers a message with no timestamp
        """
        if before.tzinfo is None:
            raise ValueError("purge_aged_removal_markers needs a timezone-aware cutoff")
        if max_messages < 1:
            raise ValueError(f"purge_aged_removal_markers reads at least one message, got {max_messages}")
        stream = kv_stream_name(self._full_name)
        subjects = f"$KV.{self._full_name}.>"
        js = self._client.jetstream_context()
        sequence = max(1, from_sequence)
        read = purged = 0
        oldest: datetime | None = None
        done = False
        while read < max_messages:
            try:
                message = await self._run_op(
                    lambda sequence=sequence: js.get_msg(
                        stream, seq=sequence, subject=subjects, next=True, direct=True
                    ),
                    passthrough=(NatsNotFoundError,),
                    failure=f"KV marker walk failed: bucket={self._full_name} sequence={sequence}",
                )
            except NatsNotFoundError:
                # NOSILENT: no message at or after this sequence -- the walk reached the stream's end
                done = True
                break
            read += 1
            stored = message.time
            if stored is None:
                raise KvError(f"KV marker walk: {self._full_name} answered sequence {message.seq} with no timestamp")
            if stored >= before:
                # stored in sequence order: this and every message after it is younger than the cutoff,
                # and the next page starts at it
                sequence = int(message.seq)
                done = True
                break
            sequence = int(message.seq) + 1
            if not is_kv_removal(message.headers):
                # a value. a marker the SERVER placed (ADR-43) is purged with the rest: it would lapse on its own
                # lifetime, and purging it below its sequence plus one is as safe as purging a client's
                continue
            if oldest is None:
                oldest = stored
            if apply:
                subject = str(message.subject)
                # below the marker's own sequence plus one: the marker and anything older, never a write that
                # landed on the key since the marker was read
                await self._run_op(
                    lambda subject=subject, sequence=sequence: js.purge_stream(stream, subject=subject, seq=sequence),
                    passthrough=(),
                    failure=f"KV marker purge failed: bucket={self._full_name} subject={subject}",
                )
            purged += 1
        return AgedMarkerPurge(read=read, purged=purged, oldest_marker=oldest, next_sequence=sequence, done=done)


@dataclasses.dataclass(frozen=True, slots=True)
class _PendingMove:
    """a renewal's move of one key watch, from :meth:`_KeyWatchConsumer.subscribe_on` until the watch switches.

    :ivar incoming: the watch's inbox subscribed on the renewal's successor
    :ivar due: the old inbox's hold is over, so the watch switches at its next chance (:meth:`_KeyWatchConsumer.move`)
    """

    incoming: _NatsSubscription
    due: bool = False


class _KeyWatchConsumer:
    """one named push consumer on one key, and the inbox subscription it delivers to.

    Built by :meth:`open` and consumed once by :meth:`updates`; :meth:`NatsKvBucket.watch_key`
    replaces it when it goes quiet.

    **A credential renewal moves it rather than losing it.** One made with the client's :class:`ReconnectSignal` is
    counted among its live watches, and a renewal subscribes its inbox on the successor connection too
    (:meth:`subscribe_on`), then, once the old inbox's hold is over, has it take what the old inbox holds and read the
    successor's from there on (:meth:`move`). While both are subscribed, the server pushes each delivery to both; the
    consumer numbers its deliveries 1, 2, 3 ..., so a delivery numbered no later than the last one taken is the other
    copy and is skipped, and one numbered past the next is a delivery neither inbox kept, which ends the consumer for
    its replacement to catch up.

    :param subscription: the core subscription on the consumer's deliver inbox
    :ptype subscription: Any
    :param name: the consumer's name
    :ptype name: str
    :param stream: the bucket's backing stream, which the consumer reads
    :ptype stream: str
    :param subject: the watched key's subject
    :ptype subject: str
    :param heartbeat: the consumer's idle heartbeat
    :ptype heartbeat: timedelta
    :param client: the wrapper client, asked whether it outlives the consumer's connection
    :ptype client: KvStreamClient
    :param pending: how many messages the consumer held for delivery when it was created -- the
        latest message of each matching key, which a prefix watch counts down to know it has caught up
    :ptype pending: int
    :param reconnected: resolved at the client's first reconnect after this consumer's create began, which ends
        :meth:`updates` so the caller replaces it (:class:`ReconnectSignal`); ``None`` for no such signal
    :ptype reconnected: asyncio.Future[None] | None
    :param checked: a one-shot read's consumer (:meth:`NatsChangeLog.records_after`): flow controlled, and its
        :meth:`updates` counts only deliveries as life, never heartbeats, and ends at the first sign of a lost
        delivery (a skipped delivery number, or a heartbeat naming a delivery that never came), so the read fails
        rather than wait on heartbeats for records that will never come
    :ptype checked: bool
    :param window: a one-shot read's hold on its client's read windows: a flow control request is answered only once
        it holds the wide one (:mod:`threetears.nats.read_windows`); ``None`` answers at once
    :ptype window: ReadWindow | None
    """

    __slots__ = (
        "_carried",
        "_checked",
        "_client",
        "_closed",
        "_delivered",
        "_ended_unsequenced",
        "_heartbeat",
        "_lost_delivery",
        "_moved",
        "_name",
        "_pending",
        "_pending_move",
        "_reconnected",
        "_signal",
        "_stream",
        "_subject",
        "_subscription",
        "_wake",
        "_window",
    )

    def __init__(
        self,
        *,
        subscription: _NatsSubscription,
        name: str,
        stream: str,
        subject: str,
        heartbeat: timedelta,
        client: KvStreamClient,
        pending: int = 0,
        reconnected: asyncio.Future[None] | None = None,
        checked: bool = False,
        window: ReadWindow | None = None,
    ) -> None:
        self._reconnected = reconnected
        self._checked = checked
        self._window = window
        # the consumer sequence of the last delivery taken: a checked read's deliveries are numbered 1, 2, 3 ... by
        # the server, so a number skipped is a delivery lost
        self._delivered = 0
        # what showed a checked read a lost delivery, once one did; ``None`` while none has
        self._lost_delivery: str | None = None
        self._subscription = subscription
        self._name = name
        self._stream = stream
        self._subject = subject
        self._heartbeat = heartbeat
        self._client = client
        self._pending = pending
        self._ended_unsequenced = False
        # a renewal's move (:meth:`subscribe_on`, :meth:`move`): the move while it is pending (``None`` with none);
        # what the old inbox still held when the watch moved, taken before anything the successor's holds; and
        # whether the watch reads a subscription a move put it on, where copies arrive and are skipped
        self._pending_move: _PendingMove | None = None
        self._carried: tuple[Msg, ...] = ()
        self._moved = False
        self._closed = False
        # resolved to wake :meth:`updates` while it waits on the inbox, so a move falling due is taken by the reader
        # rather than under it; ``None`` while it is not waiting
        self._wake: asyncio.Future[None] | None = None
        # the client's signal this consumer is counted on, so a renewal moves it; ``None`` for none
        self._signal: ReconnectSignal | None = None

    @property
    def name(self) -> str:
        """the consumer's name.

        :return: the name
        :rtype: str
        """
        return self._name

    @property
    def ended_unsequenced(self) -> bool:
        """whether :meth:`updates` ended on a message whose stream sequence could not be read.

        :return: ``True`` once it has
        :rtype: bool
        """
        return self._ended_unsequenced

    @property
    def lost_delivery(self) -> str | None:
        """what showed a checked read that a delivery was lost, once :meth:`updates` ended on one.

        :return: how it showed, or ``None`` when no delivery was lost
        :rtype: str | None
        """
        return self._lost_delivery

    @property
    def pending(self) -> int:
        """how many messages the consumer held for delivery when it was created.

        :return: the count
        :rtype: int
        """
        return self._pending

    @classmethod
    async def open(
        cls,
        *,
        client: KvStreamClient,
        stream: str,
        subject: str,
        heartbeat: timedelta,
        retry: timedelta,
        op_timeout_seconds: float,
        absence: _StreamAbsence,
        start_seq: int | None = None,
        reconnects: ReconnectSignal | None = None,
        checked: bool = False,
        window: ReadWindow | None = None,
    ) -> _KeyWatchConsumer | None:
        """subscribe a fresh inbox, then create a freshly named consumer delivering to it.

        The inbox is subscribed FIRST so nothing the consumer delivers can arrive before anything
        is listening for it.

        A create the server answers with "stream not found" (``err_code`` 10059) is the bucket being
        absent -- a broker restart on memory storage, until the bucket's declarer creates it again --
        not a refused grant: it goes to ``absence``, which says so without a traceback. Every other
        failure is logged naming the grant to check, since an ungranted create blocks to its deadline.

        :param client: the connected wrapper client
        :ptype client: KvStreamClient
        :param stream: the bucket's backing stream
        :ptype stream: str
        :param subject: the watched key's subject
        :ptype subject: str
        :param heartbeat: the consumer's idle heartbeat
        :ptype heartbeat: timedelta
        :param retry: the pause the caller takes after a failure, for the log line
        :ptype retry: timedelta
        :param op_timeout_seconds: the bucket's ceiling on one KV operation, which bounds the create
        :ptype op_timeout_seconds: float
        :param absence: the watch's record of its bucket being absent, kept across its creates
        :ptype absence: _StreamAbsence
        :param start_seq: deliver every message from this stream sequence on, instead of each subject's
            latest; for a one-shot read of a key's records after a mark
        :ptype start_seq: int | None
        :param reconnects: the client's reconnect signal; the consumer ends at the first reconnect after this
            create begins, so its replacement catches up on whatever the reconnect lost
        :ptype reconnects: ReconnectSignal | None
        :param checked: make a one-shot read's consumer: flow controlled, ending at a lost delivery or at a stall in its
            deliveries
        :ptype checked: bool
        :param window: a one-shot read's hold on its client's read windows, which its flow control answers wait on
        :ptype window: ReadWindow | None
        :return: the consumer, or ``None`` when it could not be created
        :rtype: _KeyWatchConsumer | None
        :raises KvError: when the NATS connection is closed
        """
        raw = client.raw
        if raw.is_closed:
            raise KvError(f"cannot watch {subject}: the NATS connection is closed")
        # taken BEFORE the inbox and the create: a reconnect while the consumer is being made may already have lost
        # one of its first deliveries, so that one ends it too
        reconnected = reconnects.next_reconnect() if reconnects is not None else None
        name = random_consumer_name(_KEY_WATCH_CONSUMER_PREFIX)
        inbox = raw.new_inbox()
        # sender-posture: own-consumer -- an update counts only with the watch consumer's own ack reply
        subscription = await raw.subscribe(inbox)
        config = ConsumerConfig(
            name=name,
            deliver_subject=inbox,
            filter_subject=subject,
            deliver_policy=DeliverPolicy.LAST_PER_SUBJECT if start_seq is None else DeliverPolicy.BY_START_SEQUENCE,
            opt_start_seq=start_seq,
            ack_policy=AckPolicy.NONE,
            idle_heartbeat=heartbeat.total_seconds(),
            # a one-shot read's bytes in flight are held by the server's push flow control, the one byte bound a
            # push consumer has (a pull's max_bytes needs CONSUMER.MSG.NEXT, which no pod is granted:
            # user_jwt.js_api_allow). nats-server v2.14.2 consumer.go: a flow controlled consumer stops sending
            # once its unanswered bytes pass a window (setMaxPendingBytes: JsFlowControlMaxPending 32 MiB / 16 =
            # 2 MiB at first, doubling on each answered request up to 32 MiB), and asks for an answer at half the
            # window (needFlowControl). The client's read windows (threetears.nats.read_windows) hold its answers, so
            # its reads together stay under the connection's max_pending. Without it, cobalt dev 2026-12-16 11:35Z:
            # a ~100k-record (~64 MiB) quiet walk on each of two pods, the server pushed it all, and cut both
            # connections at its per-connection max_pending (64 MiB, "Slow Consumer Detected"), the records in
            # flight lost in the reconnect
            flow_control=True if checked else None,
            inactive_threshold=_KEY_WATCH_INACTIVE_THRESHOLD_SECONDS,
            mem_storage=True,
            # one replica: a short-lived consumer that names none inherits its stream's (R3), and each is then its
            # own 3-peer raft group made and torn down through the meta leader. nats.go's ordered consumers ask R1
            # and memory for the same reason. cobalt dev 2026-12-16: 279 consumers on KV_aibots-epoch-changes, all
            # R3, 127 made in 10 s; nats-0 pinned at its 2 cores, 310 "stream has NO quorum, stalled", 469 new
            # stream leaders, and 206 still there 3 min later because meta could not clean them
            num_replicas=1,
        )
        js = client.jetstream_context()
        consumer: _KeyWatchConsumer | None = None
        try:
            info = await run_bounded(
                lambda: js.add_consumer(stream, config=config),
                timeout=op_timeout_seconds,
                what=f"key watch consumer create on {stream}",
            )
            consumer = cls(
                subscription=subscription,
                name=name,
                stream=stream,
                subject=subject,
                heartbeat=heartbeat,
                client=client,
                pending=int(getattr(info, "num_pending", 0) or 0),
                reconnected=reconnected,
                checked=checked,
                window=window,
            )
        # NOSILENT: logged -- an absent bucket by the watch's absence record, anything else naming the
        # grant to check; the caller pauses and creates another
        except _BOUNDED_CALL_FAILURES as exc:  # a failed create is retried, never raised
            if is_bucket_not_found(exc):
                absence.absent(retry=retry, error=exc)
            else:
                contain(
                    exc,
                    log=log,
                    what=(
                        f"key watch consumer {name} on {subject} could not be created; retrying in "
                        f"{retry.total_seconds():.0f}s. an ungranted create blocks to its deadline -- check "
                        f"this principal's grant on $JS.API.CONSUMER.CREATE.{stream}.*.{subject}: {exc}"
                    ),
                    extra={"subject": subject, "stream": stream, "consumer": name, "error": str(exc)},
                )
            await _drop_subscription(subscription, subject=subject)
            if isinstance(exc, PublishTimeoutError):
                await _delete_abandoned_consumer(
                    client, js, stream=stream, name=name, op_timeout_seconds=op_timeout_seconds
                )
        if consumer is not None:
            absence.present()
            if reconnects is not None:
                # counted only once created: a renewal moves a consumer that exists
                consumer._signal = reconnects
                reconnects.watching(consumer)
            log.debug(
                "key watch consumer created",
                extra={"extra_data": {"subject": subject, "stream": stream, "consumer": name}},
            )
        return consumer

    async def updates(self, *, key: str | None, key_prefix: str = "") -> AsyncGenerator[KvKeyUpdate]:
        """every message the consumer delivers, until its heartbeats stop.

        A message counts only when it carries this consumer's own ack reply: any client in the
        account can get bytes delivered onto the inbox, and only the server's delivery for this
        consumer names it. Anything else is dropped and logged. One of its own whose stream
        sequence cannot be read ends the iteration, with a WARNING, so the caller replaces the
        consumer rather than run on past a message it never yielded.

        :param key: the watched key, carried onto each update; ``None`` for a prefix watch, whose
            updates carry the key their subject names
        :ptype key: str | None
        :param key_prefix: the subject prefix (``$KV.{bucket}.``) stripped from a message's subject
            to name its key, when ``key`` is ``None``
        :ptype key_prefix: str
        :return: the key's messages, in order
        :rtype: AsyncGenerator[KvKeyUpdate]
        :raises KvError: when the NATS connection is closed
        """
        silence = self._heartbeat.total_seconds() * _KEY_WATCH_MISSED_HEARTBEATS
        # the consumer is alive while its own deliveries or heartbeats keep arriving; a refused
        # forgery does not count, so the silence is measured from the last frame that did. a checked read counts
        # only its deliveries: heartbeats with nothing between them are a read that has stopped, which is how
        # cobalt dev's read of 2026-12-16 waited forever (the server cut its connection, the records in flight were
        # lost, and the surviving consumer's heartbeats kept the silence from ever running out)
        last_heard = time.monotonic()
        while True:
            remaining = max(silence - (time.monotonic() - last_heard), 0.0)
            try:
                if remaining <= 0.0:
                    raise TimeoutError
                msg = await self._next_unless_reconnected(remaining)
            except _NatsConnectionClosedError as exc:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    # nats-py answers the cancel of a wait on a closed connection with ConnectionClosedError instead
                    # of the cancellation (Subscription.next_msg). taken for the close, the watch would replace its
                    # consumer and run on, and whoever cancelled it would wait on it forever
                    raise asyncio.CancelledError from exc
                if self._client.is_closed:
                    raise KvError(f"key watch on {self._subject} ended: the NATS connection is closed") from exc
                # NOSILENT: the consumer's connection closed while the client lives on a successor -- a renewal
                # retired it without moving this watch (a move of an earlier renewal still pending, or a renewal
                # that could not subscribe the inbox on its successor). the caller replaces the consumer there, and
                # the replacement's first delivery is the key's latest message, which the watch yields unless it is
                # the one it last yielded.
                log.info(
                    "key watch consumer %s on %s lost its connection to a credential renewal; replacing it",
                    self._name,
                    self._subject,
                    extra={"extra_data": {"subject": self._subject, "consumer": self._name}},
                )
                return
            except TimeoutError:
                if self._checked:
                    # NOSILENT: logged; the read fails, and its caller's next pass reads again
                    log.info(
                        "change log read consumer %s on %s delivered nothing for %.0fs; the read fails",
                        self._name,
                        self._subject,
                        silence,
                        extra={"extra_data": {"subject": self._subject, "consumer": self._name}},
                    )
                    return
                # NOSILENT: a consumer that stopped heartbeating is replaced by the caller
                log.info(
                    "key watch consumer %s on %s missed %d heartbeats; replacing it",
                    self._name,
                    self._subject,
                    _KEY_WATCH_MISSED_HEARTBEATS,
                    extra={"extra_data": {"subject": self._subject, "consumer": self._name}},
                )
                return
            if msg is None:
                # the connection reconnected: what the server pushed while it was down is lost for good (nothing is
                # acknowledged, so nothing is sent again). the caller replaces the consumer, and the replacement
                # redelivers each watched key's latest message, which catches the watch up
                log.info(
                    "key watch consumer %s on %s: the connection reconnected; replacing it to catch up",
                    self._name,
                    self._subject,
                    extra={"extra_data": {"subject": self._subject, "consumer": self._name}},
                )
                return
            headers = msg.headers or {}
            status = headers.get(Header.STATUS) if not msg.data else None
            # a status frame carries no ack reply, so it cannot be traced to this consumer: the
            # barrier for it is the inbox name, drawn from the CSPRNG. a status that ends the
            # consumer moves the watch onto a fresh random inbox, which a sender that forged it
            # does not know.
            if status == _STATUS_IDLE_HEARTBEAT:
                if self._checked:
                    # a heartbeat or a flow control request: no proof of life for a checked read, only answered, and
                    # checked for a delivery lost before it
                    narrow = self._window is not None and not self._window.wide
                    if not await self._checked_control(msg, headers):
                        return
                    if narrow and self._window is not None and self._window.wide:
                        # the wait for the wide window was the gate's, not the consumer's silence: the server sent
                        # nothing past its window meanwhile, as it should
                        last_heard = time.monotonic()
                    continue
                if self._moved and self._heartbeat_shows_a_lost_delivery(headers):
                    # the server sent a delivery before this heartbeat that neither inbox kept for the watch
                    return
                # proof of life, and nothing to yield
                last_heard = time.monotonic()
                continue
            if status is not None:
                # the server ends a consumer this way (``409 Consumer Deleted``, and its kin): replace
                # it now rather than wait out the heartbeats it will never send.
                log.info(
                    "key watch consumer %s on %s got a status frame on its inbox (%s %s); replacing it",
                    self._name,
                    self._subject,
                    status,
                    headers.get(Header.DESCRIPTION, ""),
                    extra={"extra_data": {"subject": self._subject, "consumer": self._name, "status": status}},
                )
                return
            if not delivered_by_own_consumer(msg, stream=self._stream, consumer=self._name, receiver="key watch"):
                # no proof of life: a forgery must not keep a consumer the broker lost looking alive
                continue
            last_heard = time.monotonic()
            try:
                sequence = msg.metadata.sequence
                revision = int(sequence.stream)
                delivery = int(sequence.consumer)
            except (NotJSMessageError, ValueError, IndexError) as exc:
                # a value with no revision cannot be ordered against the next one, and dropping it
                # while the consumer runs on leaves a gap the watcher never hears of -- a prefix
                # watch never even catches up, its pending count waiting on the dropped message. so
                # the consumer ends here: the caller replaces it, and the replacement redelivers the
                # latest message of every watched key with its real revision.
                log.warning(
                    "key watch message on %s carries no stream sequence; replacing the consumer so the "
                    "latest message is redelivered with its revision: %s",
                    self._subject,
                    exc,
                    extra={"extra_data": {"subject": self._subject, "consumer": self._name, "error": str(exc)}},
                )
                self._ended_unsequenced = True
                return
            if self._moved and delivery <= self._delivered:
                # the other connection's copy of a delivery already taken: while a renewal's move overlaps the two
                # inboxes, the consumer pushes each delivery to both
                continue
            if (self._checked or self._moved) and delivery != self._delivered + 1:
                self._delivery_lost(f"delivery {delivery} came after {self._delivered}")
                return
            self._delivered = delivery
            yield self._update_of(
                msg, key=key if key is not None else msg.subject[len(key_prefix) :], revision=revision
            )

    async def _next_unless_reconnected(self, timeout: float) -> Msg | None:
        """the inbox's next frame, or ``None`` once the client has reconnected since this consumer was created.

        Waits on the reconnect itself beside the inbox, so a reconnect ends the wait at once -- not at the next
        heartbeat, and not after a timer. With no signal it is the inbox's ``next_msg`` alone.

        A renewal's move that falls due meanwhile ends the wait too: the watch takes what the old inbox holds, then
        reads the successor's (:meth:`_switch`), within the same ``timeout``.

        :param timeout: the most seconds to wait for a frame
        :ptype timeout: float
        :return: the frame, or ``None`` when the connection has reconnected
        :rtype: Msg | None
        :raises TimeoutError: when no frame arrived within ``timeout``
        :raises nats.errors.ConnectionClosedError: when the consumer's connection closed
        """
        reconnected = self._reconnected
        if reconnected is None:
            msg: Msg = await self._subscription.next_msg(timeout=timeout)
            return msg
        deadline = time.monotonic() + timeout
        frame: Msg | None = None
        while frame is None and not reconnected.done():
            if self._pending_move is not None and self._pending_move.due:
                await self._drop_moved_from(self._switch())
            if self._carried:
                frame, self._carried = self._carried[0], self._carried[1:]
            else:
                frame = await self._next_or_woken(max(deadline - time.monotonic(), 0.0), reconnected)
        return frame

    async def _next_or_woken(self, timeout: float, reconnected: asyncio.Future[None]) -> Msg | None:
        """the inbox's next frame, or ``None`` when the reconnect or a renewal's move ended the wait first.

        :param timeout: the most seconds to wait for a frame
        :ptype timeout: float
        :param reconnected: resolved at the client's next reconnect
        :ptype reconnected: asyncio.Future[None]
        :return: the frame, or ``None`` when woken without one
        :rtype: Msg | None
        :raises TimeoutError: when no frame arrived within ``timeout``
        :raises nats.errors.ConnectionClosedError: when the consumer's connection closed
        """
        # one task a frame: a watch hears a few frames a heartbeat, so this is never a hot path
        receiving = asyncio.create_task(self._subscription.next_msg(timeout=timeout))
        wake: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._wake = wake
        waited: set[asyncio.Future[Any]] = {receiving, reconnected, wake}
        try:
            await asyncio.wait(waited, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._wake = None
            if not wake.done():
                wake.cancel()
            if not receiving.done():
                await cancel_and_wait(receiving)
        frame: Msg | None = None
        if receiving.done() and not receiving.cancelled():
            # a frame that arrived with the reconnect, or the move, is still this consumer's: taken first
            frame = receiving.result()
        return frame

    async def subscribe_on(self, connection: _NatsPyClient) -> _NatsSubscription | None:
        """subscribe this consumer's inbox on a renewal's successor connection, beside the one it reads.

        The first half of a move (:class:`KeyWatchMove`). From the server's processing of this ``SUB`` the consumer
        pushes each delivery to both inboxes; the watch keeps reading the old one until :meth:`move`. Nothing is
        subscribed for a consumer that is closed, or whose move from an earlier renewal is still pending: that
        renewal's connection is the one its watch moves to, and once that one is retired the watch notices the close
        and is replaced.

        :param connection: the successor nats-py connection
        :ptype connection: nats.aio.client.Client
        :return: the inbox's subscription there, or ``None`` when none was made
        :rtype: nats.aio.subscription.Subscription | None
        """
        if self._closed or self._pending_move is not None:
            return None
        # sender-posture: own-consumer -- the same inbox as the one it reads; an update counts only with its own ack
        incoming: _NatsSubscription | None = await connection.subscribe(self._subscription.subject)
        if self._closed and incoming is not None:
            # closed while subscribing: nothing will read it
            await _drop_subscription(incoming, subject=self._subject)
            incoming = None
        if incoming is not None:
            self._pending_move = _PendingMove(incoming)
        return incoming

    async def move(self, incoming: _NatsSubscription, *, hold: float) -> None:
        """after ``hold``, move the watch onto the inbox :meth:`subscribe_on` made, and drop the old one.

        A watch waiting for its next frame is woken and moves itself, so it takes nothing out of turn; one that is
        not waiting -- its caller is busy with the last update -- is moved here, so the old inbox is emptied and
        dropped before its connection drains, however long the caller takes. Never raises.

        :param incoming: the inbox's subscription on the successor
        :ptype incoming: nats.aio.subscription.Subscription
        :param hold: seconds the old inbox stays subscribed beside the successor's first
        :ptype hold: float
        :return: nothing
        :rtype: None
        """
        await asyncio.sleep(hold)
        pending = self._pending_move
        if pending is None or pending.incoming is not incoming or pending.due:
            # dropped meanwhile: the watch was closed, or the renewal gave it up
            return
        self._pending_move = dataclasses.replace(pending, due=True)
        wake = self._wake
        if wake is not None and not wake.done():
            wake.set_result(None)
        elif wake is None:
            await self._drop_moved_from(self._switch())

    async def give_up(self, incoming: _NatsSubscription) -> None:
        """drop the successor's inbox of a renewal that will not complete; the watch reads on where it was.

        :param incoming: the inbox's subscription on the abandoned successor
        :ptype incoming: nats.aio.subscription.Subscription
        :return: nothing
        :rtype: None
        """
        if self._pending_move is None or self._pending_move.incoming is not incoming:
            # already dropped, by the watch's close
            return
        self._pending_move = None
        await _drop_subscription(incoming, subject=self._subject)

    def _switch(self) -> _NatsSubscription | None:
        """read the successor's inbox from here on, taking first what the old one holds; no await, so nothing reads
        either inbox in between.

        :return: the old inbox's subscription, for :meth:`_drop_moved_from`; ``None`` when there was no move to take
        :rtype: nats.aio.subscription.Subscription | None
        """
        pending, previous = self._pending_move, self._subscription
        self._pending_move = None
        moved_from: _NatsSubscription | None = None
        if pending is not None:
            # the deliveries the old inbox already holds come before any the successor's holds that are not copies
            self._carried = (*self._carried, *take_queued_messages(previous))
            self._subscription = pending.incoming
            self._moved = True
            moved_from = previous
        return moved_from

    async def _drop_moved_from(self, previous: _NatsSubscription | None) -> None:
        """drop the inbox a move left; what still arrives there is a copy of what the successor's receives.

        :param previous: the old inbox's subscription, or ``None`` for none
        :ptype previous: nats.aio.subscription.Subscription | None
        :return: nothing
        :rtype: None
        """
        if previous is None:
            return
        log.debug(
            "key watch consumer %s on %s moved to the renewal's successor connection",
            self._name,
            self._subject,
            extra={"extra_data": {"subject": self._subject, "consumer": self._name, "carried": len(self._carried)}},
        )
        await _drop_subscription(previous, subject=self._subject)

    def _lost_across_move(self, how: str) -> None:
        """log a delivery neither inbox kept across a renewal's move; the caller replaces the consumer, and the
        replacement's first delivery is the key's latest message.

        :param how: what showed it
        :ptype how: str
        :return: nothing
        :rtype: None
        """
        log.info(
            "key watch consumer %s on %s lost a delivery across a credential renewal's move (%s); replacing it to "
            "catch up",
            self._name,
            self._subject,
            how,
            extra={"extra_data": {"subject": self._subject, "consumer": self._name}},
        )

    async def _checked_control(self, msg: Msg, headers: Mapping[str, str]) -> bool:
        """take one status-100 frame on a checked read's inbox: answer a flow control request (or the one a heartbeat
        says the consumer is stalled on), and tell whether a heartbeat shows a delivery that never came.

        A status frame carries no ack reply, so it cannot be traced to this consumer: the barrier is the inbox name,
        drawn from the CSPRNG, as for every status frame a watch takes. Only a reply naming this consumer's own flow
        control subject is answered, so a forged frame cannot make the read publish anywhere else.

        :param msg: the frame
        :ptype msg: Msg
        :param headers: its headers
        :ptype headers: Mapping[str, str]
        :return: ``True`` to read on; ``False`` when a delivery was lost or an answer could not be sent, and the
            read fails
        :rtype: bool
        :raises ReadWindowWaitError: when the read's wide window did not come free in time
        """
        if msg.reply and headers.get(Header.DESCRIPTION) == _FLOW_CONTROL_REQUEST:
            return await self._answer_flow_control(msg.reply)
        stalled = headers.get(Header.CONSUMER_STALLED)
        if stalled and not await self._answer_flow_control(stalled):
            return False
        return not self._heartbeat_shows_a_lost_delivery(headers)

    def _heartbeat_shows_a_lost_delivery(self, headers: Mapping[str, str]) -> bool:
        """whether a heartbeat names a later delivery than the last one taken; one that does ends the consumer.

        The server sends a heartbeat after the deliveries before it, on the same inbox (nats-server v2.14.2
        consumer.go sendIdleHeartbeat), so a later delivery it names is one that never arrived (a slow-consumer cut,
        a reconnect, a delivery neither inbox of a move kept). Asked only where deliveries are numbered without a
        gap: a checked read, and a watch a move put on its successor.

        :param headers: the heartbeat's headers
        :ptype headers: Mapping[str, str]
        :return: ``True`` when a delivery was lost, which :meth:`_delivery_lost` has recorded
        :rtype: bool
        """
        sent = _last_consumer_delivery(headers)
        if sent <= self._delivered:
            return False
        self._delivery_lost(f"the server sent delivery {sent}, the last taken is {self._delivered}")
        return True

    def _delivery_lost(self, how: str) -> None:
        """a delivery the consumer numbered and the watch never took: a checked read fails (:meth:`_lost`), and a
        moved watch is replaced (:meth:`_lost_across_move`).

        :param how: what showed it
        :ptype how: str
        :return: nothing
        :rtype: None
        """
        if self._checked:
            self._lost(how)
        else:
            self._lost_across_move(how)

    async def _answer_flow_control(self, reply: str) -> bool:
        """answer the flow control request ``reply`` names, when it is this consumer's own.

        :param reply: the request's reply subject
        :ptype reply: str
        :return: ``True`` once answered, or when the reply is not this consumer's (ignored, logged); ``False`` when
            the answer could not be sent
        :rtype: bool
        :raises ReadWindowWaitError: when the read's wide window did not come free in time
        """
        tokens = reply.split(".")
        if not reply.startswith(_FLOW_CONTROL_PREFIX) or len(tokens) < 5 or tokens[-3:-1] != [self._stream, self._name]:
            log.warning(
                "change log read consumer %s on %s ignored a flow control request not for it",
                self._name,
                self._subject,
                extra={"extra_data": {"subject": self._subject, "consumer": self._name, "claimed_reply": reply[:80]}},
            )
            return True
        if self._window is not None:
            # an answer doubles the consumer's window (nats-server v2.14.2 consumer.go processFlowControl), so it waits
            # for the client's wide read window: the server sends nothing past the narrow window meanwhile, and the
            # connection's reads together stay under its max_pending (threetears.nats.read_windows)
            await self._window.widen()
        raw = self._client.raw
        try:
            # the reply names this consumer's own flow control subject, checked above
            await run_bounded(
                lambda: raw.publish(reply, b""),
                timeout=_FLOW_CONTROL_REPLY_TIMEOUT_SECONDS,
                what=f"flow control answer for {self._name}",
            )
        # NOSILENT: logged; the read fails, and its caller's next pass reads again
        except _BOUNDED_CALL_FAILURES as exc:
            log.info(
                "change log read consumer %s on %s could not answer flow control; the read fails: %s",
                self._name,
                self._subject,
                exc,
                extra={"extra_data": {"subject": self._subject, "consumer": self._name, "error": str(exc)}},
            )
            self._lost_delivery = f"a flow control answer could not be sent: {exc}"
            return False
        return True

    def _lost(self, how: str) -> None:
        """record and log a checked read's lost delivery; the read fails, and its caller's next pass reads again.

        :param how: what showed it
        :ptype how: str
        :return: nothing
        :rtype: None
        """
        self._lost_delivery = how
        log.info(
            "change log read consumer %s on %s lost a delivery (%s); the read fails",
            self._name,
            self._subject,
            how,
            extra={"extra_data": {"subject": self._subject, "consumer": self._name}},
        )

    @staticmethod
    def _update_of(msg: Msg, *, key: str, revision: int) -> KvKeyUpdate:
        """the update a delivered data message carries.

        :param msg: the delivered message, already known to be this consumer's own
        :ptype msg: Msg
        :param key: the watched key
        :ptype key: str
        :param revision: the message's stream sequence, read off its ack reply
        :ptype revision: int
        :return: the update
        :rtype: KvKeyUpdate
        """
        # a client's DEL/PURGE marker, or one the server placed when the key went by age (Nats-Marker-Reason,
        # ADR-43): both are removals (ADR-48 "Retrieving Values"; nats-py 2.16 KeyValue.watch maps them alike).
        # reading only KV-Operation took the server's marker -- no body -- for a live key holding b""
        removed = is_kv_removal(msg.headers)
        return KvKeyUpdate(key=key, value=None if removed else bytes(msg.data), revision=revision)

    async def close(self) -> None:
        """drop the inbox subscription, and a renewal's subscription of it on a successor; the server reaps the
        consumer after its inactivity threshold.

        :return: nothing
        :rtype: None
        """
        # closed FIRST: a renewal subscribing or moving this consumer checks it, and must not leave a subscription on
        # a successor for a consumer nothing reads
        self._closed = True
        if self._signal is not None:
            self._signal.unwatched(self)
        pending, self._pending_move = self._pending_move, None
        if pending is not None:
            await _drop_subscription(pending.incoming, subject=self._subject)
        await _drop_subscription(self._subscription, subject=self._subject)


def _forget_unseen(known: dict[str, tuple[int, bytes]], seen: set[str]) -> list[KvKeyUpdate]:
    """the keys a prefix watch had yielded that its caught-up consumer no longer delivered, forgotten.

    :param known: each yielded key's revision and value; the unseen ones are removed
    :ptype known: dict[str, tuple[int, bytes]]
    :param seen: the keys the current consumer delivered
    :ptype seen: set[str]
    :return: one deleted update per forgotten key
    :rtype: list[KvKeyUpdate]
    """
    gone = sorted(key for key in known if key not in seen)
    for key in gone:
        del known[key]
    return [KvKeyUpdate(key=key, value=None, revision=0) for key in gone]


class _StreamAbsence:
    """one key watch's record of its bucket's stream being absent, kept across its consumer creates.

    Each create names a fresh consumer, so "once per consumer" is once per WATCH: the first create
    answered "stream not found" is logged at INFO, without a traceback, because a bucket on memory
    storage is gone after a broker restart until its declarer creates it again, and every watch on it
    sees the same answer meanwhile. A stream still absent after
    :data:`~threetears.nats.kv_watch.KEY_WATCH_ABSENT_WARN_AFTER` is logged once at WARNING: nothing is recreating it.
    The create that succeeds again logs the return and arms both lines for the next absence.

    :param subject: the watched subject
    :ptype subject: str
    :param stream: the bucket's backing stream
    :ptype stream: str
    """

    __slots__ = ("_since", "_stream", "_subject", "_warned")

    def __init__(self, *, subject: str, stream: str) -> None:
        self._subject = subject
        self._stream = stream
        self._since: float | None = None
        self._warned = False

    def absent(self, *, retry: timedelta, error: BaseException) -> None:
        """record one create answered "stream not found".

        :param retry: the pause before the next create, for the log line
        :ptype retry: timedelta
        :param error: what the create raised, for the log line
        :ptype error: BaseException
        """
        now = time.monotonic()
        extra = {"subject": self._subject, "stream": self._stream, "error": str(error)}
        if self._since is None:
            self._since = now
            log.info(
                "key watch on %s waits for stream %s, which does not exist (a broker restart takes a "
                "memory bucket with it until its declarer creates it again); retrying every %.0fs",
                self._subject,
                self._stream,
                retry.total_seconds(),
                extra={"extra_data": extra},
            )
            return
        absent_for = now - self._since
        if not self._warned and absent_for >= kv_watch.KEY_WATCH_ABSENT_WARN_AFTER.total_seconds():
            self._warned = True
            log.warning(
                "key watch on %s: stream %s has not existed for %.0fs; nothing has recreated the bucket, "
                "so the watch hears no updates until something does",
                self._subject,
                self._stream,
                absent_for,
                extra={"extra_data": {**extra, "absent_seconds": round(absent_for)}},
            )

    def present(self) -> None:
        """record a create that succeeded, logging the stream's return after an absence."""
        if self._since is None:
            return
        log.info(
            "key watch on %s: stream %s exists again after %.0fs; watching",
            self._subject,
            self._stream,
            time.monotonic() - self._since,
            extra={"extra_data": {"subject": self._subject, "stream": self._stream}},
        )
        self._since = None
        self._warned = False


def _last_consumer_delivery(headers: Mapping[str, str]) -> int:
    """the last delivery a consumer's heartbeat says it sent (``Nats-Last-Consumer``); ``0`` when it names none.

    :param headers: the heartbeat's headers
    :ptype headers: Mapping[str, str]
    :return: the delivery number
    :rtype: int
    """
    last = headers.get(Header.LAST_CONSUMER)
    try:
        sent = int(last) if last else 0
    except ValueError:
        sent = 0
    return sent


async def _pause_after_unsequenced(
    consumer: _KeyWatchConsumer, unsequenced: int, *, retry: timedelta, subject: str
) -> int:
    """after a key watch's consumer ends, wait ``retry`` if it ended on an unsequenced message.

    :param consumer: the consumer that just ended
    :ptype consumer: _KeyWatchConsumer
    :param unsequenced: consumers in a row, before this one, that ended that way
    :ptype unsequenced: int
    :param retry: the pause before the replacement is opened
    :ptype retry: timedelta
    :param subject: the watched subject, for the error
    :ptype subject: str
    :return: the new run length: ``0`` when this consumer ended for any other reason
    :rtype: int
    :raises KvError: when :data:`_KEY_WATCH_MAX_UNSEQUENCED` consumers in a row ended that way
    """
    if not consumer.ended_unsequenced:
        return 0
    unsequenced += 1
    if unsequenced >= _KEY_WATCH_MAX_UNSEQUENCED:
        raise KvError(
            f"key watch on {subject} ended: {unsequenced} consumers in a row delivered a message whose stream "
            f"sequence could not be read, so its updates cannot be ordered"
        )
    await asyncio.sleep(retry.total_seconds())
    return unsequenced


#: what nats-py raises for an unsubscribe on a connection that closed or is draining: either way the server keeps
#: no interest in the subscription for long, so :func:`_drop_subscription` counts it dropped
_CONNECTION_GOING_AWAY: Final = (_NatsConnectionClosedError, _NatsConnectionDrainingError)


async def _drop_subscription(subscription: _NatsSubscription, *, subject: str) -> None:
    """unsubscribe a key watch's inbox, logging rather than raising a failure.

    An inbox on a connection that is already closed, or draining, is as good as dropped: the server forgot every
    subscription of a closed connection with it, and a drain unsubscribes each one itself. nats-py refuses the
    unsubscribe of either (``ConnectionClosedError``, ``ConnectionDrainingError``), so that refusal is the drop done,
    said at DEBUG. It is how the inbox of a consumer whose connection a credential renewal retired ends. Any other
    failure is contained, so an operator sees it.

    :param subscription: the core subscription on the deliver inbox
    :ptype subscription: _NatsSubscription
    :param subject: the watched key's subject, for the log line
    :ptype subject: str
    :return: nothing
    :rtype: None
    """
    try:
        await subscription.unsubscribe()
    # NOSILENT: logged at DEBUG; nothing is left to drop on a connection that closed or is draining
    except _CONNECTION_GOING_AWAY as exc:
        log.debug(
            "key watch inbox on %s already closed with its connection (%s); nothing left to unsubscribe",
            subject,
            exc,
            extra={"extra_data": {"subject": subject, "error": str(exc)}},
        )
    # NOSILENT: logged; the consumer behind it is reaped by the server once nothing listens
    except Exception as exc:  # noqa: BLE001 -- teardown continues regardless
        contain(exc, log=log, what=f"key watch unsubscribe on {subject} failed: {exc}")


#: how often :func:`_delete_abandoned_consumer` looks whether the connection is back
_ABANDONED_CONSUMER_POLL_SECONDS: Final = 0.1


async def _delete_abandoned_consumer(
    client: KvStreamClient, js: Any, *, stream: str, name: str, op_timeout_seconds: float
) -> None:
    """delete by name a consumer whose create was abandoned at its deadline, once the connection is back.

    An abandoned create was sent and may still land: the server then holds a consumer nothing listens to, until its
    inactive threshold -- and an overloaded meta leader cannot reap those either. Cobalt dev 2026-12-16: 206 of 279
    short-lived consumers on KV_aibots-epoch-changes were still there 3 minutes after their 30 s threshold. Best
    effort and bounded: waits at most ``op_timeout_seconds`` for the connection, then one delete under the same
    deadline; a consumer that never landed answers "not found", which is as good. Logged either way, never raised.

    :param client: the wrapper client whose current connection is waited on
    :ptype client: KvStreamClient
    :param js: the JetStream context the create ran on
    :ptype js: Any
    :param stream: the consumer's stream
    :ptype stream: str
    :param name: the abandoned consumer's name
    :ptype name: str
    :param op_timeout_seconds: the bound on the wait for the connection, and on the delete
    :ptype op_timeout_seconds: float
    :return: nothing
    :rtype: None
    """
    give_up = time.monotonic() + op_timeout_seconds
    while not client.raw.is_connected:
        if client.is_closed or time.monotonic() >= give_up:
            log.warning(
                "abandoned consumer %s on %s not deleted: the connection did not come back within %.1fs; the server "
                "reaps it at its inactive threshold",
                name,
                stream,
                op_timeout_seconds,
                extra={"extra_data": {"stream": stream, "consumer": name}},
            )
            return
        await asyncio.sleep(_ABANDONED_CONSUMER_POLL_SECONDS)
    try:
        await run_bounded(
            lambda: js.delete_consumer(stream, name),
            timeout=op_timeout_seconds,
            what=f"abandoned consumer delete on {stream}",
        )
    # NOSILENT: logged; "not found" is a create that never landed, anything else leaves it to its inactive threshold
    except _BOUNDED_CALL_FAILURES as exc:  # best effort: the caller is already retrying its own way
        log.info(
            "abandoned consumer %s on %s not deleted: %s",
            name,
            stream,
            exc,
            extra={"extra_data": {"stream": stream, "consumer": name, "error": str(exc)}},
        )
        return
    log.info(
        "abandoned consumer %s on %s deleted",
        name,
        stream,
        extra={"extra_data": {"stream": stream, "consumer": name}},
    )


@runtime_checkable
class KvBucketLike(Protocol):
    """The bucket surface a KV consumer actually uses.

    Structurally identical to :class:`NatsKvBucket`'s public operations, and to the
    in-memory ``FakeKvBucket`` the testing package ships. It exists so a consumer can
    declare the slice it needs instead of the concrete class: the two are interchangeable
    at every call site in the platform, and a signature naming the concrete one forces a
    ``cast`` or a ``type: ignore`` on every test that passes the double.
    """

    @property
    def name(self) -> str: ...

    @property
    def ttl(self) -> timedelta | None: ...

    async def get(self, *, key: str) -> bytes | None: ...

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None: ...

    async def get_latest(self, *, key: str) -> tuple[bytes | None, int]: ...

    async def put(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int: ...

    async def create(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int | None: ...

    async def update(self, *, key: str, value: bytes, revision: int, ttl: timedelta | None = None) -> int | None: ...

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: timedelta | None = None) -> bool: ...

    async def date_created(self) -> datetime: ...

    async def date_begun(self) -> datetime: ...

    async def list_keys(self, *, prefix: str = "") -> list[str]: ...


#: what a declaration runs when its bucket came back EMPTY: the declarer's refill, handed the live
#: handle (``on_restored`` on :meth:`threetears.nats.NatsClient.ensure_kv_bucket`). It runs until
#: it returns; one that raises is retried.
type KvRestoredHook = Callable[[KvBucketLike], Awaitable[None]]


@runtime_checkable
class KvCapable(Protocol):
    """A client that can open KV buckets -- the slice of :class:`NatsClient` that KV code needs.

    Most consumers of a NATS client only ever call ``kv_bucket``: a rate limiter, a replay
    guard, a distributed lock. Naming this instead of ``NatsClient`` says what is actually
    required, and lets the shipped in-memory double satisfy the signature by construction
    rather than by exemption.

    The full ``kv_bucket`` signature is declared rather than a two-argument subset: several
    coordination primitives pass ``storage`` / ``create_if_missing`` / ``history``, and a
    Protocol that omitted them would reject those callers. The shipped in-memory double
    mirrors the same signature, so both satisfy this by construction.
    """

    async def kv_bucket(
        self,
        *,
        name: str,
        ttl: timedelta | None = None,
        storage: str = "memory",
        create_if_missing: bool = True,
        history: int = 1,
        direct: bool | None = None,
    ) -> KvBucketLike: ...


@runtime_checkable
class KvDeclaring(Protocol):
    """A client that can DECLARE or BIND a KV bucket -- the other half of the KV slice.

    Sits beside :class:`KvCapable` and exists for the same stated reason: naming the slice a
    consumer actually requires, rather than the whole :class:`NatsClient`, is what lets an
    in-memory double satisfy the signature by construction instead of by exemption.

    SEPARATE from :class:`KvCapable` rather than folded into it. ``KvCapable`` declares
    ``kv_bucket`` only -- the ordinary open -- and its own docstring rests on that ("most
    consumers of a NATS client only ever call ``kv_bucket``"). Adding a second required method
    there would un-satisfy every double that implements the one method it advertises, across
    every consuming repo, to serve the few callers whose subject is the declaration.
    """

    async def ensure_kv_bucket(
        self,
        *,
        name: str,
        ttl: timedelta | None = None,
        storage: str = "memory",
        history: int = 1,
        direct: bool = True,
        create_if_missing: bool = True,
        owns_bucket: bool = False,
        drop_file_storage: bool = False,
        prefix_namespace: bool = True,
        on_restored: KvRestoredHook | None = None,
        max_bytes: int | None = None,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
        replicas: int | None = None,
        subject_delete_marker_ttl: timedelta | None = None,
    ) -> KvBucketLike:
        """declare a KV bucket's configuration, or bind to one somebody else declared.

        :param name: bucket name suffix, namespace-prefixed by the implementation unless
            ``prefix_namespace`` is ``False``, when it is the bucket's exact name
        :ptype name: str
        :param ttl: time-to-live for entries, or ``None`` for no expiry
        :ptype ttl: timedelta | None
        :param storage: ``"memory"`` or ``"file"``
        :ptype storage: str
        :param history: historical revisions kept per key
        :ptype history: int
        :param direct: the ``allow_direct`` value the bucket must carry
        :ptype direct: bool
        :param create_if_missing: ``True`` declares (create + reconcile); ``False`` binds and
            REFUSES a bucket whose reconciled config differs
        :ptype create_if_missing: bool
        :param owns_bucket: this declarer is the bucket's one owner of its whole shape, so a live
            bucket-wide expiry or history other than the declared one is reconciled in place, and a
            live storage other than the declared one by recreating the bucket empty; only with
            ``create_if_missing`` on memory storage
        :ptype owns_bucket: bool
        :param drop_file_storage: the owner may recreate a bucket it finds live on file storage,
            dropping entries a NATS restart would have kept; only with ``owns_bucket``
        :ptype drop_file_storage: bool
        :param prefix_namespace: ``True`` names the bucket ``{namespace}-{name}``; ``False`` uses
            ``name`` exactly, for a bucket whose bare name is what its grants already say
        :ptype prefix_namespace: bool
        :param on_restored: the declarer's refill, run with the live handle whenever the bucket's
            stream was created again empty after this declaration -- by a restoration after a
            reconnect, or by a self-heal re-open -- until it returns; only with ``create_if_missing``
        :ptype on_restored: KvRestoredHook | None
        :param max_bytes: the most bytes the bucket may hold, a write past it refused; ``None`` for none
        :ptype max_bytes: int | None
        :param still_wanted: asked before a restoration after a reconnect; a declaration no longer
            wanted is forgotten instead of put back
        :ptype still_wanted: Callable[[], Awaitable[bool]] | None
        :param replicas: how many servers hold the bucket; ``None`` creates it on one and asks nothing
            of a live one's placement. an owner reconciles a live bucket's replicas in place
        :ptype replicas: int | None
        :param subject_delete_marker_ttl: turn on the server's limit markers, so a key that goes by age
            (its per-entry TTL, or the bucket's) leaves a ``Nats-Marker-Reason: MaxAge`` marker every
            watcher is told of, living this long (NATS ADR-43, ADR-48); ``None`` asks nothing.
            Enable-only, at least one second, NATS server 2.11+ (:meth:`threetears.nats.NatsClient.
            ensure_kv_bucket` says the whole of it). A declarer passes it for a bucket whose watchers
            must hear an expired key: the platform's ``leases``, whose per-cut claims a replica watches
        :ptype subject_delete_marker_ttl: timedelta | None
        :return: ready bucket handle
        :rtype: KvBucketLike
        :raises ValueError: if ``owns_bucket`` is asked of a bind (``create_if_missing=False``) or of a
            bucket on file storage, or ``drop_file_storage`` without ``owns_bucket``, or ``on_restored``
            of a bind, or ``subject_delete_marker_ttl`` is under one second
        :raises KvBucketNotFoundError: if the bucket does not exist and this call could not create it
        :raises KvError: if bucket creation or binding fails for any other reason
        :raises KvConfigMismatch: if ``create_if_missing`` is ``False`` and the live bucket differs
        """
        ...


@runtime_checkable
class KvDeclaringClient(KvCapable, KvDeclaring, Protocol):
    """A client that can both open and DECLARE KV buckets: what a bucket's owner needs.

    The union of the two slices, for a consumer that declares its bucket and also opens it, such
    as :class:`threetears.core.coordination.ReplayGuard`. :class:`NatsClient` and the testing fake
    satisfy it.
    """


@runtime_checkable
class JetStreamPublisher(Protocol):
    """The slice of :class:`NatsClient` a durable-publish caller needs.

    One method, because that is genuinely all an audit emitter or any other
    fire-and-persist producer uses. Sits beside :class:`KvCapable` for the same reason:
    a signature naming the whole client forces every test that passes a recording double
    to launder it through a cast, which is a hole in exactly the tests that exist to prove
    the right thing was published.
    """

    async def jetstream_publish(self, *, subject: Any, payload: bytes) -> None: ...


@runtime_checkable
class NatsClientLike(KvDeclaring, KvPublisher, TypedSubscriber, JetStreamPublisher, ChangeLogBinder, Protocol):
    """What a holder of the whole client uses of it: :class:`NatsClient` and the testing fake both satisfy it.

    For a consumer that keeps one client and hands it on -- a registry holding the client its
    collections, coordination buckets and listeners are bound with -- rather than taking one slice
    for one call. A field typed by this takes a :class:`NatsClient` in production and
    :class:`threetears.core.testing.kv.FakeNatsClient` in a test, with no cast: the declaring and
    opening of KV buckets, a typed or raw publish and a typed subscription, a JetStream publish, a
    change log, the namespace subjects are built under, the reconnect hook a bucket's declarer
    re-runs after the broker comes back, and a health probe's round trip (``ping``). A consumer that also needs what the fake does not serve
    (requests, durable consumers, object stores) types that one call by its own capability.
    """

    @property
    def namespace(self) -> str:
        """the subject namespace prefix the client was bound with.

        :return: namespace prefix
        :rtype: str
        """
        ...

    async def publish_raw(
        self,
        *,
        subject: Subject,
        payload: bytes,
        reply_to: Subject | None = None,
        pin: PublishPin | None = None,
    ) -> None:
        """publish raw bytes to a subject.

        :param subject: target subject
        :ptype subject: Subject
        :param payload: pre-serialized message bytes
        :ptype payload: bytes
        :param reply_to: optional reply subject
        :ptype reply_to: Subject | None
        :param pin: keeps this publish on the connection a run's first publish used, or ``None``
        :ptype pin: PublishPin | None
        :return: None
        :rtype: None
        """
        ...

    def add_reconnect_callback(self, callback: Callable[[], Awaitable[None]]) -> None:
        """register an async hook run after each successful reconnect.

        :param callback: an argument-less coroutine function
        :ptype callback: Callable[[], Awaitable[None]]
        :return: None
        :rtype: None
        """
        ...

    async def reconnect(self) -> None:
        """reconnect, then run every registered hook in registration order.

        :return: None
        :rtype: None
        """
        ...

    async def ping(self, *, timeout: float = 2.0) -> bool:
        """a round trip to the broker: whether it answered within ``timeout`` (a health probe's question; the
        connection's own state can say connected long after the broker has gone).

        :param timeout: seconds to wait for the answer
        :ptype timeout: float
        :return: whether the broker answered in time
        :rtype: bool
        """
        ...


# ---------------------------------------------------------------------------
# The change log: a KV-shaped stream every key of which keeps its whole history
# ---------------------------------------------------------------------------

#: the header a per-message lifetime rides in (ADR-43); a change log's kept record carries ``never`` in it
_MSG_TTL_HEADER: Final = "Nats-TTL"

#: how long the broker remembers a published ``Nats-Msg-Id``, so a publish retried inside it records once
_CHANGE_LOG_DEDUP_WINDOW_SECONDS: Final = 120.0

#: the records a change log keeps per key: none is ever replaced by a later one of its key
_CHANGE_LOG_HISTORY: Final = 1_000_000_000

#: the per-call deadline of a change log operation
_CHANGE_LOG_OP_TIMEOUT_SECONDS: Final = 5.0

#: the most one :meth:`NatsChangeLog.records_after` takes, its consumer's create and every delivery together, before
#: it closes its consumer and raises. A read whose deliveries stop ends sooner, three heartbeats (15 s) after its last
#: delivery; this bounds one that still trickles. Never a reopen: a read that reopened itself on a stall multiplied
#: consumer creates under load (cobalt dev 2026-12-16: 10 quiet days, then 5,326 NATS warnings in the hour after such
#: reads rolled), so a stalled read fails once and its caller's next pass reads again
_RECORDS_AFTER_DEADLINE_SECONDS: Final = 60.0

#: the server's description of a write whose rollup header the stream does not permit. nats-server v2.12.6 answers
#: it, as ``JSStreamRollupFailedErrF``, for a stream with ``allow_rollup_hdrs`` off or ``deny_purge`` on, and stores
#: nothing (``stream.go:5837-5841`` single, ``jetstream_batching.go:320-324`` clustered). Matched by description, as
#: :data:`_MAX_BYTES_EXCEEDED` is, because the code (10111) is the generic "rollup failed" one;
#: ``test_change_log_rollup_live.py`` pins the code and the description against a real server.
_ROLLUP_NOT_PERMITTED: Final = "rollup not permitted"


async def _stream_info_body(client: KvStreamClient, stream: str, timeout_seconds: float) -> dict[str, Any]:
    """a stream's info as the server writes it: one ``STREAM.INFO``. nats-py's own reading leaves out the time of the
    first message.

    :param client: the connected client
    :ptype client: KvStreamClient
    :param stream: the stream
    :ptype stream: str
    :param timeout_seconds: the most to wait for the answer
    :ptype timeout_seconds: float
    :return: the answer
    :rtype: dict[str, Any]
    :raises APIError: when the server answers with an error; ``NotFoundError`` for a stream it does not hold
    :raises KvError: when the request was not answered
    """
    try:
        raw = await client.request_raw(
            subject=Subject.raw(f"$JS.API.STREAM.INFO.{stream}"),
            payload=b"",
            timeout=timedelta(seconds=timeout_seconds),
        )
    except RequestError as exc:
        raise KvError(f"the info of stream {stream} was not answered: {exc}") from exc
    body: dict[str, Any] = json.loads(raw)
    if body.get("error") is not None:
        APIError.from_error(body["error"])
    return body


def _first_number(info: Any) -> int:
    """the sequence a stream gives its very first message.

    :param info: the stream's info
    :ptype info: Any
    :return: the sequence
    :rtype: int
    """
    return int(getattr(info.config, "first_seq", None) or 1)


def _began_again(info: Any, first_at: str | None) -> bool:
    """whether a change log's stream is back empty after all its servers restarted, though its settings say otherwise.

    Its numbers alone cannot tell: they pass the old ones sooner or later. Its first record can, for as long as it is
    held, and while it was lost no longer than a record is kept, which every declare and every follower's pass is
    well within.

    :param info: the stream's info
    :ptype info: Any
    :param first_at: the time of its first record, or ``None`` when it holds none
    :ptype first_at: str | None
    :return: whether it is
    :rtype: bool
    """
    began = (info.config.metadata or {}).get(CHANGE_LOG_BEGAN_METADATA)
    if began is None:
        return False
    if int(info.state.last_seq or 0) < _first_number(info):
        return True
    return first_at is not None and int(info.state.first_seq) == _first_number(info) and first_at != began


class NatsChangeLog:
    """an append-only log of keyed records over one JetStream stream, whose sequence numbers each record.

    Shaped like a KV bucket -- stream ``KV_{bucket}``, subjects ``$KV.{bucket}.{key}`` -- so a principal's
    ordinary grant on the bucket reads it, but every key keeps its whole history: an append never replaces
    the key's last record, and the sequence the stream assigns an append is that record's number.
    Appends never contend: there is no compare-and-swap, only the broker's own ordering. Memory
    storage, discard-new under ``max_bytes`` (a full log refuses an append, loudly, and evicts nothing),
    and a dedup window, so an append retried with the same ``msg_id`` records once.

    Never created by an append: a log the broker lost stays absent until its declarer (or a restore)
    puts it back, so an append to it fails rather than starting a log no reader can follow.
    """

    def __init__(
        self,
        client: NatsClient,
        name: str,
        bucket: str,
        *,
        op_timeout_seconds: float = _CHANGE_LOG_OP_TIMEOUT_SECONDS,
        read_deadline_seconds: float = _RECORDS_AFTER_DEADLINE_SECONDS,
    ) -> None:
        """bind a change log by its bucket name; no I/O.

        :param client: the connected wrapper client
        :ptype client: NatsClient
        :param name: the bucket's name as :meth:`NatsClient.kv_bucket` takes it, before the namespace
        :ptype name: str
        :param bucket: the namespace-prefixed bucket name
        :ptype bucket: str
        :param op_timeout_seconds: the per-call deadline of a change log operation
        :ptype op_timeout_seconds: float
        :param read_deadline_seconds: the most one :meth:`records_after` takes before it closes its consumer and raises
        :ptype read_deadline_seconds: float
        :return: nothing
        :rtype: None
        """
        self._client = client
        self._name = name
        self._bucket = bucket
        self._stream = f"KV_{bucket}"
        self._op_timeout_seconds = op_timeout_seconds
        self._read_deadline_seconds = read_deadline_seconds

    @property
    def bucket(self) -> str:
        """the bucket name the log is shaped as.

        :return: the name
        :rtype: str
        """
        return self._bucket

    def _subject(self, key: str) -> str:
        """the subject ``key``'s records are appended on.

        :param key: the key
        :ptype key: str
        :return: ``$KV.{bucket}.{key}``
        :rtype: str
        """
        return f"$KV.{self._bucket}.{key}"

    async def _call(self, op: Callable[[], Coroutine[Any, Any, Any]], what: str) -> Any:
        """run one nats-py call under the log's deadline.

        :param op: the call
        :ptype op: Callable[[], Coroutine[Any, Any, Any]]
        :param what: what it does, for the deadline's error
        :ptype what: str
        :return: what the call returned
        :rtype: Any
        """
        return await run_bounded(op, timeout=self._op_timeout_seconds, what=f"{what} on {self._stream}")

    async def declare(
        self,
        *,
        max_age: timedelta,
        max_bytes: int,
        replicas: int | None,
        incarnation: str | None = None,
        first_seq: int | None = None,
        continues: tuple[str, int | None] | None = None,
        restoring: str | None = None,
        anchor: tuple[str, bytes] | None = None,
    ) -> ChangeLogState:
        """create the log when absent, and say what it holds; a live log is kept as it is.

        A log back empty after all its servers restarted is a lost one, though its stream is there (:meth:`state`). It
        is begun again in place: the same stream under another incarnation. With none given, the next one is made from
        the last, so that several that begin it at once agree. What was appended since it came back stays.

        A live log is labelled with its first record when it is not yet
        (:data:`~threetears.nats.change_log.CHANGE_LOG_BEGAN_METADATA`).

        With ``anchor`` (a key and its record) the log is created open only to that key's subject, the record is
        appended, and only then is the log opened to every key: no other record can be the log's first, whoever was
        waiting to append (a writer's publish to any other key meanwhile finds no stream and is refused as absent, and a
        consumer filtered on any other key is refused). WHY: a reset's rollup that removed a record landed before the
        anchor would move the log's first sequence past a follower carried to the log's start. If opening fails after
        the record is in, the log stays open only to that key (FACT: it holds the anchor, every other append is refused
        as absent): the next ``declare`` with an anchor finds it so and finishes it, appending the record first if it is
        not there.

        :param max_age: how long a record is kept
        :ptype max_age: timedelta
        :param max_bytes: the most it holds
        :ptype max_bytes: int
        :param replicas: how many servers hold it; ``None`` one. A broker that is not clustered
            cannot hold more, and gets one, said at WARNING
        :ptype replicas: int | None
        :param incarnation: the incarnation to create it under; ``None`` mints one
        :ptype incarnation: str | None
        :param first_seq: the first sequence it assigns, for a restore that puts records back at their
            old numbers; ``None`` starts at one
        :ptype first_seq: int | None
        :param continues: for a restore, the lost log's incarnation and its sequence from which the restore's
            notes cover every epoch; ``None`` for that sequence when they cover none
        :ptype continues: tuple[str, int | None] | None
        :param restoring: for a restore not yet finished, the lost log's incarnation; it continues nothing
            until :meth:`label_restored`
        :ptype restoring: str | None
        :param anchor: the log's first record, ``(key, value)``; ``None`` opens the log to every key at once
        :ptype anchor: tuple[str, bytes] | None
        :return: what it holds
        :rtype: ChangeLogState
        :raises KvError: when it can be neither created nor read, or (with ``anchor``) not opened
        """
        info, first_at = await self._stream_info()
        every_key = f"$KV.{self._bucket}.>"

        def labels(minted: str) -> dict[str, str]:
            """what a log that begins says of itself."""
            return {
                CHANGE_LOG_INCARNATION_METADATA: incarnation or minted,
                **(
                    {}
                    if continues is None
                    else {
                        CHANGE_LOG_CONTINUES_METADATA: continues[0],
                        CHANGE_LOG_COVERED_FROM_METADATA: "" if continues[1] is None else str(continues[1]),
                    }
                ),
                **({} if restoring is None else {CHANGE_LOG_RESTORING_METADATA: restoring}),
            }

        if info is not None and _began_again(info, first_at):
            lost = str((info.config.metadata or {})[CHANGE_LOG_INCARNATION_METADATA])
            # the server's own labels stay
            others = {key: value for key, value in info.config.metadata.items() if not key.startswith("threetears_")}
            await self._updated(
                dataclasses.replace(
                    info.config,
                    subjects=[every_key if anchor is None else self._subject(anchor[0])],
                    metadata=others | labels(str(uuid5(NAMESPACE_OID, lost))),
                ),
                "begun again",
            )
            log.warning(
                "the change log was back empty after its servers restarted; it is begun again under a new incarnation",
                extra={"extra_data": {"stream": self._stream, "was": lost}},
            )
            info, first_at = await self._stream_info()
            if info is None:
                raise KvBucketNotFoundError(f"change log {self._stream} vanished as it was begun", bucket=self._bucket)
        if info is not None:
            live = self._state_of(info, first_at)
            if anchor is not None:
                await self._open_after(anchor, live.incarnation, info)
            return live if live.tells_its_loss else await self._labelled_with_its_first_record() or live
        js = self._client.jetstream_context()

        def config(count: int) -> StreamConfig:
            """the stream's configuration on ``count`` replicas."""
            return StreamConfig(
                name=self._stream,
                subjects=[every_key if anchor is None else self._subject(anchor[0])],
                storage=StorageType.MEMORY,
                num_replicas=count,
                max_age=max_age.total_seconds(),
                max_bytes=max_bytes,
                discard=DiscardPolicy.NEW,
                # every record a key was given is kept: a KV bind needs a positive history, and one
                # past any table's records in a retention window is a log, not a latest value
                max_msgs_per_subject=_CHANGE_LOG_HISTORY,
                allow_direct=True,
                allow_rollup_hdrs=False,
                deny_delete=True,
                duplicate_window=_CHANGE_LOG_DEDUP_WINDOW_SECONDS,
                first_seq=first_seq,
                metadata=labels(str(uuid7())),
            )

        wanted = replicas or 1
        try:
            await self._call(lambda: js.add_stream(config(wanted)), "change log create")
        except APIError as exc:
            if api_err_code(exc) == _JS_ERR_REPLICAS_UNSUPPORTED and wanted > 1:
                log.warning(
                    "the broker is not clustered; the change log is created on one replica",
                    extra={"extra_data": {"stream": self._stream}},
                )
                await self._call(lambda: js.add_stream(config(1)), "change log create")
            elif api_err_code(exc) != _JS_ERR_STREAM_NAME_IN_USE:
                raise KvError(f"change log {self._stream} could not be created: {exc}") from exc
        except _BOUNDED_CALL_FAILURES as exc:
            raise KvError(f"change log {self._stream} could not be created: {exc}") from exc
        state = await self.state()
        if state is None:
            raise KvBucketNotFoundError(f"change log {self._stream} vanished as it was created", bucket=self._bucket)
        if anchor is not None:
            created, _ = await self._stream_info()
            await self._open_after(anchor, state.incarnation, created)
            opened = await self._labelled_with_its_first_record() or await self.state()
            if opened is None:
                raise KvBucketNotFoundError(f"change log {self._stream} vanished as it was opened", bucket=self._bucket)
            return opened
        return state

    async def _open_after(self, anchor: tuple[str, bytes], incarnation: str, info: Any) -> None:
        """open a log :meth:`declare` created open only to the anchor's subject: append the anchor where its key holds
        no record, then open the log to every key. A log already open is left as it is (one read).

        :param anchor: the anchor's key and record
        :ptype anchor: tuple[str, bytes]
        :param incarnation: the log's incarnation, naming the anchor's append (one record per log inside the dedup
            window, however many declares finish it)
        :ptype incarnation: str
        :param info: the stream's info as just read; ``None`` when it vanished
        :ptype info: Any
        :return: None
        :rtype: None
        :raises KvError: when the log cannot be read, the anchor appended or the log opened
        """
        if info is None:
            raise KvBucketNotFoundError(f"change log {self._stream} is absent", bucket=self._bucket)
        js = self._client.jetstream_context()
        every_key = f"$KV.{self._bucket}.>"
        held = info.config
        if every_key in (held.subjects or []):
            return
        key, value = anchor
        if await self.last(key) is None:
            await self.append(key, value, msg_id=f"anchor-{incarnation}")
        opened = dataclasses.replace(held, subjects=[every_key])
        sent = time.monotonic()
        try:
            await self._call(lambda: js.update_stream(opened), "change log open")
        except APIError as exc:
            raise KvError(f"change log {self._stream} holds its anchor but could not be opened: {exc}") from exc
        except _BOUNDED_CALL_FAILURES as exc:
            raise self._update_failed(
                "its opening to every key",
                "The log holds its anchor and stays closed to every writer: each append is refused as absent, so "
                "every writer's epoch is held, never published. The keeper's next pass declares the log again and "
                "retries the opening",
                exc,
                sent,
            ) from exc

    async def state(self) -> ChangeLogState | None:
        """what the log holds, or ``None`` when it is lost: the broker holds no such stream, or holds it back empty after
        all its servers restarted, whatever was appended to it since (:func:`_began_again`).

        :return: the state
        :rtype: ChangeLogState | None
        :raises KvError: when the stream cannot be read
        """
        info, first_at = await self._stream_info()
        return None if info is None or _began_again(info, first_at) else self._state_of(info, first_at)

    async def _stream_info(self) -> tuple[Any, str | None]:
        """the stream's info and the time of its first record, or ``None`` when the broker holds no such stream: one
        ``STREAM.INFO``, read as the server writes it, since nats-py's own reading leaves that time out.

        :return: the info, and the time as the server says it; no time when the stream holds nothing
        :rtype: tuple[Any, str | None]
        :raises KvError: when the stream cannot be read
        """

        async def ask() -> dict[str, Any]:
            return await _stream_info_body(self._client, self._stream, self._op_timeout_seconds)

        try:
            body = await self._call(ask, "change log info")
        except NatsNotFoundError:
            # NOSILENT: an absent log is an answer, not a failure
            return None, None
        except _OPERATION_FAILURES as exc:
            raise KvError(f"change log {self._stream} could not be read: {exc}") from exc
        held = body.get("state") or {}
        first_at = str(held["first_ts"]) if held.get("messages") and held.get("first_ts") else None
        return StreamInfo.from_response(body), first_at

    async def _updated(self, config: StreamConfig, what: str) -> None:
        """give the stream another configuration.

        :param config: the whole of it
        :ptype config: StreamConfig
        :param what: what that does, for the error
        :ptype what: str
        :return: nothing
        :rtype: None
        :raises KvError: when it was refused or not answered
        """
        js = self._client.jetstream_context()
        sent = time.monotonic()
        try:
            await self._call(lambda: js.update_stream(config), "change log label")
        except APIError as exc:
            raise KvError(f"change log {self._stream} could not be {what}: {exc}") from exc
        except _BOUNDED_CALL_FAILURES as exc:
            raise self._update_failed(
                f"its being {what}", "The log stays as it was; the next declare tries again", exc, sent
            ) from exc

    async def _labelled_with_its_first_record(self) -> ChangeLogState | None:
        """label the log with its first record, when it holds one and has no such label.

        A failure is logged and no more: the log works without it, and a later declare tries again. Until then a
        restart of every server is not noticed.

        :return: what it holds after, or ``None`` when nothing was labelled
        :rtype: ChangeLogState | None
        :raises KvError: when the stream cannot be read
        """
        info, first_at = await self._stream_info()
        if info is None or CHANGE_LOG_BEGAN_METADATA in (info.config.metadata or {}) or not info.state.last_seq:
            return None
        if int(info.state.last_seq) < _first_number(info):
            return None
        began = first_at if int(info.state.first_seq) == _first_number(info) and first_at else BEGAN_BEFORE
        metadata = {**(info.config.metadata or {}), CHANGE_LOG_BEGAN_METADATA: began}
        metadata.setdefault(CHANGE_LOG_INCARNATION_METADATA, self._state_of(info, first_at).incarnation)
        try:
            await self._updated(dataclasses.replace(info.config, metadata=metadata), "labelled with its first record")
        except KvError as exc:
            contain(exc, log=log, what="a change log has no label of its first record; a later declare tries again")
            return None
        return await self.state()

    def _state_of(self, info: Any, first_at: str | None) -> ChangeLogState:
        """what a stream's info says the log holds.

        :param info: the info
        :ptype info: Any
        :param first_at: the time of its first record, or ``None`` when it holds none
        :ptype first_at: str | None
        :return: the state
        :rtype: ChangeLogState
        """
        metadata = info.config.metadata or {}
        incarnation = metadata.get(CHANGE_LOG_INCARNATION_METADATA) or f"created-{info.created}"
        max_bytes = info.config.max_bytes
        continues = metadata.get(CHANGE_LOG_CONTINUES_METADATA) or None
        covered = metadata.get(CHANGE_LOG_COVERED_FROM_METADATA) or ""
        restoring = metadata.get(CHANGE_LOG_RESTORING_METADATA) or None
        return ChangeLogState(
            first_seq=int(info.state.first_seq or 0),
            last_seq=int(info.state.last_seq or 0),
            bytes=int(info.state.bytes or 0),
            max_bytes=int(max_bytes) if max_bytes and max_bytes > 0 else None,
            incarnation=str(incarnation),
            continues=str(continues) if continues else None,
            covered_from=int(covered) if continues and covered.isdigit() else None,
            max_age=timedelta(seconds=float(info.config.max_age)) if info.config.max_age else None,
            restoring=str(restoring) if restoring else None,
            cleanup_floor=published_cleanup_floor(metadata.get(CHANGE_LOG_CLEANUP_FLOOR_METADATA), str(incarnation)),
            open_to_writers=f"$KV.{self._bucket}.>" in (info.config.subjects or []),
            keeps_records=bool(getattr(info.config, "allow_msg_ttl", False)),
            aged_out_through=published_aged_out_through(
                metadata.get(CHANGE_LOG_AGED_OUT_THROUGH_METADATA), str(incarnation)
            ),
            tells_its_loss=CHANGE_LOG_BEGAN_METADATA in metadata,
        )

    async def label_restored(self, *, continues: tuple[str, int | None]) -> ChangeLogState:
        """say the restore is whole: the log now continues ``continues``, and is no longer being restored.

        Written only after a restore's last append, so a follower carries its mark over only to a log that
        holds everything the notes name. Idempotent.

        :param continues: the lost log's incarnation and its sequence from which the notes cover every epoch
        :ptype continues: tuple[str, int | None]
        :return: what it holds after
        :rtype: ChangeLogState
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the stream cannot be read or updated
        """

        def labelled(metadata: dict[str, str], _incarnation: str) -> dict[str, str]:
            """the metadata with the restore's label in place of its being restored."""
            kept = {key: value for key, value in metadata.items() if key != CHANGE_LOG_RESTORING_METADATA}
            kept[CHANGE_LOG_CONTINUES_METADATA] = continues[0]
            kept[CHANGE_LOG_COVERED_FROM_METADATA] = "" if continues[1] is None else str(continues[1])
            return kept

        return await self._relabel(labelled, "labelled restored")

    async def label_cleanup_floor(self, floor: int) -> ChangeLogState:
        """publish the restore window's cleanup floor F in the log's metadata, for its current incarnation
        (:data:`~threetears.nats.change_log.CHANGE_LOG_CLEANUP_FLOOR_METADATA`): what a reader that may not read the
        log by sequence (a pod) reads F from, in the ``STREAM.INFO`` it already reads (:meth:`state`). Only the log's
        owner calls it (a stream update is a management verb no pod is granted), and only when F moved.

        :param floor: F
        :ptype floor: int
        :return: what it holds after
        :rtype: ChangeLogState
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the stream cannot be read or updated
        """

        def published(metadata: dict[str, str], incarnation: str) -> dict[str, str]:
            """the metadata publishing F for the log's incarnation."""
            return {**metadata, CHANGE_LOG_CLEANUP_FLOOR_METADATA: cleanup_floor_metadata(floor, incarnation)}

        return await self._relabel(published, "labelled with its cleanup floor")

    async def label_aged_out_through(self, through: int) -> ChangeLogState:
        """publish how far the log has aged out, N, in its metadata for its current incarnation
        (:data:`~threetears.nats.change_log.CHANGE_LOG_AGED_OUT_THROUGH_METADATA`): what every reader judges age by once a
        kept record holds the log's front (:attr:`~threetears.nats.change_log.ChangeLogState.held_from`). Only the log's
        owner calls it, and only when N moved.

        :param through: N
        :ptype through: int
        :return: what it holds after
        :rtype: ChangeLogState
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the stream cannot be read or updated
        """

        def published(metadata: dict[str, str], incarnation: str) -> dict[str, str]:
            """the metadata publishing N for the log's incarnation."""
            return {**metadata, CHANGE_LOG_AGED_OUT_THROUGH_METADATA: aged_out_through_metadata(through, incarnation)}

        return await self._relabel(published, "labelled with how far it has aged out")

    async def _relabel(self, change: Callable[[dict[str, str], str], dict[str, str]], what: str) -> ChangeLogState:
        """rewrite the stream's metadata through ``change`` (given it and the log's incarnation), and say what it holds.

        :param change: the metadata wanted, from the metadata held and the incarnation
        :ptype change: Callable[[dict[str, str], str], dict[str, str]]
        :param what: what the change does, for errors
        :ptype what: str
        :return: what it holds after
        :rtype: ChangeLogState
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the stream cannot be read or updated
        """
        info, first_at = await self._stream_info()
        if info is None or _began_again(info, first_at):
            raise KvBucketNotFoundError(f"change log {self._stream} is absent", bucket=self._bucket)
        held = dict(info.config.metadata or {})
        incarnation = self._state_of(info, first_at).incarnation
        await self._updated(dataclasses.replace(info.config, metadata=change(held, incarnation)), what)
        state = await self.state()
        if state is None:
            raise KvBucketNotFoundError(f"change log {self._stream} vanished as it was {what}", bucket=self._bucket)
        return state

    async def append(
        self,
        key: str,
        value: bytes,
        *,
        msg_id: str,
        supersedes: bool = False,
        keep: bool = False,
        expected_last: int | None = None,
    ) -> int:
        """append one record under ``key``, and say the sequence the stream gave it.

        With ``keep`` the publish carries ``Nats-TTL: never`` (:data:`~threetears.nats.change_log.KEPT_RECORD_TTL`): the
        record never expires by age, and stays until the log's owner removes it (:meth:`remove_through`). A stream
        without ``allow_msg_ttl`` refuses such a publish (``per-message TTL is disabled``, error 10166, nats-server
        2.12.6), so a writer keeps a record only on a log whose state says it keeps records.

        With ``supersedes`` the publish carries ``Nats-Rollup: sub``: the server stores this record, then drops
        every older record under ``key`` (and no other key's). It stores first and purges after
        (nats-server v2.12.6 ``stream.go:6158-6199``), so a log at its bound refuses it like any append
        (``memstore.go:224``, discard new): a rollup never frees a full log. When the oldest record of the whole
        log is among those dropped, the log's ``first_seq`` moves to the next record it holds.

        :param key: the key
        :ptype key: str
        :param value: the record
        :ptype value: bytes
        :param msg_id: the append's identity: an append retried with it inside the dedup window records once
        :ptype msg_id: str
        :param supersedes: whether this record replaces every older record under ``key``; only the log's
            owner permits it (:meth:`raise_bound` with ``rollups``)
        :ptype supersedes: bool
        :param keep: whether the record never expires by age (the log's owner turns this on: :meth:`raise_bound`
            with ``keep_records``)
        :ptype keep: bool
        :param expected_last: the sequence of the key's last record the log must hold for the append to land (``0``:
            none), sent as ``Nats-Expected-Last-Subject-Sequence``; the server compares it against the key's subject
            alone and stores nothing when it differs. ``None`` sends no expectation
        :ptype expected_last: int | None
        :return: the record's sequence
        :rtype: int
        :raises KvBucketNotFoundError: when the broker holds no such stream; nothing is created
        :raises KvFullError: when the log is at its bound
        :raises KvRollupRefusedError: when ``supersedes`` and the log does not permit rollups; nothing is recorded
        :raises ChangeLogKeyMovedError: when ``expected_last`` is not the key's last record (error 10071); nothing is
            recorded
        :raises KvValueTooLargeError: when the record is over the broker's ``max_payload`` (refused client-side, before
            anything leaves the process: its size and the advertised limit on the error) or the stream's
            ``max_msg_size``; nothing is recorded
        :raises KvError: when the append failed otherwise, or its outcome is unknown
        """
        js = self._client.jetstream_context()
        headers = {"Nats-Msg-Id": msg_id}
        if supersedes:
            headers[Header.ROLLUP] = "sub"
        if keep:
            headers[_MSG_TTL_HEADER] = KEPT_RECORD_TTL
        if expected_last is not None:
            headers[Header.EXPECTED_LAST_SUBJECT_SEQUENCE] = str(expected_last)
        try:
            ack = await publish_bounded(
                js,
                self._subject(key),
                value,
                timeout=self._op_timeout_seconds,
                headers=headers,
            )
        except NatsNoStreamResponseError as exc:
            raise KvBucketNotFoundError(
                f"change log {self._stream} is absent; the append was not recorded", bucket=self._bucket
            ) from exc
        except _NatsMaxPayloadError as exc:
            # refused client-side against the max_payload the server advertised (a NatsError, so it would otherwise
            # read as a failed call, an outage): the same record is refused every time. The limit is read only to
            # report it, never measured against here (as_payload_too_large says why)
            limit = self._client.max_payload
            over = "over" if limit is None or len(value) > limit else "which with its headers is over"
            raise KvValueTooLargeError(
                f"change log {self._stream} refused an append: the record is {len(value)} bytes, {over} the broker's "
                f"max_payload of {limit if limit is not None else 'unknown'} bytes",
                bucket=self._bucket,
                size=len(value),
                limit=limit,
            ) from exc
        except APIError as exc:
            if supersedes and _ROLLUP_NOT_PERMITTED in api_description(exc).lower():
                rollup_refused = KvRollupRefusedError(
                    f"change log {self._stream} refused a superseding append: {exc}", bucket=self._bucket
                )
                rollup_refused.server_error_code = api_err_code(exc)
                raise rollup_refused from exc
            if expected_last is not None and api_err_code(exc) in _JS_ERR_WRONG_LAST_SEQUENCE:
                raise ChangeLogKeyMovedError(
                    f"change log {self._stream} refused an append naming {key}'s last record {expected_last}: {exc}",
                    bucket=self._bucket,
                    key=key,
                ) from exc
            refusal = _refusal_for_its_room_or_size(exc)
            if refusal is not None:
                raise refusal(f"change log {self._stream} refused an append: {exc}", bucket=self._bucket) from exc
            raise KvError(f"change log {self._stream} refused an append: {exc}") from exc
        except PublishError as exc:
            raise KvError(f"change log {self._stream} append failed: {exc}") from exc
        except _BOUNDED_CALL_FAILURES as exc:
            raise KvError(f"change log {self._stream} append failed: {exc}") from exc
        return int(ack.seq)

    async def raise_bound(
        self, max_bytes: int, *, rollups: bool, keep_records: bool = False
    ) -> dict[str, tuple[Any, Any]]:
        """the owner's in-place update of a live log: raise its bound to ``max_bytes``, permit rollups, and with
        ``keep_records`` permit kept records (``allow_msg_ttl``, which NATS never turns off again: a stream update that
        clears it is refused). Turning it on at a shared site is a change to that site, agreed site by site (owner,
        the owner's ruling), so the hub passes it only where its configuration says so.

        Raises the stream's ``max_bytes`` when the live bound is lower, and never lowers it (an unbounded log is
        left unbounded). With ``rollups`` turns ``allow_rollup_hdrs`` on, which JetStream accepts on a live stream;
        it never turns it off. Every other setting is sent back exactly as the server reports it. Only the log's
        owner calls it: a stream update is a management verb no pod is granted. Idempotent: a log already there is
        not updated.

        :param max_bytes: the bound the log should hold at least
        :ptype max_bytes: int
        :param rollups: whether to permit ``supersedes`` appends (:meth:`append`)
        :ptype rollups: bool
        :param keep_records: whether to permit kept appends (:meth:`append` with ``keep``)
        :ptype keep_records: bool
        :return: each setting changed, as ``{field: (before, after)}``; empty when nothing changed
        :rtype: dict[str, tuple[Any, Any]]
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the stream cannot be read or updated
        """
        info, _ = await self._stream_info()
        if info is None:
            raise KvBucketNotFoundError(f"change log {self._stream} is absent", bucket=self._bucket)
        js = self._client.jetstream_context()
        held = info.config
        changes: dict[str, tuple[Any, Any]] = {}
        live_bound = held.max_bytes
        # unset, zero and -1 all mean unbounded, which no bound raises
        if live_bound is not None and 0 < live_bound < max_bytes:
            changes["max_bytes"] = (live_bound, max_bytes)
        if rollups and not held.allow_rollup_hdrs:
            changes["allow_rollup_hdrs"] = (bool(held.allow_rollup_hdrs), True)
        if keep_records and not getattr(held, "allow_msg_ttl", False):
            changes["allow_msg_ttl"] = (False, True)
        if not changes:
            return changes
        updated = dataclasses.replace(held, **{field: after for field, (_before, after) in changes.items()})
        sent = time.monotonic()
        try:
            await self._call(lambda: js.update_stream(updated), "change log update")
        except APIError as exc:
            raise KvError(f"change log {self._stream} could not be updated ({sorted(changes)}): {exc}") from exc
        except _BOUNDED_CALL_FAILURES as exc:
            raise self._update_failed(
                f"its update of {sorted(changes)}",
                "The log keeps its bound and takes no rollups (a reset is appended plainly); the keeper tries the "
                "update again after its next anchor",
                exc,
                sent,
            ) from exc
        return changes

    def _update_failed(self, what: str, state: str, exc: BaseException, sent: float) -> KvError:
        """the error for an in-place update of the log's stream that went unanswered.

        A permissions violation answers the refused request with nothing, exactly as an unreachable broker does; the
        violation reaches only the connection's error callback, which records its subject
        (:meth:`threetears.nats.NatsClient.publish_refused_since`). Where it names this stream's ``STREAM.UPDATE``
        since the update was sent, the owner's grant is the cause, said as such; otherwise the update failed.

        :param what: the update, for the message
        :ptype what: str
        :param state: the state the log is left in, and when it is tried again
        :ptype state: str
        :param exc: what the call raised
        :ptype exc: BaseException
        :param sent: the ``time.monotonic()`` reading the update was sent at
        :ptype sent: float
        :return: the error to raise
        :rtype: KvError
        """
        subject = f"$JS.API.STREAM.UPDATE.{self._stream}"
        refused = self._client.publish_refused_since(f"STREAM.UPDATE.{self._stream}", sent)
        if refused is None:
            return KvError(f"change log {self._stream}: {what} failed: {exc}. {state}.")
        return ChangeLogUpdateRefusedError(
            f"change log {self._stream}: the server refused {what} ({refused!r}): the log's owner (the process "
            f"running its keeper, the hub) lacks stream update on the change-log stream. Grant it {subject}; a "
            f"JsResource.kv(..., scope=None) grant carries it, with STREAM.CREATE and STREAM.INFO. {state}.",
            bucket=self._bucket,
            stream=self._stream,
        )

    def _entry(self, raw: Any) -> ChangeLogEntry:
        """the entry one nats-py stream message is.

        :param raw: the message
        :ptype raw: Any
        :return: the entry
        :rtype: ChangeLogEntry
        """
        subject = str(raw.subject)
        prefix = f"$KV.{self._bucket}."
        headers = getattr(raw, "headers", None) or {}
        return ChangeLogEntry(
            seq=int(raw.seq),
            key=subject[len(prefix) :] if subject.startswith(prefix) else subject,
            value=raw.data or b"",
            kept=headers.get(_MSG_TTL_HEADER) == KEPT_RECORD_TTL,
        )

    async def last(self, key: str) -> ChangeLogEntry | None:
        """the newest record under ``key``, or ``None`` when the log holds none.

        :param key: the key
        :ptype key: str
        :return: the record
        :rtype: ChangeLogEntry | None
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the log cannot be read
        """
        js = self._client.jetstream_context()
        # a direct get's request subject names the key's subject after the stream, so a refusal names the key
        return await self._read(
            lambda: js.get_last_msg(self._stream, self._subject(key), direct=True),
            "last record",
            refused_on=f"{self._stream}.{self._subject(key)}",
        )

    async def at(self, seq: int) -> ChangeLogEntry | None:
        """the record at ``seq``, or ``None`` when the log holds none there.

        Only the log's owner (the hub) may call it: a message get by sequence carries its subject in the request
        body, which no grant can narrow, so no pod is granted it (``subject_permissions``); a pod reads by key
        (:meth:`records_after`). ``tests/enforcement/test_pods_read_the_change_log_by_key.py`` holds the callers.

        :param seq: the sequence
        :ptype seq: int
        :return: the record
        :rtype: ChangeLogEntry | None
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the log cannot be read
        """
        js = self._client.jetstream_context()
        return await self._read(lambda: js.get_msg(self._stream, seq=seq), "record by sequence")

    async def first_held(self, seq: int) -> ChangeLogEntry | None:
        """the first record the log holds at or after ``seq``, of any key, in one message get, or ``None`` when it holds
        none from ``seq`` on.

        What the restore window's floor reads (``held_window_floor``): the log's oldest record may age out between a
        state read and a read of its fixed sequence (about 1.5 records a second on cobalt dev), and the next record held
        bounds the window as well (the owner's ruling 2026-12-15). Reads by sequence, so only the log's owner calls it,
        as :meth:`at`. Key of the read: the log's sequence; one record.

        :param seq: the sequence to look from
        :ptype seq: int
        :return: the record
        :rtype: ChangeLogEntry | None
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the log cannot be read
        """
        js = self._client.jetstream_context()
        every_key = f"$KV.{self._bucket}.>"
        return await self._read(
            lambda: js.get_msg(self._stream, seq=seq, subject=every_key, next=True), "first record held"
        )

    async def oldest_unkept(self, seq: int) -> tuple[int | None, int]:
        """the oldest record at or after ``seq`` that was not appended kept, and how many records were read to find
        it: what the log's owner says the log has aged out through from (the sequence before it).

        Reads by sequence (a message get naming the next record of any key from a sequence on), so only the log's owner
        calls it, as :meth:`at`. Each read past a kept record moves one record on: the cost is the kept records between
        ``seq`` and the answer, plus one. The keeper starts at the number it last published, so a kept record is read
        past once as the log ages past it, never again.

        :param seq: the sequence to look from
        :ptype seq: int
        :return: the record's sequence (``None`` when every record from ``seq`` on is kept, or none is held), and the
            records read
        :rtype: tuple[int | None, int]
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the log cannot be read
        """
        js = self._client.jetstream_context()
        every_key = f"$KV.{self._bucket}.>"
        reads = 0
        at = seq
        while True:
            reads += 1
            try:
                raw = await self._call(
                    partial(js.get_msg, self._stream, seq=at, subject=every_key, next=True), "change log next record"
                )
            except NatsNotFoundError:
                # NOSILENT: no record from ``at`` on, or no stream: told apart by asking for the stream
                if await self.state() is None:
                    raise KvBucketNotFoundError(f"change log {self._stream} is absent", bucket=self._bucket) from None
                return None, reads
            except _BOUNDED_CALL_FAILURES as exc:
                raise KvError(f"change log {self._stream} next record from {at} failed: {exc}") from exc
            headers = raw.headers or {}
            if headers.get(_MSG_TTL_HEADER) != KEPT_RECORD_TTL:
                return int(raw.seq), reads
            at = int(raw.seq) + 1

    async def newest_gone(self, start: int, head: int) -> tuple[int | None, int]:
        """the newest sequence from ``start`` to ``head`` the log no longer holds (aged out, or removed once listed),
        read back from ``head``, and how many records were read to find it: what a writer names as its key's previous
        record where :meth:`oldest_unkept` found no unkept record from ``start`` on (the owner's ruling 2026-12-11
        19:58Z: the writer finds where the log let go itself; no marker record, no clock).

        Reads by sequence (:meth:`at`, one message get a sequence), so only the log's owner calls it, as
        :meth:`oldest_unkept`. Key of the read: the log's sequence, from ``head`` down. Bound: called where every record
        held from ``start`` on is kept, so it reads the kept records appended since the last record that left the log,
        plus one: a burst's commits, never the log's length.

        :param start: the first sequence that may answer
        :ptype start: int
        :param head: the log's head, where the read starts
        :ptype head: int
        :return: the sequence (``None`` when the log holds every one from ``start`` to ``head``), and the records read
        :rtype: tuple[int | None, int]
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvReadRefusedError: when this connection's grant does not name the message get
        :raises KvError: when the log cannot be read
        """
        gone: int | None = None
        reads = 0
        at = head
        while gone is None and at >= max(start, 1):
            reads += 1
            if await self.at(at) is None:
                gone = at
            at -= 1
        return gone, reads

    async def remove_through(self, key: str, seq: int) -> None:
        """remove every record under ``key`` up to and including ``seq``: one purge of the key's subject below
        ``seq + 1``. The log denies deleting one message (``deny_delete``, which a stream update cannot cancel:
        nats-server 2.12.6 answers 10052), so a key's records are removed by subject, never by sequence alone.

        Only the log's owner calls it, for the records the durable list of delta files holds and the log has aged past
        (:meth:`threetears.epoch.EpochGenerationSource.remove_listed`): no pod is granted a purge of the shared log.

        :param key: the key
        :ptype key: str
        :param seq: the newest sequence to remove
        :ptype seq: int
        :return: None
        :rtype: None
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the purge failed
        """
        js = self._client.jetstream_context()
        try:
            await self._call(
                partial(js.purge_stream, self._stream, subject=self._subject(key), seq=seq + 1), "change log purge"
            )
        except NatsNotFoundError:
            raise KvBucketNotFoundError(f"change log {self._stream} is absent", bucket=self._bucket) from None
        except APIError as exc:
            raise KvError(f"change log {self._stream} purge of {key} through {seq} was refused: {exc}") from exc
        except _BOUNDED_CALL_FAILURES as exc:
            raise KvError(f"change log {self._stream} purge of {key} through {seq} failed: {exc}") from exc

    async def next_after(self, key: str, seq: int) -> ChangeLogEntry | None:
        """the first record under ``key`` after ``seq``, or ``None`` when the log holds none.

        A message get whose subject rides in the request body, as :meth:`at`'s does: no pod is granted it, so only
        the log's owner may call it; a pod reads by :meth:`records_after`.

        :param key: the key
        :ptype key: str
        :param seq: the sequence to look past
        :ptype seq: int
        :return: the record
        :rtype: ChangeLogEntry | None
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the log cannot be read
        """
        js = self._client.jetstream_context()
        return await self._read(
            lambda: js.get_msg(self._stream, seq=seq + 1, subject=self._subject(key), next=True), "next record"
        )

    async def _read(
        self, op: Callable[[], Coroutine[Any, Any, Any]], what: str, *, refused_on: str | None = None
    ) -> ChangeLogEntry | None:
        """run one read, telling a missing message from a missing log, and a refused read from a slow one.

        :param op: the nats-py read
        :ptype op: Callable[[], Coroutine[Any, Any, Any]]
        :param what: what it reads, for errors
        :ptype what: str
        :param refused_on: the part of the read's request subject a refusal of it names; the stream's name
            when ``None``
        :ptype refused_on: str | None
        :return: the entry, or ``None`` when the log holds no such message
        :rtype: ChangeLogEntry | None
        :raises KvBucketNotFoundError: when the log is absent
        :raises KvReadRefusedError: when the server refused this connection the read (its grant does not name
            the subject): the request went unanswered and the client heard the violation on its subject
        :raises KvError: when the read failed otherwise
        """
        sent = time.monotonic()
        try:
            raw = await self._call(op, f"change log {what}")
        except NatsNotFoundError:
            # NOSILENT: no such message, or no such stream: told apart by asking for the stream
            if await self.state() is None:
                raise KvBucketNotFoundError(f"change log {self._stream} is absent", bucket=self._bucket) from None
            return None
        except _BOUNDED_CALL_FAILURES as exc:
            refused = self._client.publish_refused_since(refused_on or self._stream, sent)
            if refused is not None:
                raise KvReadRefusedError(
                    f"change log {self._stream} {what} was refused: this connection's grant does not name {refused!r}",
                    subject=refused,
                ) from exc
            raise KvError(f"change log {self._stream} {what} failed: {exc}") from exc
        return self._entry(raw)

    async def watch(
        self,
        key: str,
        *,
        on_open: Callable[[], None] | None = None,
        on_gone: Callable[[], None] | None = None,
    ) -> AsyncGenerator[KvKeyUpdate]:
        """``key``'s newest record, then every later one, through the bucket's key watch.

        :param key: the key
        :ptype key: str
        :param on_open: called each time the watch has a consumer the server took
        :ptype on_open: Callable[[], None] | None
        :param on_gone: called each time that consumer is gone
        :ptype on_gone: Callable[[], None] | None
        :return: the records, as key updates whose revision is the record's sequence
        :rtype: AsyncGenerator[KvKeyUpdate]
        :raises KvError: when the log cannot be bound
        """
        bucket = await self._client.kv_bucket(name=self._name, ttl=None, create_if_missing=False)
        # sender-posture: own-consumer -- a record counts only through the KV key watch, which takes an update only with its own consumer's ack reply
        async with aclosing(
            bucket.watch_key(key=key, token_wildcards="*" in key, on_open=on_open, on_gone=on_gone)
        ) as updates:
            async for update in updates:
                yield update

    async def records_after(self, key: str, seq: int, upto: int) -> list[ChangeLogEntry]:
        """every record under ``key`` (a key, or a filter with ``*`` tokens) after ``seq`` and up to ``upto``.

        Read through ONE named push consumer whose filter rides in its create subject, delivering from
        ``seq + 1``: the one read shape a grant narrowed to some keys admits (a message get by sequence
        names its subject only in the request body, where no grant can narrow it). Bounded: it stops at the
        last message the consumer held when created, or at ``upto``. The consumer is one replica in memory, and
        closed when the read ends, whatever ends it.

        Bounded in bytes too. The consumer is flow controlled, so the server holds at most its window (32 MiB at most,
        nats-server v2.14.2) unread for this read; and the client's reads together hold at most its read windows
        (:attr:`NatsClient.read_windows`): every read a narrow 2 MiB window, one at a time the wide 32 MiB one, so no
        number of reads on the connection passes the 64 MiB the server lets it hold before it cuts it as a slow
        consumer (cobalt dev 2026-12-16 11:35Z: a ~64 MiB quiet walk on each of two pods was cut so, and the records
        in flight were lost in the reconnect).

        Never waits forever and never drops a record, and never opens a second consumer: a read that reopened
        itself on a stall multiplied consumer creates under load (cobalt dev 2026-12-16: 10 quiet days, then 5,326
        NATS warnings in the hour after such reads rolled). So the read raises :class:`KvError` once -- and its
        caller's next pass reads again -- when its consumer cannot be made, when a delivery is lost (a delivery
        number skipped, or a heartbeat naming a delivery that never came: a slow-consumer cut, a reconnect), when
        nothing is delivered for three heartbeats (heartbeats alone are no progress), or past its deadline
        (``read_deadline_seconds``). It never returns fewer records than the range holds.

        :param key: the key or filter
        :ptype key: str
        :param seq: the sequence to read past
        :ptype seq: int
        :param upto: the last sequence wanted
        :ptype upto: int
        :return: the records, in sequence order
        :rtype: list[ChangeLogEntry]
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the records cannot be read whole ("ended early"), or not within the deadline
        :raises ReadWindowWaitError: when the read waited too long for a window on its connection
        """
        if upto <= seq:
            return []
        async with self._client.read_windows.read(f"{self._stream} {key} after {seq}") as window:
            return await self._records_after(key, seq, upto, window)

    async def _records_after(self, key: str, seq: int, upto: int, window: ReadWindow) -> list[ChangeLogEntry]:
        """:meth:`records_after`, holding a read window on the client's connection.

        :param key: the key or filter
        :ptype key: str
        :param seq: the sequence to read past
        :ptype seq: int
        :param upto: the last sequence wanted
        :ptype upto: int
        :param window: the read's hold on the client's read windows, which its consumer's flow control answers wait on
        :ptype window: ReadWindow
        :return: the records, in sequence order
        :rtype: list[ChangeLogEntry]
        :raises KvBucketNotFoundError: when the broker holds no such stream
        :raises KvError: when the records cannot be read whole ("ended early"), or not within the deadline
        """
        subject = self._subject(key)
        absence = _StreamAbsence(subject=subject, stream=self._stream)
        # the create is bounded by the log's per-operation deadline (and an abandoned one deleted), so the read's own
        # deadline covers the deliveries: a create cut off mid-way by it would leave its inbox subscribed
        consumer = await _KeyWatchConsumer.open(
            client=self._client,
            stream=self._stream,
            subject=subject,
            heartbeat=DEFAULT_KEY_WATCH_HEARTBEAT,
            retry=DEFAULT_KEY_WATCH_RETRY,
            op_timeout_seconds=self._op_timeout_seconds,
            absence=absence,
            start_seq=seq + 1,
            checked=True,
            window=window,
        )
        if consumer is None:
            if await self.state() is None:
                raise KvBucketNotFoundError(f"change log {self._stream} is absent", bucket=self._bucket)
            # a read the server cuts before its create's answer arrives ends here, as one cut later ends below
            raise self._read_short(key, seq, [], "its consumer was not created, so the rest could not be read")
        records: list[ChangeLogEntry] = []
        try:
            async with asyncio.timeout(self._read_deadline_seconds):
                whole = await self._read_from(consumer, records, upto)
        except TimeoutError:
            raise self._read_short(
                key, seq, records, f"its deadline of {self._read_deadline_seconds:g}s passed"
            ) from None
        finally:
            await consumer.close()
        if whole:
            return records
        lost = consumer.lost_delivery
        raise self._read_short(
            key, seq, records, f"a delivery was lost ({lost})" if lost else "its consumer delivered nothing more"
        )

    async def _read_from(self, consumer: _KeyWatchConsumer, records: list[ChangeLogEntry], upto: int) -> bool:
        """add to ``records`` what ``consumer`` delivers up to ``upto``; whether that ended the read.

        :param consumer: the read's consumer, delivering from just past ``seq``
        :ptype consumer: _KeyWatchConsumer
        :param records: the records read so far, added to in place
        :ptype records: list[ChangeLogEntry]
        :param upto: the last sequence wanted
        :ptype upto: int
        :return: ``True`` when the read is whole: the consumer delivered all it held when created, or a record
            past ``upto``; ``False`` when it ended short
        :rtype: bool
        """
        wanted = consumer.pending
        if not wanted:
            return True
        prefix = f"$KV.{self._bucket}."
        async with aclosing(consumer.updates(key=None, key_prefix=prefix)) as updates:
            async for update in updates:
                if update.revision > upto:
                    # a record past ``upto`` proves the range read whole, even with none in it (a keyed read of one
                    # sequence that is another key's: generation.change)
                    return True
                records.append(ChangeLogEntry(seq=update.revision, key=update.key, value=update.value or b""))
                if len(records) >= wanted:
                    return True
        return bool(records) and records[-1].seq >= upto

    def _read_short(self, key: str, seq: int, records: list[ChangeLogEntry], why: str) -> KvError:
        """the error a read that ended short raises: the bucket, the key range, how far it read and why it stopped.

        :param key: the key or filter
        :ptype key: str
        :param seq: the sequence the read began past
        :ptype seq: int
        :param records: what it read
        :ptype records: list[ChangeLogEntry]
        :param why: what ended it
        :ptype why: str
        :return: the error
        :rtype: KvError
        """
        reached = records[-1].seq if records else seq
        return KvError(
            f"change log {self._stream}: the read of {key} after {seq} ended early: {len(records)} records "
            f"read through sequence {reached}, then {why}"
        )
