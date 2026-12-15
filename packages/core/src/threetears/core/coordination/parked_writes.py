"""extra writes that failed are parked in NATS and done again in the background until they land.

**Why** (owner rulings, 2026-12-03). A service often does a small extra write after a request's own work is committed:
an audit row, a re-materialisation, a digest refresh, an epoch bump, a leftover cleanup. When that write failed, the
service logged it and still answered "done", so the write was lost without anyone knowing. The rulings:

1. Every such failure is counted by kind, and the write is tried again in the background until it lands.
2. A waiting write survives a restart of the service: it is parked outside the process, in the shared message system
   (a NATS KV bucket on memory storage, three copies, like the platform's other shared state), and any replica picks it
   up. Only a write that failed is parked, so normal traffic pays nothing. Each parked write must be safe to do twice.
3. A write that keeps failing for a reason other than "busy" goes to a stuck pile after :data:`STUCK_AFTER_TRIES`
   tries: kept, counted, on the dashboard, never retried on its own. A person re-runs it (:meth:`ParkedWrites.rerun`) or
   drops it (:meth:`ParkedWrites.drop`). A busy failure never counts toward the limit, so a slow database cannot push a
   good write into the stuck pile.
4. A record (an audit row) is parked as the record itself under its own id (``records=True``), so a second try can
   never write it twice. Everything else is parked as a short note of what to redo and for which key; the redo works
   from the data as it stands then, so an old note can never put stale data over newer data.

**How.** A product registers each kind with its ``redo(key, payload)`` (:meth:`ParkedWrites.register`) and parks an
entry when its extra write fails (:meth:`ParkedWrites.park`). One entry per kind and key: a later park of the same
kind and key replaces the earlier note's payload (its tries and first-parked time are kept), so a burst of failures for
one key parks once. A record kind's entry is never replaced. Every park also rings the bucket's doorbell key.

One replica at a time works the entries, under a lease (:class:`~threetears.core.coordination.lease.KVLease`): it
runs each waiting entry's ``redo``; on success it deletes the entry by compare-and-delete on the revision it read, so an
entry parked again meanwhile stays. Rounds repeat after a wait doubling from the first to the longest of
:data:`~threetears.core.collections.retry_waits.RETRY_WAITS` while anything failed, back to the first after a round
where nothing did. When no entry is left waiting, the holder deletes the doorbell (by its revision, so a ring meanwhile
means another round) and lets the lease go, unless stuck entries (or entries of a kind it has not registered) are left:
then it keeps the lease and the gauges, so the stuck pile stays on the dashboard from exactly one replica, and runs no
round until the next ring. A holder that lets the lease go with entries left (it stops, as in a deploy, or loses the
lease) rings the doorbell after the release, so a running replica takes the lease and the entries over: the pile moves
to that replica's gauges, a replica that knows a kind the old holder did not works its entries, and a lone replica
that lost its lease asks for it again. Everything a replica needs to resume is in the bucket.

**What an idle system pays.** Nothing per request. Each replica holds one watch of the doorbell key: a push consumer
whose only traffic while nothing is parked is the server's heartbeat every
:data:`~threetears.nats.kv_watch.DEFAULT_KEY_WATCH_HEARTBEAT`. There is no lease beat while nothing is parked. While
entries wait, the holder renews its lease every :data:`_LEASE_RENEW_SECONDS` and every other replica asks for it once
every :data:`_LEASE_TTL_SECONDS`.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from threetears.nats.kv_watch import KvKeyWatching
from threetears.nats.subject_permissions import PARKED_WRITES_BUCKET
from threetears.observe import contain, get_logger
from threetears.observe.failures import ResourceBusyError
from threetears.observe.metrics import counter, gauge

from threetears.core.collections.retry_waits import RETRY_WAITS
from threetears.core.coordination.lease import HeldLease, KVLease, LeaseUnavailable
from threetears.core.frozen_state import EMPTY, frozen, with_entry

if TYPE_CHECKING:
    from threetears.nats.kv import KvBucketLike, KvDeclaringClient

__all__ = [
    "MAX_PARKED_PAYLOAD_BYTES",
    "STUCK_AFTER_TRIES",
    "ParkedEntry",
    "ParkedWrites",
    "ParkedWritesUnavailableError",
    "Redo",
    "StuckPage",
]

log = get_logger(__name__)

#: what a kind's redo is: handed the key it was parked under and its payload; returns once the write has landed
type Redo = Callable[[str, bytes], Awaitable[None]]

#: the most payload bytes one entry carries. A note ("redo X for key K") is tens of bytes and an audit row well under
#: a kilobyte; 64 KiB leaves two orders of room and keeps the stored value (base64 and a small envelope, about 90 KiB)
#: far below the 1 MiB a NATS server takes in one message by default (``max_payload``). A larger payload is refused
#: and counted lost (``reason="too_large"``): it is a product bug, never a write the bucket should hold.
MAX_PARKED_PAYLOAD_BYTES: Final = 64 * 1024

#: the most bytes of a key an entry is parked under (UTF-8). Keys are ids (an agent, a record, a schema and table); 256
#: bytes is room for any of them and keeps the stored KV key short. A longer key is refused like an oversize payload.
MAX_PARKED_KEY_BYTES: Final = 256

#: the bucket's bound (each server's copy). Why 32 MiB: an entry is under 1 KiB as the platform parks them, so the
#: bucket holds tens of thousands of distinct waiting writes -- one per kind and key however many times it failed --
#: and still 512 entries at the payload bound; on memory storage on three servers that is at most 96 MiB of the
#: cluster's memory, and only while that much is parked. The bucket refuses a write past it (``discard: new``, as every
#: platform bucket is built): a park then fails and is counted lost, loudly; nothing parked is ever evicted.
PARKED_WRITES_MAX_BYTES: Final = 32 * 1024 * 1024

#: non-busy failures before an entry goes to the stuck pile (the lead's choice with the 2026-12-03 rulings)
STUCK_AFTER_TRIES: Final = 10

#: the lease one retrier holds while it works the entries, and how long a dead holder's hold lasts. 15 s as the
#: write-ledger recovery lease: a replica that dies mid-round is replaced within that
_LEASE_TTL_SECONDS: Final = 15

#: how often the holder renews: a third of the TTL leaves room for two missed renewals
_LEASE_RENEW_SECONDS: Final = 5.0

#: the KV key every park rings, watched by every retrier
_DOORBELL: Final = "doorbell"

#: the first token of every entry's KV key: ``e.<kind>.<key as base64url>``
_ENTRY_PREFIX: Final = "e."

#: how long the marker a delete leaves lives, for the reason a released lease's marker lapses: an entry per kind and
#: key, each deleted when it lands, would otherwise leave one marker per key ever parked in the bounded bucket
_DELETE_MARKER_TTL: Final = timedelta(seconds=5)

#: how often one park tries again when another park of the same kind and key changed the entry between its read and
#: its write; past it the other park's entry stands for both
_PARK_ATTEMPTS: Final = 3

#: how far down an error's causes the busy test looks (a redo that wraps the pool's busy error in its own)
_BUSY_CAUSE_DEPTH: Final = 8

#: the most characters of a failure's text kept in its entry (for the stuck pile's reader)
_ERROR_TEXT_CHARS: Final = 300

#: the pause before a doorbell watch that ended is opened again
_WATCH_RETRY_SECONDS: Final = 5.0

#: a kind's name: one NATS token, short, as a metric label must be bounded
_KIND_GRAMMAR: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: the label a lost park carries when its kind was never registered: the caller's string is not a bounded label
_UNREGISTERED: Final = "unregistered"

#: the stored entry's shape, for an older or newer replica to tell
_ENTRY_VERSION: Final = 1

_PARKED = counter(
    "parked_write_parked_total",
    description="extra writes that failed and were parked to be done again, by kind",
    label_names=("kind",),
)
_LANDED = counter(
    "parked_write_landed_total",
    description="parked writes done again and landed, by kind",
    label_names=("kind",),
)
_LOST = counter(
    "parked_write_lost_total",
    description="extra writes that failed and could not be parked, so are lost, by kind and reason: too_large (payload "
    "or key over its bound, or an empty key), not_registered (no such kind), not_started (parked before start), "
    "could_not_park (the message system refused or did not answer, the bucket full included)",
    label_names=("kind", "reason"),
)
_TRIES_FAILED = counter(
    "parked_write_tries_failed_total",
    description="tries of a parked write that failed, by kind and reason: busy (never counted toward the stuck pile), "
    "other",
    label_names=("kind", "reason"),
)
_STUCK = counter(
    "parked_write_stuck_total",
    description="parked writes moved to the stuck pile after their last allowed non-busy failure, by kind",
    label_names=("kind",),
)
_DROPPED = counter(
    "parked_write_dropped_total",
    description="stuck parked writes an operator dropped, by kind",
    label_names=("kind",),
)
_UNANNOUNCED = counter(
    "parked_write_unannounced_total",
    description="parked writes stored whose doorbell could not be rung: worked at the next park or retrier start",
    label_names=("kind",),
)
_ENTRIES = gauge(
    "parked_write_entries",
    description="parked writes in the bucket by kind and state (waiting, stuck), as the lease holder last counted; "
    "every other replica reports 0, so the sum over replicas is the count",
    label_names=("kind", "state"),
)
_UNKNOWN_KIND_ENTRIES = gauge(
    "parked_write_unknown_kind_entries",
    description="entries of a kind this replica has not registered (parked by other code), left alone, as the lease "
    "holder last counted; every other replica reports 0",
)
_OLDEST_WAITING = gauge(
    "parked_write_oldest_waiting_seconds",
    description="how long the oldest waiting parked write of a kind has waited since it was first parked, as the "
    "lease holder last counted; every other replica reports 0",
    label_names=("kind",),
)


class ParkedWritesUnavailableError(RuntimeError):
    """the parked-writes bucket could not be declared at start: the process must not start without it."""


@dataclass(frozen=True)
class ParkedEntry:
    """one parked write as it is stored.

    :ivar kind: the registered kind whose redo does it
    :ivar key: the key it was parked under (a record kind's: the record's own id)
    :ivar payload: what the redo is handed
    :ivar tries: non-busy failures so far
    :ivar stuck: whether it is in the stuck pile (never retried on its own)
    :ivar parked_at: when it was first parked (seconds since the epoch); a later park of the same kind and key keeps it
    :ivar last_error: the last failure's type and text, cut short; ``None`` before any
    """

    kind: str
    key: str
    payload: bytes
    tries: int
    stuck: bool
    parked_at: float
    last_error: str | None


@dataclass(frozen=True)
class StuckPage:
    """one page of the stuck pile.

    :ivar entries: the stuck entries of this page, in stored-key order
    :ivar next_after: the cursor for the next page (``ParkedWrites.stuck(after=...)``); ``None`` on the last page
    """

    entries: tuple[ParkedEntry, ...]
    next_after: str | None


@dataclass(frozen=True)
class _Kind:
    """a registered kind: its redo, and whether each entry is its own record."""

    name: str
    redo: Redo
    records: bool


@dataclass(frozen=True)
class _Round:
    """what one round found and did.

    :ivar failed: tries that failed this round (busy or not), or a round that could not finish
    :ivar waiting: entries still waiting after it, by kind
    :ivar stuck: entries in the stuck pile, by kind
    :ivar unknown: entries of a kind not registered here
    :ivar oldest: each kind's earliest first-parked time among its waiting entries
    :ivar complete: whether the round read every entry (not cut short by a lost lease or a failed read)
    """

    failed: int
    waiting: Mapping[str, int]
    stuck: Mapping[str, int]
    unknown: int
    oldest: Mapping[str, float]
    complete: bool


def _encode(entry: ParkedEntry) -> bytes:
    """the stored form of an entry.

    :param entry: the entry
    :ptype entry: ParkedEntry
    :return: its JSON bytes
    :rtype: bytes
    """
    return json.dumps(
        {
            "v": _ENTRY_VERSION,
            "kind": entry.kind,
            "key": entry.key,
            "payload": base64.b64encode(entry.payload).decode("ascii"),
            "tries": entry.tries,
            "stuck": entry.stuck,
            "parked_at": entry.parked_at,
            "last_error": entry.last_error,
        },
        separators=(",", ":"),
    ).encode("utf-8")


def _decode(raw: bytes) -> ParkedEntry:
    """an entry from its stored form.

    :param raw: the stored bytes
    :ptype raw: bytes
    :return: the entry
    :rtype: ParkedEntry
    :raises ValueError: when the bytes are not an entry this code can read
    """
    try:
        held: Any = json.loads(raw)
        entry = ParkedEntry(
            kind=str(held["kind"]),
            key=str(held["key"]),
            payload=base64.b64decode(held["payload"], validate=True),
            tries=int(held["tries"]),
            stuck=bool(held["stuck"]),
            parked_at=float(held["parked_at"]),
            last_error=None if held["last_error"] is None else str(held["last_error"]),
        )
    except (KeyError, TypeError, binascii.Error, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"not a parked write: {exc}") from exc
    return entry


def _stored_key(kind: str, key: str) -> str:
    """the KV key an entry of ``kind`` and ``key`` is stored under: one token for the kind, one for the key.

    :param kind: the kind's name
    :ptype kind: str
    :param key: the key
    :ptype key: str
    :return: ``e.<kind>.<key as unpadded base64url>``
    :rtype: str
    """
    token = base64.urlsafe_b64encode(key.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{_ENTRY_PREFIX}{kind}.{token}"


def _error_text(exc: BaseException) -> str:
    """a failure as an entry keeps it: its type and text, cut short.

    :param exc: the failure
    :ptype exc: BaseException
    :return: the text
    :rtype: str
    """
    return f"{type(exc).__name__}: {exc}"[:_ERROR_TEXT_CHARS]


class ParkedWrites:
    """a product's parked writes: park a failed extra write, and (on every replica) work them until they land.

    Build one per process at start, register every kind, then :meth:`start` it::

        parked = ParkedWrites(nats_client, lease=KVLease(nats_client), replicas=config.nats.replicas)
        parked.register("agent-grants", rematerialize_agent_grants)
        parked.register("audit-row", write_audit_row, records=True)
        await parked.start()          # declares the bucket; refuses to start without it
        ...
        except Exception as exc:      # the extra write after the request's own commit
            await parked.park("agent-grants", agent_key, b"")   # the key is text: the thing to redo
        ...
        await parked.stop()

    ``replicas`` is the deployment's NATS replica count (three on every cluster; ``None`` creates the bucket on one
    server, for a local single-node broker only).

    :param nats_client: the connected client that declares the bucket
    :ptype nats_client: KvDeclaringClient
    :param lease: the KV lease factory one retrier at a time holds its lease through (the platform's ``leases``)
    :ptype lease: KVLease
    :param replicas: how many servers hold the bucket
    :ptype replicas: int | None
    :param bucket_name: the bucket's suffix (the client prefixes the namespace)
    :ptype bucket_name: str
    :param max_bytes: the bucket's bound (:data:`PARKED_WRITES_MAX_BYTES`)
    :ptype max_bytes: int
    :param busy_errors: the failures that mean "busy": a try failing with one (or caused by one) is retried
        without counting toward the stuck pile. The default is the platform's one busy marker
        (:class:`~threetears.observe.failures.ResourceBusyError`), which a used-up connection pool's error and a
        datasource driver's busy error both carry
    :ptype busy_errors: tuple[type[BaseException], ...]
    :param clock: wall-clock seconds since the epoch, for when an entry was parked
    :ptype clock: Callable[[], float]
    """

    def __init__(
        self,
        nats_client: KvDeclaringClient,
        *,
        lease: KVLease,
        replicas: int | None,
        bucket_name: str = PARKED_WRITES_BUCKET,
        max_bytes: int = PARKED_WRITES_MAX_BYTES,
        busy_errors: tuple[type[BaseException], ...] = (ResourceBusyError,),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = nats_client
        self._lease = lease
        self._replicas = replicas
        self._bucket_name = bucket_name
        self._max_bytes = max_bytes
        self._busy_errors = busy_errors
        self._clock = clock
        #: every registered kind by name: replaced whole on each registration, never changed in place
        self._kinds: Mapping[str, _Kind] = EMPTY
        self._bucket: KvBucketLike | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def lease_key(self) -> str:
        """the lease one retrier holds while it works the entries.

        :return: the lease's name, as given to the lease factory
        :rtype: str
        """
        return f"parked-writes.{self._bucket_name}"

    def register(self, kind: str, redo: Redo, *, records: bool = False) -> None:
        """register a kind and the function that does its write again.

        ``redo(key, payload)`` MUST be safe to run twice, and MUST work from the data as it stands when it runs, never
        from what the payload remembers of it: an entry can be redone after it landed (a replica that lost its lease
        mid-round, or a success whose delete did not land), and long after it was parked. A redo bounds its own waits
        (a pool's acquire limit, a statement timeout): the lease holder runs one at a time.

        With ``records=True`` each entry is its own record (an audit row): the key is the record's own id and the
        payload the record itself; a second park under the same id never replaces the first, and the redo writes it
        idempotently by that id (an insert that does nothing when the id is there).

        :param kind: the kind's name, one NATS token of at most 64 letters, digits, ``-`` or ``_``
        :ptype kind: str
        :param redo: does the write again; returns once it landed, raises when it did not
        :ptype redo: Redo
        :param records: whether each entry is its own record
        :ptype records: bool
        :return: nothing
        :rtype: None
        :raises ValueError: a name outside the grammar, or one already registered
        """
        if _KIND_GRAMMAR.fullmatch(kind) is None:
            raise ValueError(f"a parked-write kind is 1-64 letters, digits, '-' or '_': {kind!r}")
        if kind in self._kinds:
            raise ValueError(f"parked-write kind {kind!r} is registered already")
        self._kinds = with_entry(self._kinds, kind, _Kind(name=kind, redo=redo, records=records))

    async def start(self) -> None:
        """declare the bucket, ring the doorbell once (what is already parked is worked) and start the retrier.

        :return: nothing
        :rtype: None
        :raises ParkedWritesUnavailableError: the bucket could not be declared; the process must not start without it
        """
        try:
            bucket = await self._client.ensure_kv_bucket(
                name=self._bucket_name,
                storage="memory",
                history=1,
                create_if_missing=True,
                owns_bucket=True,
                drop_file_storage=True,
                max_bytes=self._max_bytes,
                replicas=self._replicas,
            )
        except Exception as exc:
            raise ParkedWritesUnavailableError(
                f"parked writes need the NATS KV bucket {self._bucket_name!r} (namespace-prefixed: "
                f"<namespace>-{self._bucket_name}), on memory storage on {self._replicas} server(s), bounded at "
                f"{self._max_bytes} bytes, and it could not be declared: {type(exc).__name__}: {exc}. This process "
                f"declares it at start; nothing provisions it ahead. To fix: make NATS reachable with JetStream on; "
                f"give JetStream {self._max_bytes} bytes of memory storage free on each of those servers; and let "
                f"this process's NATS user create and update the bucket (its grant in "
                f"threetears.nats.subject_permissions names <namespace>-{self._bucket_name}). There is no setting that "
                f"runs without it: a failed extra write would otherwise be lost again."
            ) from exc
        if not isinstance(bucket, KvKeyWatching):
            raise ParkedWritesUnavailableError(
                f"the parked-writes bucket {bucket.name!r} cannot watch a key, so no retrier can hear a park"
            )
        self._bucket = bucket
        await self._ring(kind=None)
        self._task = asyncio.create_task(self._run(bucket), name=f"parked-writes-{self._bucket_name}")

    async def stop(self) -> None:
        """stop the retrier: a redo in flight is cancelled, the lease is let go and this replica's gauges go to 0.

        :return: nothing
        :rtype: None
        """
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.wait([task])

    async def park(self, kind: str, key: str, payload: bytes) -> bool:
        """park a write that failed, to be done again until it lands. Never raises.

        One entry per kind and key: a later park replaces the earlier payload (keeping its tries and first-parked
        time); an entry in the stuck pile stays as it is, as does a record kind's entry. A park that cannot be stored
        is counted lost by kind and logged at ERROR with the kind and key (never the payload).

        :param kind: a registered kind
        :ptype kind: str
        :param key: what to redo it for (a record kind's: the record's own id)
        :ptype key: str
        :param payload: what the redo is handed, at most :data:`MAX_PARKED_PAYLOAD_BYTES`
        :ptype payload: bytes
        :return: whether the write is parked (``False``: counted lost)
        :rtype: bool
        """
        registered = self._kinds.get(kind)
        label = _UNREGISTERED if registered is None else kind
        reason: str | None = None
        parked = False
        if registered is None:
            reason = "not_registered"
        elif len(payload) > MAX_PARKED_PAYLOAD_BYTES or len(key.encode("utf-8")) > MAX_PARKED_KEY_BYTES or not key:
            reason = "too_large"
        elif self._bucket is None:
            reason = "not_started"
        else:
            try:
                await self._store(self._bucket, registered, key, payload)
                parked = True
            # prawduct:allow prawduct/broad-except -- parking is best-effort by ruling: counted lost, logged at ERROR
            except Exception as exc:
                reason = "could_not_park"
                contain(
                    exc,
                    log=log,
                    what="an extra write failed and could not be parked: it is lost",
                    extra={"kind": kind, "key": key, "error": _error_text(exc)},
                    level="error",
                )
        if parked:
            _PARKED.labels(kind=label).inc()
            await self._ring(kind=label)
        else:
            _LOST.labels(kind=label, reason=reason).inc()
        if reason is not None and reason != "could_not_park":
            log.error(
                "an extra write failed and was not parked: it is lost",
                extra={"extra_data": {"kind": kind, "key": key, "reason": reason, "payload_bytes": len(payload)}},
            )
        return parked

    async def _store(self, bucket: KvBucketLike, kind: _Kind, key: str, payload: bytes) -> None:
        """write the entry: created, or the waiting one's payload replaced; a stuck or record entry is left.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param kind: the kind
        :ptype kind: _Kind
        :param key: the key
        :ptype key: str
        :param payload: the payload
        :ptype payload: bytes
        :return: nothing
        :rtype: None
        """
        stored = _stored_key(kind.name, key)
        fresh = ParkedEntry(
            kind=kind.name, key=key, payload=payload, tries=0, stuck=False, parked_at=self._clock(), last_error=None
        )
        done = False
        attempt = 0
        while not done and attempt < _PARK_ATTEMPTS:
            attempt += 1
            existing = await bucket.get_entry(key=stored)
            if existing is None:
                done = await bucket.create(key=stored, value=_encode(fresh)) is not None
                continue
            raw, revision = existing
            try:
                held = _decode(raw)
            except ValueError as exc:
                contain(exc, log=log, what="a parked entry could not be read; replaced", extra={"key": stored})
                held = fresh
            if kind.records or held.stuck:
                done = True
                continue
            done = (
                await bucket.update(key=stored, value=_encode(replace(held, payload=payload)), revision=revision)
                is not None
            )
        # not done after every attempt: other parks of the same kind and key changed it each time, so it is parked

    async def _ring(self, *, kind: str | None) -> None:
        """ring the doorbell, so a retrier works what is parked. Never raises.

        :param kind: the kind just parked, for the count of one that could not be announced; ``None`` at start
        :ptype kind: str | None
        :return: nothing
        :rtype: None
        """
        bucket = self._bucket
        if bucket is not None:
            try:
                await bucket.put(key=_DOORBELL, value=b"")
            # prawduct:allow prawduct/broad-except -- the entry is stored; worked at the next park or retrier start
            except Exception as exc:
                if kind is not None:
                    _UNANNOUNCED.labels(kind=kind).inc()
                contain(
                    exc,
                    log=log,
                    what="the parked-writes doorbell could not be rung: what is parked is worked at the next park "
                    "or retrier start",
                    extra={"kind": kind},
                    level="error",
                )

    async def rerun(self, kind: str, key: str) -> bool:
        """put a stuck entry back to waiting with its tries at 0, and ring the doorbell.

        :param kind: its kind
        :ptype kind: str
        :param key: its key
        :ptype key: str
        :return: whether a stuck entry was put back (``False``: none there, not stuck, or changed meanwhile)
        :rtype: bool
        :raises ValueError: a kind outside the grammar
        :raises ParkedWritesUnavailableError: before :meth:`start`
        :raises Exception: what the bucket raised
        """
        bucket = self._started_bucket()
        stored = self._checked_key(kind, key)
        existing = await bucket.get_entry(key=stored)
        done = False
        if existing is not None:
            raw, revision = existing
            held = _decode(raw)
            if held.stuck:
                waiting = replace(held, stuck=False, tries=0)
                done = await bucket.update(key=stored, value=_encode(waiting), revision=revision) is not None
        if done:
            log.warning(
                "a stuck parked write was put back to waiting", extra={"extra_data": {"kind": kind, "key": key}}
            )
            await self._ring(kind=None)
        return done

    async def drop(self, kind: str, key: str) -> bool:
        """delete a stuck entry: its write is given up, by a person's decision. Nothing else removes a stuck entry.

        :param kind: its kind
        :ptype kind: str
        :param key: its key
        :ptype key: str
        :return: whether a stuck entry was deleted (``False``: none there, not stuck, or changed meanwhile)
        :rtype: bool
        :raises ValueError: a kind outside the grammar
        :raises ParkedWritesUnavailableError: before :meth:`start`
        :raises Exception: what the bucket raised
        """
        bucket = self._started_bucket()
        stored = self._checked_key(kind, key)
        existing = await bucket.get_entry(key=stored)
        done = False
        if existing is not None:
            raw, revision = existing
            if _decode(raw).stuck:
                done = await bucket.delete(key=stored, revision=revision, marker_ttl=_DELETE_MARKER_TTL)
        if done:
            label = kind if kind in self._kinds else _UNREGISTERED
            _DROPPED.labels(kind=label).inc()
            log.warning("a stuck parked write was dropped", extra={"extra_data": {"kind": kind, "key": key}})
            # the holder counts the pile again
            await self._ring(kind=None)
        return done

    async def stuck(self, *, after: str | None = None, limit: int = 100) -> StuckPage:
        """one page of the stuck pile, in stored-key order.

        Reads the bucket's keys and then one entry at a time until ``limit`` stuck ones are found; the keys are
        bounded by the bucket's own bound.

        :param after: the cursor a previous page returned; ``None`` for the first page
        :ptype after: str | None
        :param limit: the most entries on the page, at least one
        :ptype limit: int
        :return: the page
        :rtype: StuckPage
        :raises ValueError: a ``limit`` under one
        :raises ParkedWritesUnavailableError: before :meth:`start`
        :raises Exception: what the bucket raised
        """
        if limit < 1:
            raise ValueError(f"a page holds at least one entry, got limit={limit}")
        bucket = self._started_bucket()
        keys = sorted(key for key in await bucket.list_keys(prefix=_ENTRY_PREFIX) if after is None or key > after)
        found: list[ParkedEntry] = []
        next_after: str | None = None
        for index, stored in enumerate(keys):
            if len(found) == limit:
                next_after = keys[index - 1]
                break
            existing = await bucket.get_entry(key=stored)
            if existing is None:
                continue
            try:
                entry = _decode(existing[0])
            except ValueError as exc:
                contain(exc, log=log, what="a parked entry could not be read; left as it is", extra={"key": stored})
                continue
            if entry.stuck:
                found.append(entry)
        return StuckPage(entries=tuple(found), next_after=next_after)

    def _started_bucket(self) -> KvBucketLike:
        """the bucket, once started.

        :return: it
        :rtype: KvBucketLike
        :raises ParkedWritesUnavailableError: before :meth:`start`
        """
        if self._bucket is None:
            raise ParkedWritesUnavailableError("parked writes are not started: start() declares the bucket")
        return self._bucket

    def _checked_key(self, kind: str, key: str) -> str:
        """the stored key of ``kind`` and ``key``, the kind's name checked.

        :param kind: the kind
        :ptype kind: str
        :param key: the key
        :ptype key: str
        :return: the stored key
        :rtype: str
        :raises ValueError: a kind outside the grammar
        """
        if _KIND_GRAMMAR.fullmatch(kind) is None:
            raise ValueError(f"a parked-write kind is 1-64 letters, digits, '-' or '_': {kind!r}")
        return _stored_key(kind, key)

    def _is_busy(self, exc: BaseException) -> bool:
        """whether a failure means "busy, nothing ran": one of the busy errors, or caused by one.

        :param exc: the failure
        :ptype exc: BaseException
        :return: whether it is busy
        :rtype: bool
        """
        busy = False
        cause: BaseException | None = exc
        depth = 0
        while cause is not None and not busy and depth < _BUSY_CAUSE_DEPTH:
            busy = isinstance(cause, self._busy_errors)
            cause = cause.__cause__
            depth += 1
        return busy

    async def _run(self, bucket: KvBucketLike) -> None:
        """the retrier: wait for a ring, then work the entries under the lease while there are any.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :return: nothing (runs until cancelled)
        :rtype: None
        """
        rung = asyncio.Event()
        watcher = asyncio.create_task(self._watch(bucket, rung), name=f"parked-writes-doorbell-{self._bucket_name}")
        try:
            while True:
                await rung.wait()
                rung.clear()
                await self._work(bucket, rung)
        finally:
            watcher.cancel()
            await asyncio.wait([watcher])

    async def _watch(self, bucket: KvBucketLike, rung: asyncio.Event) -> None:
        """set ``rung`` on every ring of the doorbell, for as long as the retrier runs.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param rung: what the retrier waits on
        :ptype rung: asyncio.Event
        :return: nothing (runs until cancelled)
        :rtype: None
        """
        assert isinstance(bucket, KvKeyWatching)  # checked at start
        while True:
            try:
                # sender-posture: own-consumer -- a ring counts only with the watch consumer's own ack reply
                async for update in bucket.watch_key(key=_DOORBELL):
                    if not update.deleted:
                        rung.set()
            # prawduct:allow prawduct/broad-except -- the watch is opened again; a ring missed meanwhile is looked for
            except Exception as exc:
                contain(exc, log=log, what="the parked-writes doorbell watch ended; it is opened again")
                rung.set()
            await asyncio.sleep(_WATCH_RETRY_SECONDS)

    async def _work(self, bucket: KvBucketLike, rung: asyncio.Event) -> None:
        """take the lease and work the entries; another replica holding it is left to them.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param rung: set again when the work must be looked at again
        :ptype rung: asyncio.Event
        :return: nothing
        :rtype: None
        """
        held: HeldLease | None = None
        try:
            held = await self._lease.hold(
                self.lease_key,
                ttl=_LEASE_TTL_SECONDS,
                renew_every=_LEASE_RENEW_SECONDS,
                name="the parked-writes retrier lease",
            )
        except LeaseUnavailable:
            held = None
        # prawduct:allow prawduct/broad-except -- the lease is asked for again after one lease time
        except Exception as exc:
            contain(exc, log=log, what="the parked-writes retrier could not ask for its lease; asked again")
        if held is None:
            await self._look_again_later(bucket, rung)
        else:
            # a holder stopped (a deploy cancels it here) or one that lost its lease may leave entries behind
            left = True
            try:
                left = await self._hold_and_work(bucket, held, rung)
            finally:
                await held.release()
                self._report(None)
                if left:
                    await self._hand_on(rung)

    async def _hand_on(self, rung: asyncio.Event) -> None:
        """the lease was let go with entries left: ring, so a running replica takes the lease and the entries.

        Why a ring: a holder with only stuck or unknown-kind entries left deletes the doorbell, and the other replicas
        ask for the lease again only while it rings (:meth:`_look_again_later`), so without one the pile would go
        unworked and off every replica's gauges until the next park. It is rung after the release, so the lease is
        free when the ring is heard, and only when a holder stops or loses its lease, never per round: a pile nobody
        can work costs one round per hand-over, not a busy loop. ``rung`` is set for this replica too, so after a
        lost lease it asks again even when the ring could not be written.

        :param rung: this replica's rings
        :ptype rung: asyncio.Event
        :return: nothing
        :rtype: None
        """
        await self._ring(kind=None)
        rung.set()

    async def _look_again_later(self, bucket: KvBucketLike, rung: asyncio.Event) -> None:
        """another replica works the entries: after one lease time, look again while the doorbell still rings.

        A holder that died leaves its lease to lapse within that time and its doorbell rung, so this replica takes
        the work over.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param rung: set when the doorbell still rings
        :ptype rung: asyncio.Event
        :return: nothing
        :rtype: None
        """
        await asyncio.sleep(_LEASE_TTL_SECONDS)
        try:
            ringing = await bucket.get_entry(key=_DOORBELL) is not None
        # prawduct:allow prawduct/broad-except -- unread is read as still ringing: the lease is asked for again
        except Exception as exc:
            contain(exc, log=log, what="the parked-writes doorbell could not be read; the lease is asked for again")
            ringing = True
        if ringing:
            rung.set()

    async def _hold_and_work(self, bucket: KvBucketLike, held: HeldLease, rung: asyncio.Event) -> bool:
        """rounds under the lease until nothing waits (and nothing is stuck), or the lease is lost.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param held: the lease
        :ptype held: HeldLease
        :param rung: the doorbell's rings
        :ptype rung: asyncio.Event
        :return: whether entries may be left (the lease was lost); ``False`` once a round found none
        :rtype: bool
        """
        first, most = RETRY_WAITS
        wait = first
        working = True
        while working and held.held:
            seen = await self._doorbell(bucket)
            rung.clear()
            done = await self._round(bucket, held)
            self._report(done)
            if done.failed or not done.complete:
                await asyncio.sleep(wait)
                wait = min(wait * 2, most)
                continue
            wait = first
            if sum(done.waiting.values()):
                continue
            cleared = await self._clear_doorbell(bucket, seen)
            if not cleared:
                # rung while the round ran: another round at once
                continue
            if sum(done.stuck.values()) or done.unknown:
                # the pile stays on this replica's gauges: wait for the next ring (a park, a rerun, a drop)
                await self._until_rung_or_lost(rung, held)
            else:
                working = False
        return working

    async def _doorbell(self, bucket: KvBucketLike) -> int | None:
        """the doorbell's revision as a round starts, or ``None`` when it is not rung (or could not be read).

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :return: the revision
        :rtype: int | None
        """
        revision: int | None = None
        try:
            entry = await bucket.get_entry(key=_DOORBELL)
            revision = None if entry is None else entry[1]
        # prawduct:allow prawduct/broad-except -- a doorbell not read is never cleared: the round runs again
        except Exception as exc:
            contain(exc, log=log, what="the parked-writes doorbell could not be read")
            revision = -1
        return revision

    async def _clear_doorbell(self, bucket: KvBucketLike, seen: int | None) -> bool:
        """delete the doorbell rung at ``seen``; a ring since (a newer revision) stays.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param seen: the revision read as the round started; ``None`` for none, ``-1`` for unread
        :ptype seen: int | None
        :return: whether nothing rang since the round started
        :rtype: bool
        """
        cleared = seen is None
        if seen is not None and seen >= 0:
            try:
                cleared = await bucket.delete(key=_DOORBELL, revision=seen, marker_ttl=_DELETE_MARKER_TTL)
            # prawduct:allow prawduct/broad-except -- a doorbell left rung costs one more round, never a lost write
            except Exception as exc:
                contain(exc, log=log, what="the parked-writes doorbell could not be cleared; another round runs")
        return cleared

    async def _until_rung_or_lost(self, rung: asyncio.Event, held: HeldLease) -> None:
        """wait for the next ring, or the lease's loss.

        :param rung: the doorbell's rings
        :ptype rung: asyncio.Event
        :param held: the lease
        :ptype held: HeldLease
        :return: nothing
        :rtype: None
        """
        ring = asyncio.ensure_future(rung.wait())
        lost = asyncio.ensure_future(held.until_lost())
        try:
            await asyncio.wait([ring, lost], return_when=asyncio.FIRST_COMPLETED)
        finally:
            ring.cancel()
            lost.cancel()
            await asyncio.wait([ring, lost])

    async def _round(self, bucket: KvBucketLike, held: HeldLease) -> _Round:
        """one pass over every entry: each waiting one of a registered kind is done again.

        Holds the bucket's keys (bounded by its bound) and one entry at a time, never every entry at once.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param held: the lease, looked at before each entry
        :ptype held: HeldLease
        :return: what it found and did
        :rtype: _Round
        """
        # function-local tallies, handed out read-only in the result
        waiting: dict[str, int] = {}
        stuck: dict[str, int] = {}
        oldest: dict[str, float] = {}
        failed = 0
        unknown = 0
        complete = True
        try:
            keys = await bucket.list_keys(prefix=_ENTRY_PREFIX)
        # prawduct:allow prawduct/broad-except -- a round that cannot list is a failed round: tried after the wait
        except Exception as exc:
            contain(exc, log=log, what="the parked writes could not be listed; tried again after a wait")
            keys = []
            complete = False
        for stored in keys:
            if not held.held:
                complete = False
                break
            try:
                outcome = await self._entry(bucket, stored)
            # prawduct:allow prawduct/broad-except -- the entry stays as it is and is read again next round
            except Exception as exc:
                contain(exc, log=log, what="a parked write could not be read or settled", extra={"key": stored})
                complete = False
                continue
            if outcome is None:
                continue
            state, entry, tried_and_failed = outcome
            failed += tried_and_failed
            if state == "unknown":
                unknown += 1
            elif state == "stuck":
                stuck[entry.kind] = stuck.get(entry.kind, 0) + 1
            elif state == "waiting":
                waiting[entry.kind] = waiting.get(entry.kind, 0) + 1
                oldest[entry.kind] = min(oldest.get(entry.kind, entry.parked_at), entry.parked_at)
        return _Round(
            failed=failed,
            waiting=frozen(waiting),
            stuck=frozen(stuck),
            unknown=unknown,
            oldest=frozen(oldest),
            complete=complete,
        )

    async def _entry(self, bucket: KvBucketLike, stored: str) -> tuple[str, ParkedEntry, int] | None:
        """read one entry and, when it waits, do it again and settle it.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param stored: its stored key
        :ptype stored: str
        :return: ``None`` when it is gone; else its state after (``landed``, ``waiting``, ``stuck``, ``unknown``), the
            entry, and 1 when a try failed (else 0)
        :rtype: tuple[str, ParkedEntry, int] | None
        :raises Exception: what the bucket raised
        """
        found = await bucket.get_entry(key=stored)
        result: tuple[str, ParkedEntry, int] | None = None
        if found is not None:
            raw, revision = found
            entry: ParkedEntry | None
            try:
                entry = _decode(raw)
            except ValueError as exc:
                contain(exc, log=log, what="a parked entry could not be read; left as it is", extra={"key": stored})
                entry = None
            kind = None if entry is None else self._kinds.get(entry.kind)
            if entry is None or kind is None:
                result = ("unknown", entry or _unreadable(stored), 0)
            elif entry.stuck:
                result = ("stuck", entry, 0)
            else:
                result = await self._try(bucket, kind, entry, stored, revision)
        return result

    async def _try(
        self, bucket: KvBucketLike, kind: _Kind, entry: ParkedEntry, stored: str, revision: int
    ) -> tuple[str, ParkedEntry, int]:
        """do one waiting entry again and settle it by its revision.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :param kind: its kind
        :ptype kind: _Kind
        :param entry: the entry as read
        :ptype entry: ParkedEntry
        :param stored: its stored key
        :ptype stored: str
        :param revision: the revision it was read at
        :ptype revision: int
        :return: its state after, the entry, and 1 when the try failed
        :rtype: tuple[str, ParkedEntry, int]
        :raises Exception: what the bucket raised settling it
        """
        failure: Exception | None = None
        try:
            await kind.redo(entry.key, entry.payload)
        # prawduct:allow prawduct/broad-except -- a failed redo is counted, kept and tried again (or stuck)
        except Exception as exc:
            failure = exc
            busy = self._is_busy(exc)
            contain(
                exc,
                log=log,
                what="a parked write was busy; it is tried again without counting"
                if busy
                else "a parked write failed; it is tried again until the stuck pile's limit",
                extra={"kind": kind.name, "key": entry.key, "tries_before": entry.tries},
            )
        result: tuple[str, ParkedEntry, int]
        if failure is None:
            _LANDED.labels(kind=kind.name).inc()
            # by its revision: an entry parked again while its redo ran stays, and is done again
            removed = await bucket.delete(key=stored, revision=revision, marker_ttl=_DELETE_MARKER_TTL)
            result = ("landed", entry, 0) if removed else ("waiting", entry, 0)
        elif self._is_busy(failure):
            _TRIES_FAILED.labels(kind=kind.name, reason="busy").inc()
            result = ("waiting", entry, 1)
        else:
            _TRIES_FAILED.labels(kind=kind.name, reason="other").inc()
            tries = entry.tries + 1
            after = replace(entry, tries=tries, stuck=tries >= STUCK_AFTER_TRIES, last_error=_error_text(failure))
            settled = await bucket.update(key=stored, value=_encode(after), revision=revision) is not None
            if settled and after.stuck:
                _STUCK.labels(kind=kind.name).inc()
                log.error(
                    "a parked write failed its last allowed try and is in the stuck pile: a person re-runs or drops it",
                    extra={
                        "extra_data": {"kind": kind.name, "key": entry.key, "tries": tries, "error": after.last_error}
                    },
                )
                result = ("stuck", after, 1)
            else:
                result = ("waiting", after if settled else entry, 1)
        return result

    def _report(self, done: _Round | None) -> None:
        """set this replica's gauges from a round; ``None`` (not holding) sets them to 0.

        :param done: the round, or ``None``
        :ptype done: _Round | None
        :return: nothing
        :rtype: None
        """
        now = self._clock()
        for kind in self._kinds:
            waiting = 0 if done is None else done.waiting.get(kind, 0)
            stuck = 0 if done is None else done.stuck.get(kind, 0)
            first = None if done is None else done.oldest.get(kind)
            _ENTRIES.labels(kind=kind, state="waiting").set(waiting)
            _ENTRIES.labels(kind=kind, state="stuck").set(stuck)
            _OLDEST_WAITING.labels(kind=kind).set(0.0 if first is None else max(0.0, now - first))
        _UNKNOWN_KIND_ENTRIES.set(0 if done is None else done.unknown)


def _unreadable(stored: str) -> ParkedEntry:
    """a stand-in for an entry that could not be read, counted with the unknown kinds.

    :param stored: its stored key
    :ptype stored: str
    :return: the stand-in
    :rtype: ParkedEntry
    """
    return ParkedEntry(kind="", key=stored, payload=b"", tries=0, stuck=False, parked_at=0.0, last_error=None)
