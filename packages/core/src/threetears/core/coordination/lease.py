"""KVLease — TTL-bounded distributed mutex over NATS JetStream KV.

generalizes the ownership-token + expiry-in-value pattern used
historically by the hub's login-lockout tracking (since migrated to
:class:`~aibots.hub.security.collections.LoginLockoutCollection`, a
durable three-tier ``BaseCollection`` — not a candidate for this
primitive, since lockout state must survive pod restarts and counts
failures rather than granting exclusive ownership) into a reusable
primitive for cross-pod coordination (workspace bind locks, leader
election, fencing tokens).

usage::

    lease = KVLease(nats_client, bucket_name="leases")
    handle = await lease.acquire("workspace/customer-x/path")
    async with handle:
        ...

to HOLD a lease across real work, renewed in the background and told when it is lost::

    held = await lease.hold("git-writer.story-1", ttl=timedelta(seconds=30), renew_every=timedelta(seconds=10))
    ...                        # watch held.lost / await held.until_lost()
    await held.release()       # or: async with held: ...

the same from synchronous code (a CLI, a batch script), renewed on :mod:`threetears.core.sync`'s
shared loop while the calling thread works::

    with lease.hold_sync("set.june", ttl=60, renew_every=20, max_wait_seconds=600) as held:
        ...                    # held.check() raises LeaseLost once it is lost

to hold keys in a bucket ANOTHER owner declared and handed over already bound, as readers that
test a key's existence see them (a writer's claim, a registration)::

    lease = KVLease(None, bucket=pointers, pod_id=replica, expire_entries=True)
    held = await lease.hold(key, ttl=ttl, renew_every=ttl / 3, retake=True)

``expire_entries`` gives each entry a NATS per-key TTL, so a holder that stops renewing loses the
KEY itself, not only its envelope's expiry; ``retake`` takes back an entry that went away (it lapsed
through an outage, or NATS lost the bucket) instead of reporting the lease lost.

``nats_client`` is the canonical
:class:`threetears.nats.kv.KvCapable` wrapper. the lease opens its
bucket via :meth:`KvCapable.kv_bucket` so all CAS / miss semantics
flow through :class:`KvBucketLike`'s typed return shape (``None`` on
conflict instead of raising :class:`KeyWrongLastSequenceError`).

all KV envelope payloads flow through
:func:`threetears.core.serialization.serialize_to_json` /
:func:`deserialize_from_json` so UUID, datetime, Decimal round-trip
correctly with the rest of the codebase.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid7

from threetears.core.serialization import deserialize_from_json, json_datetime, serialize_to_json
from threetears.core.sync import run as run_sync
from threetears.nats.errors import KvError, LockLossReason
from threetears.nats.subject_permissions import POD_STATE_BUCKET
from threetears.observe import contain, get_logger

from threetears.core.collections.l2_degrade import degrade_l2
from threetears.core.coordination._owner_scope import owner_scoped_key, validated_key_scope
from threetears.core.coordination.pod_state import PodStateBucket

if TYPE_CHECKING:
    # From the submodule, not the package: these three are Protocols that
    # `threetears.nats` stopped re-exporting when its nats-py-backed surface went lazy.
    # Annotation-only, so the eager `kv` import here costs an L1 consumer nothing.
    from threetears.nats.kv import KvBucketLike, KvCapable

__all__ = [
    "HeldLease",
    "KVLease",
    "LeaseHandle",
    "LeaseHolding",
    "LeaseLossReason",
    "LeaseLost",
    "LeaseTimeout",
    "LeaseUnavailable",
    "RELEASED_MARKER_TTL",
    "SyncHeldLease",
]

log = get_logger(__name__)

#: the longest a release waits for a renewal already in flight to be answered: one KV operation's own
#: ceiling (``threetears.nats.kv.KvTimings.op_timeout_seconds``, which bounds every KV round trip; a
#: test pins the two equal). A renewal unanswered by then is not coming back in time to matter, and
#: waiting longer -- the TTL, as a release once did -- stretches every owner's shutdown by that much.
RENEWAL_ANSWER_WAIT_SECONDS: Final[float] = 10.0

#: how long the marker a release leaves lives before the server removes it. A KV delete publishes a
#: marker, and on the shared ``leases`` bucket (one revision, no expiry) that marker was the released
#: key's one message forever: a host that takes a lease per unique key (a build lock per computed
#: answer) filled the bounded bucket with them until every lease write on the platform was refused.
#: This is the marker's lifetime, not a cache's freshness and not a lease's: the release has already
#: landed when it starts, and an acquire that lands on the key before it lapses replaces it. Long
#: enough for an acquire racing the release (a create that finds the marker and swaps against its
#: revision) to finish against it; short enough that a bucket holds a few seconds of releases at most.
#: The same lifetime serves every key a holder removes from that bucket when the thing it names ends (a writer's
#: or a copy's beat on a clean stop, or removed by the recovery once stale): those keys carry a process id, so each
#: removal's marker was a key no one writes again, kept until the hub's next start swept it.
RELEASED_MARKER_TTL: Final[timedelta] = timedelta(seconds=5)

#: the name this module's own release reads it by
_RELEASED_MARKER_TTL: Final[timedelta] = RELEASED_MARKER_TTL

#: the ``table`` label a pod-state bucket that cannot be opened is counted under (``threetears_l2_degraded_total``),
#: the one :mod:`~threetears.core.coordination.pod_state` counts its own failed carries and removals under
_POD_STATE_SCOPE: Final = "pod_state"

#: why a held lease was lost (:attr:`HeldLease.lost_reason`): the one vocabulary
#: :func:`~threetears.core.coordination.nats_distributed_lock` reports too, so it is that enum, under the name
#: this module's callers read.
LeaseLossReason = LockLossReason


class LeaseUnavailable(LookupError):
    """raised by :meth:`KVLease.acquire` when fail-fast path finds lease held.

    caller requested ``max_wait_seconds == 0`` and key is currently owned by
    live holder. subclasses :class:`LookupError` so callers may catch broadly
    or narrowly.
    """


class LeaseTimeout(TimeoutError):
    """raised by :meth:`KVLease.acquire` when wait deadline elapses.

    caller's ``max_wait_seconds`` expired before lease became free.
    subclasses :class:`TimeoutError`.
    """


class LeaseLost(RuntimeError):
    """raised by refresh or release when ownership has silently changed.

    another holder took over (entry expired, got reclaimed) or a concurrent
    CAS advanced the revision underneath us. caller's handle is no longer
    valid; caller should abort whatever work the lease protected.

    :ivar reason: what the refresh found -- the entry gone (:attr:`LeaseLossReason.EXPIRED`) or
        another holder's (:attr:`LeaseLossReason.TAKEN`); ``None`` when the raiser did not say
    """

    def __init__(self, *args: object, reason: LeaseLossReason | None = None) -> None:
        """record the message and, when known, why the lease is gone.

        :param args: the exception's message arguments
        :ptype args: object
        :param reason: why the lease is gone, or ``None``
        :ptype reason: LeaseLossReason | None
        :return: None
        :rtype: None
        """
        super().__init__(*args)
        self.reason = reason


@dataclass(frozen=True)
class LeaseHolding:
    """who holds a lease now, and since when: what :meth:`KVLease.held` answers.

    :ivar holder: the holder's ``pod_id``
    :ivar acquired_at: when this holder took the lease. Renewals keep it, so it names one holding:
        a holder that lets go and takes the lease again has another
    """

    holder: str
    acquired_at: datetime

    @classmethod
    def of(cls, value: bytes) -> LeaseHolding | None:
        """who holds a lease, read from its stored entry's value -- what a watcher of the key is pushed. A renewal
        keeps both fields, so a watcher tells a renewal (the same holding) from a new holder by comparing them. The
        entry's expiry is not judged: a watcher learns a holding ended by the key's removal (a release, or the server
        expiring it under ``expire_entries``).

        :param value: the stored value
        :ptype value: bytes
        :return: the holding, or ``None`` when the value is not an entry a lease wrote
        :rtype: LeaseHolding | None
        """
        envelope = _decoded_envelope(value)
        return None if envelope is None else cls(holder=envelope.holder, acquired_at=envelope.date_acquired)


@dataclass
class _Envelope:
    """internal decoded KV value.

    :ivar holder: pod identifier that currently owns the lease
    :ivar date_expires: timezone-aware datetime past which entry is stale
    :ivar date_acquired: timezone-aware datetime when entry was first created
    """

    holder: str
    date_expires: datetime
    date_acquired: datetime


def _encode_envelope(holder: str, date_expires: datetime, date_acquired: datetime) -> bytes:
    """serialize holder and timestamps to JSON bytes for KV storage.

    routes through :func:`serialize_to_json` so encoding stays consistent
    with the rest of the codebase; each instant is written in
    :func:`~threetears.core.serialization.json_datetime`'s one stored form.

    :param holder: pod identifier owning the lease
    :ptype holder: str
    :param date_expires: timezone-aware datetime at which entry goes stale
    :ptype date_expires: datetime
    :param date_acquired: timezone-aware datetime lease was first acquired
    :ptype date_acquired: datetime
    :return: JSON bytes suitable for storing as KV value
    :rtype: bytes
    :raises ValueError: if either datetime is naive
    """
    payload: dict[str, Any] = {
        "holder": holder,
        "expires_at": json_datetime(date_expires, field="expires_at"),
        "acquired_at": json_datetime(date_acquired, field="acquired_at"),
    }
    return serialize_to_json(payload)


def _decode_envelope(value: bytes) -> _Envelope:
    """deserialize stored KV value bytes back to envelope dataclass.

    routes through :func:`deserialize_from_json`; datetimes are stored as
    ISO 8601 strings so they come back as plain ``str`` and are parsed
    here into timezone-aware ``datetime`` objects. an envelope written before
    the one stored form (``isoformat()``, no fixed fraction) parses the same.

    :param value: bytes payload as returned from KV bucket ``get`` call
    :ptype value: bytes
    :return: envelope dataclass with holder + parsed timestamps
    :rtype: _Envelope
    :raises ValueError: if payload is malformed or timestamps unparseable
    """
    if not value.lstrip().startswith(b"{"):
        # only a JSON object is an envelope. an older lock's holder token is hex, and an all-digit
        # one parses as a JSON number, which the decoder below would fail on with an AttributeError
        # nobody catches -- an unreadable entry must read as another holder's, never as a crash.
        raise ValueError("not a lease envelope: the value is not a JSON object")
    raw = deserialize_from_json(value, field_types={})
    holder = str(raw["holder"])
    date_expires = datetime.fromisoformat(str(raw["expires_at"]))
    date_acquired = datetime.fromisoformat(str(raw["acquired_at"]))
    return _Envelope(holder=holder, date_expires=date_expires, date_acquired=date_acquired)


def _decoded_envelope(value: bytes) -> _Envelope | None:
    """the envelope a stored value holds, or ``None`` when it is not one this lease wrote.

    a value it cannot read (another writer's format, or one written before a lease kept the key) is
    nobody this lease may reclaim, refresh or delete: it is treated as another holder's.

    :param value: the stored value
    :ptype value: bytes
    :return: the envelope, or ``None``
    :rtype: _Envelope | None
    """
    try:
        return _decode_envelope(value)
    except (ValueError, KeyError, TypeError) as exc:
        log.info("KVLease: an entry it cannot read is another holder's: %s: %s", type(exc).__name__, exc)
        return None


class _Holds:
    """the holds one :class:`KVLease` has handed out since it was last closed: told to end together,
    and counted until each has (:meth:`KVLease.close`). Each hold reports its own start and end."""

    def __init__(self) -> None:
        self.closing = asyncio.Event()
        self.ended = asyncio.Event()
        self.ended.set()
        self._live = 0

    def started(self) -> None:
        """one more hold renewing."""
        self._live += 1
        self.ended.clear()

    def finished(self) -> None:
        """one hold stopped renewing; the last one wakes :meth:`KVLease.close`."""
        self._live -= 1
        if self._live <= 0:
            self.ended.set()


class LeaseHandle:
    """opaque handle representing one successful lease acquisition.

    returned by :meth:`KVLease.acquire`. exposes :meth:`refresh` and
    :meth:`release` as well as async-context-manager sugar that releases
    on exit (so callers can write ``async with handle:``).

    :ivar key: KV key under which lease entry lives
    :ivar holder: pod identifier used when the lease was acquired
    :ivar revision: last-known KV revision for CAS refresh/release
    :ivar ttl_seconds: default TTL applied by :meth:`refresh` when caller
        does not supply one
    :ivar released: flag set once :meth:`release` runs to completion,
        making subsequent :meth:`release` calls a no-op
    :ivar in_flight_value: the value of this handle's write that has been sent and not yet
        answered, or ``None``. A write the server applied whose answer never came (cancelled, timed
        out, a transport error) leaves the handle a revision behind its own entry; the next refresh
        and the release recognise that entry by this exact value -- which no other write, by this
        holder or another, produces -- and renew from it or delete it, rather than call a healthy
        lease taken or leave its entry to hold everyone off for a TTL. Kept until a later write of
        this handle's is answered
    """

    def __init__(
        self,
        lease: KVLease,
        key: str,
        holder: str,
        revision: int,
        ttl_seconds: int,
        date_expires: datetime | None = None,
    ) -> None:
        """bind handle to parent lease and successful-acquire result state.

        :param lease: parent lease that produced this handle
        :ptype lease: KVLease
        :param key: KV key under which lease entry lives
        :ptype key: str
        :param holder: pod identifier used during acquire
        :ptype holder: str
        :param revision: initial KV revision from create or CAS update
        :ptype revision: int
        :param ttl_seconds: default TTL for implicit refresh TTL reuse
        :ptype ttl_seconds: int
        :param date_expires: the expiry written into the entry's envelope -- the instant other pods
            treat it as stale
        :ptype date_expires: datetime | None
        :return: None
        :rtype: None
        """
        self._lease = lease
        self.key = key
        self.holder = holder
        self.revision = revision
        self.ttl_seconds = ttl_seconds
        self.date_expires = date_expires
        self.released = False
        self.in_flight_value: bytes | None = None

    async def refresh(self, ttl_seconds: int | None = None, *, adopt_own_revision: bool = False) -> None:
        """extend lease expiry; raise :class:`LeaseLost` on ownership change.

        fetches current entry, verifies holder still matches, then performs
        CAS update with new expiry. on revision mismatch, holder mismatch,
        or key absence, raises :class:`LeaseLost`.

        :param ttl_seconds: override TTL for this refresh; falls back to
            TTL supplied at acquire time when None
        :ptype ttl_seconds: int | None
        :param adopt_own_revision: when the entry is still this holder's at a revision the handle has
            not seen (one of its own writes landed and its reply did not), renew from that revision
            rather than call the lease lost. Without it a handle still renews from an entry that is
            exactly the write it sent and never heard back about (:attr:`in_flight_value`); this
            widens that to any entry carrying its holder, for a holder id no other handle shares
        :ptype adopt_own_revision: bool
        :return: None
        :rtype: None
        :raises LeaseLost: if ownership has changed or CAS failed
        """
        await self._lease.refresh_handle(self, ttl_seconds=ttl_seconds, adopt_own_revision=adopt_own_revision)

    async def retake(self) -> bool:
        """take the entry again when it is gone, as this holder, by create; never over another's entry.

        :return: whether the entry is this holder's again; ``False`` when the key is there (another
            holder's, or a write of this one the handle has not seen)
        :rtype: bool
        """
        return await self._lease.retake_handle(self)

    async def release(self) -> None:
        """delete KV entry if still owned; no-op on repeat calls.

        idempotent: once the ``released`` flag is set, subsequent calls
        return immediately. safe under contention — if another pod has
        stolen the lease, this method marks the handle released without
        touching the new holder's entry.

        :return: None
        :rtype: None
        """
        await self._lease.release_handle(self)

    async def __aenter__(self) -> LeaseHandle:
        """async-context-manager entry; returns self unchanged.

        the handle is already acquired before ``async with`` starts; the
        context manager exists only to guarantee release on exit.

        :return: this handle
        :rtype: LeaseHandle
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """async-context-manager exit; releases lease regardless of exception.

        :param exc_type: pending exception class or None
        :ptype exc_type: type[BaseException] | None
        :param exc: pending exception instance or None
        :ptype exc: BaseException | None
        :param tb: pending traceback or None
        :ptype tb: TracebackType | None
        :return: None
        :rtype: None
        """
        await self.release()


class HeldLease:
    """a lease this pod holds and renews in the background, and learns it has lost.

    returned by :meth:`KVLease.hold` (construct it only through that). renewal is the handle's
    compare-and-swap :meth:`LeaseHandle.refresh` on a background task, so a takeover surfaces as
    :class:`LeaseLost` rather than being overwritten. losing the lease is REPORTED, not raised: the
    holder is usually parked in work that has to be interrupted rather than a call that can return,
    so it watches :attr:`lost` (or awaits :meth:`until_lost`) and decides for itself. usable across
    spans no single ``async with`` covers (claimed in one request, released at shutdown) through
    :meth:`release`, or as an async context manager.

    loss is reported no later than the moment the entry could expire -- a timer is armed for that
    instant and pushed back by each successful renewal -- because another pod may take the key the
    moment it does. an entry is only ever assumed alive from the START of the renewal that extended
    it, never from when the reply arrived.

    a hold given a maximum (``max_hold`` on :meth:`KVLease.hold`) stops renewing once it has held
    that long and reports :attr:`LeaseLossReason.MAX_HOLD`, so a holder that WEDGES -- its renewal
    healthy, its work going nowhere -- cannot keep every other claimer out for as long as its
    process lives; the TTL then hands the key on.

    :ivar key: the KV key held
    :ivar lost: set once this pod is no longer the holder; never cleared -- a lease that was lost
        stays lost, because somebody else may already be acting on it
    """

    def __init__(
        self,
        handle: LeaseHandle,
        *,
        ttl_seconds: float,
        renew_every_seconds: float,
        expires_at: float,
        log_extra: Mapping[str, Any] | None = None,
        retake: bool = False,
        name: str = "the lease",
        renew_failure_level: int = logging.INFO,
        holds: _Holds | None = None,
        max_hold_seconds: float | None = None,
        on_lost: Callable[[LeaseLossReason], None] | None = None,
    ) -> None:
        """start renewing ``handle`` in the background. internal: use :meth:`KVLease.hold`.

        :param handle: the freshly acquired lease
        :ptype handle: LeaseHandle
        :param ttl_seconds: how long the entry outlives a missed renewal
        :ptype ttl_seconds: float
        :param renew_every_seconds: seconds between renewals; shorter than the ttl
        :ptype renew_every_seconds: float
        :param expires_at: the event-loop time at which the entry could first expire
        :ptype expires_at: float
        :param log_extra: context added to every log line about this lease
        :ptype log_extra: Mapping[str, Any] | None
        :param retake: take the entry again when it is gone, rather than report the lease lost (see
            :meth:`KVLease.hold`)
        :ptype retake: bool
        :param name: what the lease is, in its log lines
        :ptype name: str
        :param renew_failure_level: the level a renewal that failed inside the TTL is logged at
        :ptype renew_failure_level: int
        :param holds: the factory's current holds, which this one joins until it stops renewing
        :ptype holds: _Holds | None
        :param max_hold_seconds: the longest this lease is renewed, or ``None`` for no limit
        :ptype max_hold_seconds: float | None
        :param on_lost: called with the reason, once, the moment the lease is lost
        :ptype on_lost: Callable[[LeaseLossReason], None] | None
        :return: None
        :rtype: None
        """
        loop = asyncio.get_running_loop()
        self._handle = handle
        # the revision the entry got when this holding began, kept as renewals move the handle's on (holding)
        self._holding = handle.revision
        self._retake = retake
        self._name = name
        self._renew_failure_level = renew_failure_level
        self._closing = holds.closing if holds is not None else None
        self.key = handle.key
        self.lost = asyncio.Event()
        self._lost_reason: LeaseLossReason | None = None
        self._on_lost = on_lost
        self._hold_deadline = None if max_hold_seconds is None else loop.time() + max_hold_seconds
        self._ended = asyncio.Event()
        self._stop = asyncio.Event()
        self._ttl = ttl_seconds
        self._renew_every = renew_every_seconds
        # a renewal is due every interval, so one not answered within an interval is already late
        self._release_wait = min(renew_every_seconds, RENEWAL_ANSWER_WAIT_SECONDS)
        self._expires_at = expires_at
        self._log_extra = {"key": handle.key, **dict(log_extra or {})}
        self._released = False
        self._expiry = loop.call_at(expires_at, self._on_expired)
        self._renewal: asyncio.Task[None] | None = asyncio.create_task(self._renew(), name=f"kv-lease-renew:{self.key}")
        if holds is not None:
            holds.started()
            self._renewal.add_done_callback(lambda _task: holds.finished())

    @property
    def holding(self) -> int:
        """this holding's number: the KV revision the lease's entry got when it was taken. Renewals keep it. Every
        later holding's number is above it, by this pod or another, since a KV revision is the bucket's stream
        sequence, raised by every write to the bucket: a fencing number that needs no clock (decision 61 of the pod
        delta files' design: a writer's rounds of an older holding are refused their publish). If the bucket is ever
        recreated, its sequence starts again.

        :return: the number
        :rtype: int
        """
        return self._holding

    @property
    def held(self) -> bool:
        """whether this pod may still act as the holder.

        :return: ``False`` once lost or released
        :rtype: bool
        """
        return not self.lost.is_set() and not self._released

    @property
    def lost_reason(self) -> LeaseLossReason | None:
        """why this lease was lost, or ``None`` while it is held (or after a release, which is no loss).

        :return: the loss reason
        :rtype: LeaseLossReason | None
        """
        return self._lost_reason

    async def until_lost(self) -> None:
        """block until this pod no longer holds the lease -- lost, or released.

        for racing the lease against work that would otherwise run on::

            await asyncio.wait(
                [asyncio.create_task(work()), asyncio.create_task(held.until_lost())],
                return_when=asyncio.FIRST_COMPLETED,
            )

        :attr:`lost` tells the two apart: a release is not a loss.

        :return: None
        :rtype: None
        """
        await self._ended.wait()

    def _mark_lost(self, message: str, reason: LeaseLossReason, *, level: int = logging.WARNING) -> None:
        """record the loss once, stop renewing, wake every waiter, and tell the holder.

        :param message: what to log
        :ptype message: str
        :param reason: why the lease is lost
        :ptype reason: LeaseLossReason
        :param level: the level to log it at
        :ptype level: int
        :return: None
        :rtype: None
        """
        if self.lost.is_set() or self._released:
            return
        log.log(level, message, extra={"extra_data": {**self._log_extra, "reason": reason.value}})
        self._lost_reason = reason
        self.lost.set()
        self._ended.set()
        self._stop.set()
        self._expiry.cancel()
        if self._on_lost is not None:
            self._on_lost(reason)

    def _on_expired(self) -> None:
        """the entry could have expired by now: another pod may hold the key.

        a lease that retakes its entry is not lost by a lapse alone: it says so, and the next renewal
        that reaches the bucket takes the entry back, or finds another holder on it and reports that.

        :return: None
        :rtype: None
        """
        if self._retake:
            log.warning(
                "KVLease: the lease went un-renewed past its TTL and may have lapsed; it is taken again "
                "once the bucket answers",
                extra={"extra_data": self._log_extra},
            )
            return
        self._mark_lost(
            "KVLease: the lease went un-renewed past its TTL and is assumed lost", LeaseLossReason.RENEWAL_FAILED
        )

    async def _renew(self) -> None:
        """renew until lost, released or cancelled.

        :class:`LeaseLost` is authoritative -- another holder is on the entry, or it is gone -- and
        marks the lease lost at once; a lease that retakes tries to take a GONE entry back first, and
        is lost only when another holder is on it. anything else (an unreachable bucket, a transport
        fault, a renewal that hangs) is not evidence of anything, so it is retried; the expiry timer
        decides when the lease could have lapsed, and each renewal is bounded by the time left before
        it (a renewal of a lease that retakes, once that time is spent, by its TTL).

        :return: None
        :rtype: None
        """
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            await self._pause()
            if self._closing is not None and self._closing.is_set() and not self._stop.is_set():
                await self._end_for_close()
                return
            if self._stop.is_set():
                break
            if self._hold_deadline is not None and loop.time() >= self._hold_deadline:
                self._mark_lost(
                    "KVLease: the holder has kept this lease past its maximum hold and is still running; "
                    "it is no longer renewed, so the TTL can hand it on. The work is wedged or far slower "
                    "than the lease was sized for -- another holder may now take it.",
                    LeaseLossReason.MAX_HOLD,
                    level=logging.ERROR,
                )
                return
            started = loop.time()
            remaining = self._expires_at - started
            if remaining <= 0 and not self._retake:
                break  # the expiry timer has fired, or is about to
            try:
                async with asyncio.timeout(remaining if remaining > 0 else self._ttl):
                    await self._renew_once()
            except LeaseLost as exc:
                reason = exc.reason if exc.reason is not None else LeaseLossReason.TAKEN
                self._mark_lost(
                    "KVLease: the lease's entry is gone -- it expired or was removed"
                    if reason is LeaseLossReason.EXPIRED
                    else "KVLease: another holder now owns the lease",
                    reason,
                )
                return
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- a renewal can fail for any transport reason; the expiry timer decides whether that has cost us the lease
                contain(
                    exc,
                    log=log,
                    what=f"KVLease: renewing {self._name} failed; trying again while it is inside its TTL",
                    extra={**self._log_extra, "error": type(exc).__name__},
                    level="critical"
                    if self._renew_failure_level >= logging.CRITICAL
                    else "error"
                    if self._renew_failure_level >= logging.ERROR
                    else "warning",
                )
            else:
                self._expires_at = started + self._ttl
                self._expiry.cancel()
                self._expiry = loop.call_at(self._expires_at, self._on_expired)

    async def _pause(self) -> None:
        """wait one renewal interval, or less when this lease is released or its factory closes.

        :return: None
        :rtype: None
        """
        waits = {asyncio.ensure_future(self._stop.wait())}
        if self._closing is not None:
            waits.add(asyncio.ensure_future(self._closing.wait()))
        try:
            await asyncio.wait(waits, timeout=self._renew_every, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiting in waits:
                waiting.cancel()

    async def _end_for_close(self) -> None:
        """let the lease go because its factory closed: as :meth:`release`, from the renewal itself.

        :return: None
        :rtype: None
        """
        self._released = True
        self._ended.set()
        self._stop.set()
        self._expiry.cancel()
        self._renewal = None
        await self._delete_entry()

    async def _renew_once(self) -> None:
        """one renewal: the handle's compare-and-swap refresh, and for a lease that retakes, a take of
        the entry again when the refresh found it gone.

        :return: None
        :rtype: None
        :raises LeaseLost: another holder is on the entry, or (not retaking) the entry is gone
        """
        try:
            await self._handle.refresh(adopt_own_revision=self._retake)
        except LeaseLost:
            if not self._retake or not await self._handle.retake():
                raise
            log.warning("KVLease: the lease's entry was gone; it is taken again", extra={"extra_data": self._log_extra})

    async def release(self) -> None:
        """stop renewing and delete the entry if this pod still holds it; idempotent.

        a renewal in flight is given a short while to be answered -- one renewal interval, and never
        longer than one KV operation's own ceiling (:data:`RENEWAL_ANSWER_WAIT_SECONDS`) -- so the delete
        that follows is keyed on the revision the server really holds; past that the renewal is
        cancelled and the release goes on, so a broker that stopped answering cannot hold an owner's
        shutdown for a TTL. A cancelled renewal may still have landed: the entry is then deleted only
        when it is exactly that renewal's write (:attr:`LeaseHandle.in_flight_value`), and otherwise left
        to lapse by its TTL, which the release logs. releasing a
        LOST lease is a no-op on the entry (the delete is fenced on the holder), so it never frees the
        new holder's claim. best-effort: the likeliest reason a release fails is the unreachable bucket
        that cost the lease in the first place, and a cleanup error must not replace whatever ended the
        caller's work -- the TTL frees an entry nobody deleted.

        :return: None
        :rtype: None
        """
        if self._released:
            return
        self._released = True
        self._ended.set()
        self._stop.set()
        self._expiry.cancel()
        renewal, self._renewal = self._renewal, None
        try:
            if renewal is not None:
                try:
                    await asyncio.wait([renewal], timeout=self._release_wait)
                finally:
                    # also when this release is itself cancelled while it waits: a renewal left
                    # running could write the entry (or, retaking, create it) after the delete below
                    renewal.cancel()
                await asyncio.wait([renewal])
        finally:
            # even when the releasing task is cancelled meanwhile (an owner stopping): an entry left
            # behind holds everyone else off for its whole TTL
            await self._delete_entry()

    async def _delete_entry(self) -> None:
        """delete the entry if this pod still holds it; never raises (see :meth:`release`).

        :return: None
        :rtype: None
        """
        try:
            await self._handle.release()
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- see above: the TTL frees the entry, and a cleanup failure must not replace the caller's outcome
            contain(
                exc,
                log=log,
                what="KVLease: could not release the lease; it will expire with its TTL",
                extra=self._log_extra,
            )

    async def __aenter__(self) -> HeldLease:
        """async-context-manager entry; the lease is already held.

        :return: this held lease
        :rtype: HeldLease
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """release on exit, whatever the body did.

        :param exc_type: pending exception class or None
        :ptype exc_type: type[BaseException] | None
        :param exc: pending exception instance or None
        :ptype exc: BaseException | None
        :param tb: pending traceback or None
        :ptype tb: TracebackType | None
        :return: None
        :rtype: None
        """
        await self.release()


class SyncHeldLease:
    """a :class:`HeldLease` for synchronous code: renewed on the shared loop while the caller's thread works.

    returned by :meth:`KVLease.hold_sync` (construct it only through that). The renewal is
    :class:`HeldLease`'s own, running on :mod:`threetears.core.sync`'s loop; this wrapper gives a
    thread with no loop of its own the loss signal in a form it can use. Like :class:`HeldLease`,
    losing the lease is REPORTED: :attr:`lost` is a :class:`threading.Event` a thread can test or
    wait on, and :meth:`check` raises :class:`LeaseLost` for a holder that wants to stop between
    steps. Release it with :meth:`release`, or use it as a context manager.

    :ivar key: the KV key held
    :ivar lost: set once this process is no longer the holder; never cleared
    """

    def __init__(self, held: HeldLease, lost: threading.Event) -> None:
        """wrap ``held``. internal: use :meth:`KVLease.hold_sync`.

        :param held: the lease, renewing on the shared loop
        :ptype held: HeldLease
        :param lost: set by ``held``'s loss callback, on the loop's thread
        :ptype lost: threading.Event
        :return: None
        :rtype: None
        """
        self._held = held
        self.key = held.key
        self.lost = lost

    @property
    def held(self) -> bool:
        """whether this process may still act as the holder.

        :return: ``False`` once lost or released
        :rtype: bool
        """
        return not self.lost.is_set() and self._held.held

    @property
    def lost_reason(self) -> LeaseLossReason | None:
        """why the lease was lost, or ``None`` while it is held (or after a release, which is no loss).

        :return: the loss reason
        :rtype: LeaseLossReason | None
        """
        return self._held.lost_reason

    def check(self) -> None:
        """raise if the lease was lost; return quietly while it is held or after a release.

        :return: None
        :rtype: None
        :raises LeaseLost: the lease was lost; another holder may already be acting on the key
        """
        if self.lost.is_set():
            reason = self._held.lost_reason
            raise LeaseLost(
                f"lease {self.key!r} was lost ({reason.value if reason is not None else 'unknown'})", reason=reason
            )

    def release(self) -> None:
        """stop renewing and give the key back; blocks until done. Idempotent.

        :return: None
        :rtype: None
        """
        run_sync(self._held.release)

    def __enter__(self) -> SyncHeldLease:
        """enter a ``with`` block holding the lease.

        :return: this held lease
        :rtype: SyncHeldLease
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """release on exit, whatever the body did.

        :param exc_type: pending exception class or None
        :ptype exc_type: type[BaseException] | None
        :param exc: pending exception instance or None
        :ptype exc: BaseException | None
        :param tb: pending traceback or None
        :ptype tb: TracebackType | None
        :return: None
        :rtype: None
        """
        self.release()


def _hold_seconds(ttl: timedelta | float, renew_every: timedelta | float) -> tuple[int, float]:
    """validate a hold's timing: a whole-second TTL of at least one, renewed more often than it expires.

    :param ttl: how long the entry outlives a missed renewal
    :ptype ttl: timedelta | float
    :param renew_every: seconds between renewals
    :ptype renew_every: timedelta | float
    :return: ``(ttl_seconds, renew_every_seconds)``
    :rtype: tuple[int, float]
    :raises ValueError: a sub-second or fractional TTL (the entry expresses whole seconds, and 0.5
        would truncate to an entry stale the instant it lands), a non-positive renewal, or a
        renewal not shorter than the TTL (the lease would lapse under its own holder)
    """
    ttl_s = ttl.total_seconds() if isinstance(ttl, timedelta) else float(ttl)
    renew_s = renew_every.total_seconds() if isinstance(renew_every, timedelta) else float(renew_every)
    if ttl_s < 1 or ttl_s != int(ttl_s):
        raise ValueError(f"ttl {ttl} must be a whole number of seconds and at least one second")
    if renew_s <= 0:
        raise ValueError(f"renew_every must be positive, got {renew_every}")
    if renew_s >= ttl_s:
        raise ValueError(
            f"renew_every {renew_every} must be shorter than ttl {ttl}, or the lease lapses under its holder"
        )
    return int(ttl_s), renew_s


class KVLease:
    """distributed mutex factory backed by NATS JetStream KV.

    one :class:`KVLease` instance may mint many :class:`LeaseHandle`\\ s,
    each keyed on a different KV key. holder identity (``pod_id``) is
    shared across all leases minted by one factory so one pod consistently
    owns every lease it acquires.
    """

    def __init__(
        self,
        nats_client: "KvCapable | None",
        bucket_name: str | None = None,
        pod_id: str | None = None,
        *,
        create_if_missing: bool = True,
        key_scope: str | None = None,
        bucket: "KvBucketLike | None" = None,
        expire_entries: bool = False,
        released_marker_ttl: timedelta = _RELEASED_MARKER_TTL,
    ) -> None:
        """configure factory; defer bucket creation until first acquire.

        ``bucket_name`` is a SUFFIX, not a full name: it is handed to
        :meth:`KvCapable.kv_bucket`, which layers the connection's own
        ``{namespace}-`` over it. Passing a name that already carries the
        namespace therefore produces it twice. The default is the constant
        ``"leases"`` for exactly that reason. default ``pod_id`` is
        ``f"pod-{uuid7().hex}"`` -- the WHOLE uuid7, unique per factory instance.
        the holder id is the fence on refresh and release, so it must name one
        factory; a uuid7's leading hex is its millisecond timestamp, and a prefix
        of it named every factory built in the same millisecond.

        :param nats_client: connected canonical
            :class:`threetears.nats.kv.KvCapable` wrapper; the lease
            opens its KV bucket through :meth:`KvCapable.kv_bucket`
        :ptype nats_client: KvCapable
        :param bucket_name: explicit bucket-name SUFFIX (the transport adds the
            namespace prefix); None uses the constant default
        :ptype bucket_name: str | None
        :param pod_id: explicit holder identifier; None auto-generates one
        :ptype pod_id: str | None
        :param create_if_missing: ``True`` (the default) DECLARES the bucket, creating it
            when absent; ``False`` only BINDS a bucket another identity declared, and never
            issues STREAM.CREATE -- for a process whose grant on the bucket is key-addressed
            only, where a refused create would cost the full JetStream deadline first
        :ptype create_if_missing: bool
        :param key_scope: the owner scope every lease key leads with (``{key_scope}.{key}``), for a
            bucket SHARED by many owners -- the platform's ``leases``, which every tool pod binds and
            in which each pod is granted only the keys under its own
            :func:`~threetears.nats.subject_permissions.kv_key_scope_for`. Replicas of one owner
            share the scope and so contend for one key. ``None`` keys by the caller's key alone,
            for a bucket this factory's owner has to itself
        :ptype key_scope: str | None
        :param bucket: a bucket already bound, in place of ``nats_client``: one another owner declared
            and handed over (a pod's pointer bucket, bound by its own name). The lease opens nothing,
            and its keys are exactly the names it is given (led by ``key_scope``, when set)
        :ptype bucket: KvBucketLike | None
        :param expire_entries: write every entry with a NATS per-key TTL equal to the lease's, so a
            holder that stops renewing loses the KEY, not only its envelope's expiry -- for a bucket
            whose readers test whether a key exists rather than decode it. The bucket must allow
            per-key TTLs
        :ptype expire_entries: bool
        :param released_marker_ttl: how long the marker a release leaves stays before the server removes
            it, so a released key leaves nothing in the bucket. A marker's lifetime, never a cache freshness
            bound: the release has already landed when it starts
        :ptype released_marker_ttl: timedelta
        :return: None
        :rtype: None
        :raises ValueError: when ``key_scope`` is not one literal subject token, or not exactly one of
            ``nats_client`` and ``bucket`` is given
        """
        if (nats_client is None) == (bucket is None):
            raise ValueError(
                "KVLease takes a nats_client to open its bucket, or a bucket already bound: one of the two"
            )
        self._key_scope = validated_key_scope(key_scope, primitive="KVLease")
        self._client = nats_client
        self._bucket_name = bucket_name if bucket_name is not None else self._default_bucket_name()
        self._pod_id = pod_id if pod_id is not None else f"pod-{uuid7().hex}"
        self._create_if_missing = create_if_missing
        self._bucket: "KvBucketLike | None" = bucket
        self._bucket_lock = asyncio.Lock()
        # the bucket the state kept beside the leases lives in (``state_bucket``), decided once
        self._state: "KvBucketLike | None" = None
        self._state_lock = asyncio.Lock()
        self._expire_entries = expire_entries
        self._released_marker_ttl = released_marker_ttl
        self._holds = _Holds()

    @property
    def bucket_name(self) -> str:
        """return configured bucket name.

        :return: bucket name set at construction; for a lease handed its bucket, that bucket's name
        :rtype: str
        """
        if self._client is None and self._bucket is not None:
            return self._bucket.name
        return self._bucket_name

    @property
    def pod_id(self) -> str:
        """return holder identifier used for every acquire.

        :return: holder identifier
        :rtype: str
        """
        return self._pod_id

    @property
    def expires_entries(self) -> bool:
        """whether every entry is written with a NATS per-key TTL equal to the lease's (``expire_entries``), so a
        holder that stops renewing loses the KEY at the server, and a watcher of the key hears it go (with the
        bucket's limit markers on). A primitive whose readers watch its keys refuses a lease without it
        (:class:`threetears.core.collections.cut_claims.CutClaims`).

        :return: True when entries expire at the server
        :rtype: bool
        """
        return self._expire_entries

    @staticmethod
    def _default_bucket_name() -> str:
        """the bucket-name SUFFIX this lease opens by default.

        a SUFFIX, not a full name, because that is what
        :meth:`threetears.nats.kv.KvCapable.kv_bucket` takes: it layers the
        connection's own ``{namespace}-`` prefix over whatever it is handed. an
        earlier version of this returned ``f"{ns}_leases"``, reading the
        namespace itself and baking it in, which made the bucket that actually
        materialised ``{ns}-{ns}_leases`` -- the namespace twice. Nothing
        detected it because a KV grant that names a bucket no opener produces
        is not an error, it is a silent JetStream timeout on first use.

        The namespace therefore must NOT be read here. It is the transport's to
        apply, and applying it in both places is how it got applied twice.

        :return: the constant suffix ``"leases"``
        :rtype: str
        """
        return "leases"

    def stored_key(self, key: str) -> str:
        """the KV key a lease named ``key`` is stored under: led by the factory's owner scope, if any.

        For state kept beside a lease under the same grant (a run's pending request, say), which must
        land where the owner's keys do or a scoped grant refuses it.

        :param key: the name
        :ptype key: str
        :return: the stored key
        :rtype: str
        """
        return owner_scoped_key(self._key_scope, key)

    async def bucket(self) -> "KvBucketLike":
        """the bucket this factory's leases live in, opened as an acquire opens it.

        :return: the bucket
        :rtype: KvBucketLike
        """
        return await self._ensure_bucket()

    async def state_bucket(self) -> "KvBucketLike":
        """the bucket the file sets' lasting state kept beside these leases lives in (landed notes, set positions,
        failed cuts' records: :mod:`~threetears.core.coordination.pod_state`), its keys led by :meth:`stored_key` as
        the leases' are. Decided once, at the first call, and said in one log line; a consumer calls it as it starts,
        so the one bind it may wait on is never on a pass.

        - A lease on the platform's shared ``leases`` bucket, opened through its client: the platform's
          ``pod-state`` bucket (:data:`~threetears.nats.subject_permissions.POD_STATE_BUCKET`), read through to
          ``leases`` while pods move over (:class:`~threetears.core.coordination.pod_state.PodStateBucket`), opened as
          the lease opens its own (bind only when the lease binds only).
        - The same, where ``pod-state`` cannot be bound (absent: a hub that does not declare it yet; or refused: one
          that does not grant it): the lease's own bucket, for this lease's life, as before the bucket existed.
        - A lease on any other bucket, or handed its bucket: the lease's own bucket; nothing else is opened.

        :return: the bucket the state is kept in
        :rtype: KvBucketLike
        """
        if self._state is None:
            async with self._state_lock:
                if self._state is None:
                    self._state = await self._opened_state()
        return self._state

    async def _opened_state(self) -> "KvBucketLike":
        """open the bucket :meth:`state_bucket` answers (its docstring says which), once.

        :return: the bucket
        :rtype: KvBucketLike
        """
        leases = await self._ensure_bucket()
        state: "KvBucketLike" = leases
        if self._client is not None and self._bucket_name == self._default_bucket_name():
            try:
                opened = await self._client.kv_bucket(
                    name=POD_STATE_BUCKET, history=1, create_if_missing=self._create_if_missing
                )
            except KvError as exc:
                # the hub does not declare (or grant) the bucket yet: the state stays where it was, for this lease's
                # life, counted and said here (degrade_l2: threetears_l2_degraded_total{table="pod_state",op="open"});
                # the next start looks again
                degrade_l2(
                    exc,
                    table=_POD_STATE_SCOPE,
                    op="open",
                    what=f"pod state: no {POD_STATE_BUCKET} bucket for this process; its file-set state stays in "
                    f"{self._bucket_name} for its life, as before; a restart after the hub declares it moves it over",
                )
            else:
                state = PodStateBucket(opened, leases, marker_ttl=self._released_marker_ttl)
                log.info(
                    "pod state: file-set state is written to %s and read there first, then from %s",
                    POD_STATE_BUCKET,
                    self._bucket_name,
                    extra={"extra_data": {"bucket": POD_STATE_BUCKET, "read_through": self._bucket_name}},
                )
        return state

    async def holder(self, key: str) -> str | None:
        """who holds the lease named ``key`` now, without contending for it.

        :param key: the lease's name, as given to :meth:`acquire` or :meth:`hold`
        :ptype key: str
        :return: the holder's ``pod_id``; ``None`` when :meth:`held` answers ``None``
        :rtype: str | None
        """
        holding = await self.held(key)
        return None if holding is None else holding.holder

    async def held(self, key: str) -> LeaseHolding | None:
        """who holds the lease named ``key`` now and since when, without contending for it.

        For a reader that reports on work another replica does under a lease (whether a run is
        in progress, and whose): the lease is the one statement of that which is true or false
        rather than old or new. A holder that died without letting go is still named until its
        entry's own expiry, exactly as it still keeps an acquire out until then. ``acquired_at``
        tells one holding from the same holder's next, for what is kept beside the lease and must
        not outlive the holding it was written under.

        :param key: the lease's name, as given to :meth:`acquire` or :meth:`hold`
        :ptype key: str
        :return: the holding; ``None`` when the key is free, its entry has expired, or it is not an
            entry this lease wrote
        :rtype: LeaseHolding | None
        """
        bucket = await self._ensure_bucket()
        value = await bucket.get(key=self.stored_key(key))
        envelope = None if value is None else _decoded_envelope(value)
        live = envelope is not None and envelope.date_expires > datetime.now(UTC)
        return (
            LeaseHolding(holder=envelope.holder, acquired_at=envelope.date_acquired)
            if envelope is not None and live
            else None
        )

    async def _ensure_bucket(self) -> "KvBucketLike":
        """open the bucket with history=1 on first call: declare it, or bind only when so configured.

        lazy, async-safe: an ``asyncio.Lock`` serializes first-call setup
        so two concurrent acquires do not race to create the same
        bucket. routes through :meth:`KvCapable.kv_bucket` which
        idempotently creates-or-binds. the wrapper auto-prefixes the
        bucket name with the connected client's namespace prefix; the
        lease's ``bucket_name`` is treated as the bucket suffix the
        wrapper layers on top of that prefix.

        :return: backing wrapper-typed KV bucket
        :rtype: KvBucketLike
        """
        if self._bucket is not None:
            return self._bucket
        async with self._bucket_lock:
            if self._bucket is None:
                assert self._client is not None  # a lease without a client was handed its bucket
                self._bucket = await self._client.kv_bucket(
                    name=self._bucket_name,
                    history=1,
                    create_if_missing=self._create_if_missing,
                )
                log.info(
                    "KVLease bound bucket %s (create_if_missing=%s)",
                    self._bucket_name,
                    self._create_if_missing,
                )
        return self._bucket

    async def close(self) -> None:
        """end every hold this factory has handed out: each stops renewing and deletes its entry if
        it is still its own, and this returns once all have. Never raises.

        For an owner that stops while holds it handed to callers may still be out (a caller that
        dropped one, or never reached its release): without it they renew for the life of the
        process. Holds taken after it are not affected.

        :return: None
        :rtype: None
        """
        holds, self._holds = self._holds, _Holds()
        holds.closing.set()
        await holds.ended.wait()

    def _entry_ttl(self, ttl_seconds: int) -> timedelta | None:
        """the per-key TTL an entry is written with: the lease's own when entries expire, else none.

        :param ttl_seconds: the lease's TTL
        :ptype ttl_seconds: int
        :return: the per-key TTL, or ``None``
        :rtype: timedelta | None
        """
        return timedelta(seconds=ttl_seconds) if self._expire_entries else None

    async def acquire(
        self,
        key: str,
        ttl_seconds: int = 30,
        max_wait_seconds: int = 60,
    ) -> LeaseHandle:
        """acquire lease on ``key``; block up to ``max_wait_seconds`` if held.

        algorithm:

        1. try ``bucket.create(key, payload)`` — wins on empty key.
        2. on key-exists, ``get`` current entry; if expiry is in the past,
           attempt CAS ``update`` to reclaim. success -> lease acquired.
        3. if still held by live holder and ``max_wait_seconds == 0``, raise
           :class:`LeaseUnavailable` immediately (no sleep).
        4. otherwise sleep ``min(1.0, remaining_time)`` and retry.
        5. on deadline elapsed, raise :class:`LeaseTimeout`.

        :param key: the lease's name; the KV key is this, led by the factory's ``key_scope`` when
            it has one (the handle carries the stored key)
        :ptype key: str
        :param ttl_seconds: seconds past acquisition at which entry goes stale
        :ptype ttl_seconds: int
        :param max_wait_seconds: total seconds caller is willing to block;
            0 disables blocking and forces fail-fast on contention
        :ptype max_wait_seconds: int
        :return: handle representing successful acquisition
        :rtype: LeaseHandle
        :raises LeaseUnavailable: if ``max_wait_seconds == 0`` and key is held
        :raises LeaseTimeout: if deadline elapses before lease becomes free
        """
        bucket = await self._ensure_bucket()
        key = owner_scoped_key(self._key_scope, key)
        deadline = datetime.now(UTC) + timedelta(seconds=max_wait_seconds)
        handle: LeaseHandle | None = None
        timed_out = False
        while handle is None and not timed_out:
            attempt = await self._try_once(bucket, key, ttl_seconds)
            if attempt is not None:
                handle = attempt
                break
            # key was held by a live holder; decide whether to wait
            now = datetime.now(UTC)
            remaining = (deadline - now).total_seconds()
            if max_wait_seconds == 0:
                raise LeaseUnavailable(f"lease {key!r} held by another pod; fail-fast requested")
            if remaining <= 0:
                timed_out = True
                break
            await asyncio.sleep(min(1.0, remaining))
        if handle is None:
            raise LeaseTimeout(f"lease {key!r} not acquired within {max_wait_seconds}s")
        return handle

    async def _try_once(
        self,
        bucket: "KvBucketLike",
        key: str,
        ttl_seconds: int,
    ) -> LeaseHandle | None:
        """single pass of create-or-reclaim-stale against the KV bucket.

        returns :class:`LeaseHandle` when lease is ours; returns ``None``
        when key is currently held by a live holder and caller should wait
        or fail-fast.

        :param bucket: backing wrapper KV bucket (from :meth:`_ensure_bucket`)
        :ptype bucket: KvBucketLike
        :param key: KV key under which lease entry lives
        :ptype key: str
        :param ttl_seconds: TTL to record in envelope when winning
        :ptype ttl_seconds: int
        :return: handle on successful acquire, None on live contention
        :rtype: LeaseHandle | None
        """
        now = datetime.now(UTC)
        date_expires = now + timedelta(seconds=ttl_seconds)
        payload = _encode_envelope(holder=self._pod_id, date_expires=date_expires, date_acquired=now)
        result: LeaseHandle | None = None
        # KvBucketLike.create returns the new revision on success or
        # ``None`` on CAS conflict (key already exists). no exception
        # to catch for the conflict path -- the wrapper hides
        # KeyWrongLastSequenceError behind the typed ``None`` return.
        revision = await bucket.create(key=key, value=payload, ttl=self._entry_ttl(ttl_seconds))
        if revision is None and await bucket.get_entry(key=key) is None:
            # the create lost, yet the key holds nothing: it lost to a released key's marker that
            # lapsed under it (a create over a marker swaps against the marker's revision), or to an
            # entry released since. The key is free, so it is created again, once: a contender that
            # took it meanwhile makes this one lose too, and the entry is then judged below
            revision = await bucket.create(key=key, value=payload, ttl=self._entry_ttl(ttl_seconds))
        if revision is not None:
            result = LeaseHandle(
                lease=self,
                key=key,
                holder=self._pod_id,
                revision=revision,
                ttl_seconds=ttl_seconds,
                date_expires=date_expires,
            )
        else:
            result = await self._maybe_reclaim_stale(bucket, key, ttl_seconds, now, date_expires)
        return result

    async def _maybe_reclaim_stale(
        self,
        bucket: "KvBucketLike",
        key: str,
        ttl_seconds: int,
        now: datetime,
        date_expires: datetime,
    ) -> LeaseHandle | None:
        """attempt CAS reclaim when existing entry is expired; else return None.

        :param bucket: backing wrapper KV bucket
        :ptype bucket: KvBucketLike
        :param key: KV key under which lease entry lives
        :ptype key: str
        :param ttl_seconds: TTL to record on successful reclaim
        :ptype ttl_seconds: int
        :param now: captured ``datetime.now(UTC)`` for this attempt
        :ptype now: datetime
        :param date_expires: pre-computed new expires_at for reclaim payload
        :ptype date_expires: datetime
        :return: handle when reclaim wins, None when entry is still live or
            CAS lost to another pod this round
        :rtype: LeaseHandle | None
        """
        result: LeaseHandle | None = None
        # KvBucketLike.get_entry returns (value, revision) on hit or
        # ``None`` on miss; the entry could vanish between the create
        # race and this read so a None return means "caller will
        # retry" same as if it had been a KeyNotFound raise.
        entry = await bucket.get_entry(key=key)
        if entry is None:
            return None
        value, revision = entry
        envelope = _decoded_envelope(value)
        if envelope is None or envelope.date_expires > now:
            # still held by a live holder
            return None
        payload = _encode_envelope(holder=self._pod_id, date_expires=date_expires, date_acquired=now)
        # KvBucketLike.update returns the new revision on success or
        # ``None`` on CAS conflict; another pod may have reclaimed the
        # stale entry between our get_entry and update.
        new_revision = await bucket.update(key=key, value=payload, revision=revision, ttl=self._entry_ttl(ttl_seconds))
        if new_revision is None:
            return None
        result = LeaseHandle(
            lease=self,
            key=key,
            holder=self._pod_id,
            revision=new_revision,
            ttl_seconds=ttl_seconds,
            date_expires=date_expires,
        )
        return result

    async def hold(
        self,
        key: str,
        *,
        ttl: timedelta | float,
        renew_every: timedelta | float,
        max_wait_seconds: int = 0,
        log_extra: Mapping[str, Any] | None = None,
        retake: bool = False,
        name: str = "the lease",
        renew_failure_level: int = logging.INFO,
        max_hold: timedelta | float | None = None,
        on_lost: Callable[[LeaseLossReason], None] | None = None,
    ) -> HeldLease:
        """acquire ``key`` and keep it renewed in the background until released or lost.

        the difference from :meth:`acquire` is the renewal loop and the loss signal, which every
        caller holding a lease across real work otherwise writes for itself. fails fast by default
        (``max_wait_seconds=0``): a caller that cannot hold the lease usually wants to say so now.

        :param key: KV key to hold
        :ptype key: str
        :param ttl: how long the entry outlives a missed renewal; whole seconds, at least one
        :ptype ttl: timedelta | float
        :param renew_every: how often to renew; shorter than ``ttl`` (a third leaves room for two
            missed renewals)
        :ptype renew_every: timedelta | float
        :param max_wait_seconds: how long to wait for a held key; 0 refuses at once
        :ptype max_wait_seconds: int
        :param log_extra: context for every log line about this lease (the key alone is often a
            digest an operator cannot map back to anything)
        :ptype log_extra: Mapping[str, Any] | None
        :param retake: when a renewal finds the entry GONE -- it lapsed through an outage, or NATS lost
            the bucket -- take it again rather than report the lease lost, and treat a lapse as a
            warning, not a loss. Only an entry another holder is on loses the lease. For a key that
            names its holder alone (a writer's claim on what it writes), where an absent entry
            means nobody else has it; never for a mutex others contend for, whose lapse may already
            have let another pod act
        :ptype retake: bool
        :param name: what the lease is, for its log lines ("the snapshot rebuild claim")
        :ptype name: str
        :param renew_failure_level: the level a renewal that failed while the entry is still inside its
            TTL is logged at; INFO by default (it is not yet evidence of anything), WARNING for an
            owner whose operators watch for it
        :ptype renew_failure_level: int
        :param max_hold: the longest the lease is renewed; past it renewal stops, the lease reports
            :attr:`LeaseLossReason.MAX_HOLD` and the TTL hands the key on, so a wedged holder cannot
            keep every other claimer out for as long as its process lives. ``None`` (the default)
            renews until released or lost
        :ptype max_hold: timedelta | float | None
        :param on_lost: called once, synchronously, with the reason the moment the lease is lost --
            for a holder that must interrupt its work then (cancel a task), not at its next look at
            :attr:`HeldLease.lost`. Runs on the renewal task or a loop callback, so it must not block
            or raise
        :ptype on_lost: Callable[[LeaseLossReason], None] | None
        :return: the held lease, already renewing
        :rtype: HeldLease
        :raises ValueError: timing that cannot hold (see :func:`_hold_seconds`), or a negative
            ``max_hold``
        :raises LeaseUnavailable: the key is held and ``max_wait_seconds`` is 0
        :raises LeaseTimeout: the key stayed held past ``max_wait_seconds``
        """
        ttl_seconds, renew_seconds = _hold_seconds(ttl, renew_every)
        max_hold_seconds = max_hold.total_seconds() if isinstance(max_hold, timedelta) else max_hold
        if max_hold_seconds is not None and max_hold_seconds < 0:
            raise ValueError(f"max_hold {max_hold} must not be negative")
        loop = asyncio.get_running_loop()
        handle = await self.acquire(key, ttl_seconds=ttl_seconds, max_wait_seconds=max_wait_seconds)
        # the entry expires when its envelope says -- the instant other pods treat it as stale, stamped
        # at the start of the winning attempt -- not ttl after acquire() returned, which would overstate
        # its life by a round trip.
        assert handle.date_expires is not None  # both acquire paths stamp it
        expires_at = loop.time() + (handle.date_expires - datetime.now(UTC)).total_seconds()
        return HeldLease(
            handle,
            ttl_seconds=ttl_seconds,
            renew_every_seconds=renew_seconds,
            expires_at=expires_at,
            log_extra=log_extra,
            retake=retake,
            name=name,
            renew_failure_level=renew_failure_level,
            holds=self._holds,
            max_hold_seconds=max_hold_seconds,
            on_lost=on_lost,
        )

    def hold_sync(
        self,
        key: str,
        *,
        ttl: timedelta | float,
        renew_every: timedelta | float,
        max_wait_seconds: int = 0,
        log_extra: Mapping[str, Any] | None = None,
        retake: bool = False,
        name: str = "the lease",
        renew_failure_level: int = logging.INFO,
        max_hold: timedelta | float | None = None,
        on_lost: Callable[[LeaseLossReason], None] | None = None,
    ) -> SyncHeldLease:
        """:meth:`hold`, from synchronous code: acquire ``key`` and renew it in the background.

        blocks until the lease is held (or refused), then returns while :mod:`threetears.core.sync`'s
        shared loop renews it. This lease's NATS client must live on that loop -- opened through
        :func:`threetears.core.sync.run` -- and the lease used only from synchronous code; a client
        opened on another loop cannot be driven from this one. Every keyword is :meth:`hold`'s.

        :param key: KV key to hold
        :ptype key: str
        :param ttl: see :meth:`hold`
        :ptype ttl: timedelta | float
        :param renew_every: see :meth:`hold`
        :ptype renew_every: timedelta | float
        :param max_wait_seconds: see :meth:`hold`; the call blocks this long at most for a held key
        :ptype max_wait_seconds: int
        :param log_extra: see :meth:`hold`
        :ptype log_extra: Mapping[str, Any] | None
        :param retake: see :meth:`hold`
        :ptype retake: bool
        :param name: see :meth:`hold`
        :ptype name: str
        :param renew_failure_level: see :meth:`hold`
        :ptype renew_failure_level: int
        :param max_hold: see :meth:`hold`
        :ptype max_hold: timedelta | float | None
        :param on_lost: see :meth:`hold`; called on the shared loop's thread, not the caller's, so it
            must not block or raise
        :ptype on_lost: Callable[[LeaseLossReason], None] | None
        :return: the held lease, already renewing; a context manager that releases it
        :rtype: SyncHeldLease
        :raises RuntimeError: called from inside a running event loop (use :meth:`hold` there)
        :raises ValueError: see :meth:`hold`
        :raises LeaseUnavailable: the key is held and ``max_wait_seconds`` is 0
        :raises LeaseTimeout: the key stayed held past ``max_wait_seconds``
        """
        lost = threading.Event()

        def _lost(reason: LeaseLossReason) -> None:
            lost.set()
            if on_lost is not None:
                on_lost(reason)

        held = run_sync(
            lambda: self.hold(
                key,
                ttl=ttl,
                renew_every=renew_every,
                max_wait_seconds=max_wait_seconds,
                log_extra=log_extra,
                retake=retake,
                name=name,
                renew_failure_level=renew_failure_level,
                max_hold=max_hold,
                on_lost=_lost,
            )
        )
        return SyncHeldLease(held, lost)

    async def refresh_handle(
        self, handle: LeaseHandle, ttl_seconds: int | None, *, adopt_own_revision: bool = False
    ) -> None:
        """implementation of :meth:`LeaseHandle.refresh`.

        public because :class:`LeaseHandle` lives in a sibling class and
        forwards its :meth:`refresh` here. the refresh pipeline (fetch
        entry, verify holder, CAS-update) is owned by the lease object
        that holds the KV bucket; the handle is just the revision token.

        :param handle: handle requesting refresh
        :ptype handle: LeaseHandle
        :param ttl_seconds: override TTL; None reuses handle's recorded TTL
        :ptype ttl_seconds: int | None
        :param adopt_own_revision: see :meth:`LeaseHandle.refresh`
        :ptype adopt_own_revision: bool
        :return: None
        :rtype: None
        :raises LeaseLost: if ownership changed or CAS update failed
        """
        bucket = await self._ensure_bucket()
        entry = await bucket.get_entry(key=handle.key)
        if entry is None:
            raise LeaseLost(f"lease {handle.key!r} entry missing during refresh", reason=LeaseLossReason.EXPIRED)
        value, observed = entry
        envelope = _decoded_envelope(value)
        if envelope is None or envelope.holder != handle.holder:
            raise LeaseLost(
                f"lease {handle.key!r} holder changed: expected {handle.holder!r}, "
                f"found {'an entry it cannot read' if envelope is None else repr(envelope.holder)}",
                reason=LeaseLossReason.TAKEN,
            )
        unanswered = handle.in_flight_value
        if observed != handle.revision and (adopt_own_revision or value == unanswered):
            # still this holder's entry: one of its own writes landed while its reply was lost. A
            # handle told to adopt takes any entry of its holder's; every handle takes the entry that
            # is exactly the write it sent and never heard back about, which nobody else can have made
            handle.revision = observed
            unanswered = None
        effective_ttl = ttl_seconds if ttl_seconds is not None else handle.ttl_seconds
        now = datetime.now(UTC)
        date_expires = now + timedelta(seconds=effective_ttl)
        # a renewal moves the expiry and keeps when the lease was taken: that instant names this
        # holding to a reader (:meth:`held`), which a renewal must not turn into another
        payload = _encode_envelope(
            holder=handle.holder, date_expires=date_expires, date_acquired=envelope.date_acquired
        )
        # KvBucketLike.update returns ``None`` on revision mismatch,
        # mapping the previous KeyWrongLastSequenceError raise into a
        # typed conflict signal we surface as LeaseLost.
        handle.in_flight_value = payload
        new_revision = await bucket.update(
            key=handle.key, value=payload, revision=handle.revision, ttl=self._entry_ttl(effective_ttl)
        )
        if new_revision is None and unanswered is not None:
            # the swap was refused, so this payload was never written -- but the earlier write that
            # went unanswered may have landed between the read above and the swap. If the entry is
            # exactly that write, it is this handle's own: renew from it, once.
            if handle.in_flight_value is payload:
                # still this refresh's own mark (no await since the check): nothing else has moved it on
                handle.in_flight_value = unanswered
            landed = await bucket.get_entry(key=handle.key)
            if landed is not None and landed[0] == unanswered:
                handle.revision = landed[1]
                handle.in_flight_value = payload
                new_revision = await bucket.update(
                    key=handle.key, value=payload, revision=handle.revision, ttl=self._entry_ttl(effective_ttl)
                )
                if new_revision is None:
                    handle.in_flight_value = None
        elif new_revision is None:
            handle.in_flight_value = None
        if new_revision is None:
            # only another holder's write moves the entry on between the read and the swap. A write
            # of this handle's still unanswered stays recorded, for the release to recognise.
            raise LeaseLost(f"lease {handle.key!r} revision advanced during refresh", reason=LeaseLossReason.TAKEN)
        handle.in_flight_value = None
        handle.revision = new_revision
        if ttl_seconds is not None:
            # only a TTL this refresh was given is written: writing back the one read before the awaits would undo
            # one set meanwhile
            handle.ttl_seconds = ttl_seconds

    async def retake_handle(self, handle: LeaseHandle) -> bool:
        """implementation of :meth:`LeaseHandle.retake`, public for the reason :meth:`refresh_handle` is.

        :param handle: the handle whose entry is gone
        :ptype handle: LeaseHandle
        :return: whether the entry is this holder's again
        :rtype: bool
        """
        bucket = await self._ensure_bucket()
        now = datetime.now(UTC)
        date_expires = now + timedelta(seconds=handle.ttl_seconds)
        payload = _encode_envelope(holder=handle.holder, date_expires=date_expires, date_acquired=now)
        handle.in_flight_value = payload
        revision = await bucket.create(key=handle.key, value=payload, ttl=self._entry_ttl(handle.ttl_seconds))
        handle.in_flight_value = None
        if revision is None:
            return False
        handle.revision = revision
        handle.date_expires = date_expires
        return True

    async def release_handle(self, handle: LeaseHandle) -> None:
        """implementation of :meth:`LeaseHandle.release`; idempotent.

        public for the same reason as :meth:`refresh_handle` -- the
        handle forwards its :meth:`release` to the lease object so the
        lease can verify ownership before deleting the KV entry.

        :param handle: handle requesting release
        :ptype handle: LeaseHandle
        :return: None
        :rtype: None
        """
        if handle.released:
            return
        bucket = await self._ensure_bucket()
        entry = await bucket.get_entry(key=handle.key)
        if entry is None:
            handle.released = True
            return
        value, observed = entry
        envelope = _decoded_envelope(value)
        if envelope is None or envelope.holder != handle.holder:
            # someone else owns it now; not our entry to delete
            handle.released = True
            return
        revision = handle.revision
        if observed != revision and handle.in_flight_value is not None and value == handle.in_flight_value:
            # this handle's own renewal, applied by the server after the handle stopped waiting for
            # its answer: the entry is ours, one revision on from what the handle recorded
            revision = observed
        if revision <= 0:
            # no revision proves the entry is this handle's own (one of its holder's other handles may
            # have taken the key since): an unfenced removal could take a successor's lease, so the
            # entry is left to lapse by its TTL. With ``expire_entries`` it lapses AT THE SERVER (its
            # per-key TTL), and a watcher of the key hears it go by the bucket's MaxAge marker: a cut's
            # claim released this way is heard ended by every replica that skipped it (cut_claims,
            # landed_cuts). Without it the key stays until another holder reclaims it
            log.info(
                "KVLease: the release of %s holds no revision to fence its delete on; it is left to lapse by its TTL",
                handle.key,
            )
            handle.released = True
            return
        # CAS delete keyed on the handle's revision so a stale-after-
        # check delete cannot evict a successor's freshly reclaimed
        # entry. KvBucketLike.delete returns False on revision mismatch
        # which is treated as "raced with another writer; entry
        # effectively gone from our view" -- diagnostic-only here. its
        # marker lapses (_RELEASED_MARKER_TTL), so a released key leaves
        # nothing in the bucket.
        deleted = await bucket.delete(key=handle.key, revision=revision, marker_ttl=self._released_marker_ttl)
        if not deleted:
            # a write landed after the read: another holder's, or a renewal of this one's that is not
            # recognisably its own -- either way not provably this holder's to delete. Left to lapse,
            # and with ``expire_entries`` it lapses at the server and is heard, as the release above
            log.info(
                "KVLease: the entry %s moved on before its release could delete it; it is left to lapse by its TTL",
                handle.key,
            )
        handle.released = True
