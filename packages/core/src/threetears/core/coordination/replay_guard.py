"""single-use nonce guard backed by NATS JetStream KV — replay protection for signed assertions.

A proof-of-possession (agent→proxy) or proxy→pod assertion carries a nonce that must be honoured
at most once. :class:`ReplayGuard` records each nonce with CAS create-if-absent in a TTL'd KV
bucket SHARED across every replica: the first caller to record a nonce wins (fresh); any later
caller — a replay, possibly landing on a different replica — finds the key already present and is
rejected. An in-process set could not do this: registry/tool-pod replicas are load-balanced, so a
replay simply lands on a replica that never saw the original.

The bucket TTL bounds both memory and the replay window: a nonce only needs remembering for as
long as the assertion carrying it is still inside its accept window. Set ``ttl_seconds`` to that
window.

FAIL-CLOSED, unlike the L2 cache accessors on :class:`~threetears.core.collections.BaseCollection`
(deliberately fail-open): a transport failure that the backing
:class:`~threetears.nats.kv.KvBucketLike` cannot self-heal propagates as
:class:`~threetears.nats.KvError`, so the caller DENIES rather than silently admitting a possible
replay.

**A wiped bucket fails closed too.** The bucket is memory-backed, so a broker restart empties it
and the wrapper's self-heal recreates it -- and any handle, on any replica, then keeps working
silently against the empty bucket. A nonce recorded before the wipe is no longer there to refuse
its replay. So a fresh record also reads the bucket's creation time from the server and refuses
any artifact issued before it: a replay can only find its nonce missing if the bucket was wiped
after the original was accepted, which puts the original's signed issue time before the new
creation time. The read comes AFTER the create, so a wipe racing the check can only make it
stricter.

**A bucket can also be back empty and as old as before.** Servers of a NATS cluster keep a stream's creation
time on disk and a memory stream's messages nowhere, so after all of them restarted the creation time tells nothing.
So the guard reads when what the bucket holds began (``NatsKvBucket.date_begun``): while the bucket
still holds its very first message, that message's time, and else the creation time. Wherever this module says
creation time, it is that one. The guard writes a first message as it binds, and as NATS comes back, so that it is not
the first artifact that begins it. This holds as long as ``ttl_seconds`` covers the whole time between an
artifact's first sighting and the last moment it is accepted, which it must anyway.

**How far past the creation time the refusal reaches.** A verifier accepts an issue time up to its
own future tolerance ahead of ITS clock, and the creation time comes from the BROKER's clock. So
the refusal must reach the verifier's future tolerance plus the drift between those two hosts, or
a replay stamped at the edge of acceptance could slip past. The guard is given the verifier's
future tolerance and adds :data:`CLOCK_DRIFT_ALLOWANCE` itself, so the drift is modelled in one
place rather than guessed at each call site. A verifier calls :meth:`ReplayGuard.require_covers`
with its own tolerance, so a tolerance widened later fails loudly instead of reopening the hole.

The cost is that for that long after a wipe, fresh artifacts are refused too -- the price of never
admitting a replay.

**So the future tolerance is kept small, and it is not the verifier's past window.** How OLD an
artifact may be when it arrives says nothing about how far its issue time may LEAD the verifier's
clock, and only the second sets the reach. The registry's proof-of-possession verifier, whose
signer is a platform pod, accepts an issue time at most
:data:`~threetears.core.security.ISSUE_TIME_FUTURE_TOLERANCE` (5s) ahead while still accepting one
:data:`~threetears.core.security.DEFAULT_PROOF_MAX_AGE` (60s) old, so its guard refuses for ten
seconds after a broker restart. When the two directions were one symmetric leeway it was sized for
the whole minute and a restart cost 65 seconds of refused tool calls. A DPoP verifier's signer is
a user's device, whose clock the platform does not keep, so it accepts
:data:`~threetears.core.security.CLIENT_ISSUE_TIME_FUTURE_TOLERANCE` (60s) ahead and its guard
still reaches 65 seconds. A guard sized for more than its verifier accepts is safe and only
refuses for longer; one sized for less is refused by :meth:`ReplayGuard.require_covers`.

**A surface can ask before it is refused.** :meth:`ReplayGuard.refusing_until` answers whether the
guard is inside that window now, and until when, from the bucket's creation time and the anchor
alone -- no artifact. A login surface asks it before it reads a credential and answers every
request in the window with one retryable reply, rather than letting the refusal surface after the
password verified, where the only reply that leaks nothing is a wrong password's.

**A declaring guard owns its bucket.** It declares it through ``ensure_kv_bucket`` with
``owns_bucket=True`` on memory storage, so a bucket left on file storage is recreated on memory,
empty. That is safe for the reason a wipe is: the recreate's creation time refuses anything issued
before it. A bind-only guard (``create_if_missing=False``) never declares and never recreates.

**Bind at start, or the window is measured from the wrong moment.** The watermark is measured from
the bucket's creation time, and the bucket is created by whichever call opens it first. A service
that calls :meth:`ReplayGuard.bind` at startup creates it before it serves anything, so after a
wipe it refuses only what was issued before it started, or within the reach of its start. One
that leaves the open to its first :meth:`ReplayGuard.record_unique` creates the bucket at first
USE, and refuses the artifact that arrived first however long after startup it was issued. The
same call stamps the anchor before the first nonce, and hooks the client's reconnect so a bucket
wiped under the running process is recreated when NATS comes back rather than by the next artifact.

**A first run is not a wipe, and an anchor is what tells them apart.** Without one the guard
cannot distinguish a bucket it has never had from one it lost, so it assumes the worse and pays
that cost on a fresh deployment too -- where nothing was ever recorded and no replay is possible.
Pass a :class:`~threetears.core.coordination.replay_anchor.ReplayAnchor` and the watermark
applies only when the anchor predates the bucket. Consumers holding durable storage should; one
that holds only a NATS client keeps today's conservative behaviour by leaving it unset.

    guard = ReplayGuard(
        nats_client, bucket_name="pop_nonces", ttl_seconds=120,
        verifier_future_tolerance=ISSUE_TIME_FUTURE_TOLERANCE,
    )
    guard.require_covers(ISSUE_TIME_FUTURE_TOLERANCE)  # at the verifier's construction
    await guard.bind()  # at service start, before serving anything
    if not await guard.record_unique(nonce, issued_at=proof_issued_at):
        raise <replay rejected>
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal, Protocol, cast, overload, runtime_checkable

from threetears.nats.errors import KvError
from threetears.observe import contain, get_logger

from threetears.core.coordination._owner_scope import owner_scoped_key, validated_key_scope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    # From the submodule, not the package: these three are Protocols that
    # `threetears.nats` stopped re-exporting when its nats-py-backed surface went lazy.
    # Annotation-only, so the eager `kv` import here costs an L1 consumer nothing.
    from threetears.nats.kv import KvBucketLike, KvCapable, KvDeclaring, KvDeclaringClient

    from threetears.core.coordination.replay_anchor import ReplayAnchor

__all__ = ["CLOCK_DRIFT_ALLOWANCE", "ReplayGuard", "ReplayLedger"]

log = get_logger(__name__)

#: how far the clocks of two NTP-synchronised platform hosts -- a verifier and the NATS broker -- may
#: disagree. Added to every guard's verifier future tolerance, because the creation time the wipe
#: check compares against is the broker's clock while the tolerance is measured on the verifier's.
#: Every second of it is also a second of refused traffic after a broker restart.
#:
#: The same clock-agreement requirement as
#: :data:`~threetears.core.security.ISSUE_TIME_FUTURE_TOLERANCE`, between a different pair of
#: hosts: that one is signer against verifier and is owned by the verifiers, this one is verifier
#: against broker and is owned here. A pod-signed proof's guard therefore refuses for their sum.
CLOCK_DRIFT_ALLOWANCE = timedelta(seconds=5)


#: what the guard's own first message is keyed by, as a nonce. An artifact that carries it is refused, as one used before
_BEGINNING: Final[str] = "threetears: what this ledger holds begins here"


class _TellsWhenItBegan(Protocol):
    """a bucket that can tell since when it holds what was written to it (:class:`threetears.nats.kv.NatsKvBucket`)."""

    async def date_begun(self) -> datetime:
        """since when it holds what was written to it."""
        ...


def _tells_when_it_began(bucket: object) -> bool:
    """whether a bucket is one that can. Asked of its TYPE: a test double that answers every attribute is none.

    :param bucket: the bucket
    :ptype bucket: object
    :return: whether
    :rtype: bool
    """
    return callable(getattr(type(bucket), "date_begun", None))


class _ReconnectHooking(Protocol):
    """the slice of :class:`threetears.nats.NatsClient` a guard uses to hear that NATS came back."""

    def add_reconnect_callback(self, callback: Callable[[], Awaitable[None]]) -> None:
        """register an async hook run after each successful reconnect.

        :param callback: an argument-less coroutine function
        :ptype callback: Callable[[], Awaitable[None]]
        :return: None
        :rtype: None
        """
        ...


@runtime_checkable
class ReplayLedger(Protocol):
    """what a caller uses of a :class:`ReplayGuard`: a parameter typed by it takes the guard or a double of it
    (:class:`~threetears.core.testing.replay_guard.FakeReplayGuard`)."""

    @property
    def bucket_name(self) -> str:
        """the KV bucket the ledger keeps its ids in."""
        ...

    @property
    def verifier_future_tolerance(self) -> timedelta:
        """how far in the future an id's issue time may be and still be recorded."""
        ...

    def require_covers(self, future_tolerance: timedelta) -> None:
        """refuse a verifier whose future tolerance the ledger was not sized for."""
        ...

    async def refusing_until(self) -> datetime | None:
        """until when every id is refused (a ledger that lost its memory), or None."""
        ...

    async def bind(self) -> None:
        """bind the ledger's bucket before the first record."""
        ...

    async def record_unique(self, nonce: str, *, issued_at: datetime) -> bool:
        """record ``nonce`` once: True the first time, False for a replay."""
        ...


class ReplayGuard:
    """records single-use nonces in a shared, TTL'd KV bucket; rejects any second sighting."""

    # a declaring guard (the default) owns its bucket and needs a client that can declare one; a
    # bind-only guard needs only the open. The overloads say so to a type checker, and __init__
    # refuses at run time what slips past one.
    @overload
    def __init__(
        self,
        nats_client: "KvDeclaringClient",
        *,
        bucket_name: str,
        ttl_seconds: int,
        verifier_future_tolerance: timedelta,
        anchor: "ReplayAnchor | None" = None,
        create_if_missing: Literal[True] = True,
        key_scope: str | None = None,
        max_bytes: int | None = None,
        storage: Literal["memory", "file"] = "memory",
        replicas: int | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self,
        nats_client: "KvCapable",
        *,
        bucket_name: str,
        ttl_seconds: int,
        verifier_future_tolerance: timedelta,
        anchor: "ReplayAnchor | None" = None,
        create_if_missing: Literal[False],
        key_scope: str | None = None,
    ) -> None: ...

    def __init__(
        self,
        nats_client: "KvCapable",
        *,
        bucket_name: str,
        ttl_seconds: int,
        verifier_future_tolerance: timedelta,
        anchor: "ReplayAnchor | None" = None,
        create_if_missing: bool = True,
        key_scope: str | None = None,
        max_bytes: int | None = None,
        storage: Literal["memory", "file"] = "memory",
        replicas: int | None = None,
    ) -> None:
        """configure the guard; the bucket is opened by :meth:`bind`, which a service calls at start.

        :param nats_client: a connected client. A guard that DECLARES its bucket
            (``create_if_missing=True``) declares it as its OWNER, so it needs a
            :class:`threetears.nats.kv.KvDeclaringClient` (:class:`threetears.nats.NatsClient` and
            the testing fake are one); a bind-only guard opens through
            :meth:`threetears.nats.kv.KvCapable.kv_bucket` alone
        :ptype nats_client: KvCapable
        :param bucket_name: KV bucket suffix; the wrapper prefixes it with the namespace. Pick a
            bucket dedicated to one assertion kind (e.g. ``pop_nonces``) so unrelated nonces never
            collide across surfaces
        :ptype bucket_name: str
        :param ttl_seconds: how long a recorded nonce is remembered — set equal to the assertion's
            accept window. MUST be positive: a non-positive TTL would mean entries never expire,
            growing the bucket without bound
        :ptype ttl_seconds: int
        :param verifier_future_tolerance: how far ahead of the verifier's clock the verifier
            accepts an artifact's issue time. The guard refuses, after a wipe, anything issued within
            this plus :data:`CLOCK_DRIFT_ALLOWANCE` of the bucket's creation time. Deliberately has
            no default: it is a property of the verifier, which confirms it with
            :meth:`require_covers`. It is the verifier's FUTURE bound only, never the window in
            which an old artifact is still accepted; for a pod-signed proof it is
            :data:`~threetears.core.security.ISSUE_TIME_FUTURE_TOLERANCE`, for a client-signed
            DPoP proof :data:`~threetears.core.security.CLIENT_ISSUE_TIME_FUTURE_TOLERANCE`. MUST
            NOT be negative
        :ptype verifier_future_tolerance: timedelta
        :param anchor: durable record of when this ledger FIRST existed
            (:mod:`threetears.core.coordination.replay_anchor`). Without one the guard cannot
            tell a first run from a wipe and applies the watermark to both -- correct after a
            wipe, and on a first run a window of refusals protecting nothing. With one, the
            watermark applies only when the anchor predates the bucket, which is what a wipe
            looks like. Optional because the registry server and the tool pod deliberately hold
            only a NATS client, and a few seconds of refused internal RPC that retries does not
            justify wiring durable storage into them
        :ptype anchor: ReplayAnchor | None
        :param create_if_missing: ``True`` (the default) DECLARES the bucket, creating it when
            absent -- and recreating it after a broker wipe; ``False`` only BINDS a bucket another
            identity declared and never issues STREAM.CREATE. A pod holds no stream-management verb,
            so a pod's guard binds, and after a wipe it refuses every artifact until the declarer
            (the hub) has recreated the bucket -- failing closed, never recording into nothing
        :ptype create_if_missing: bool
        :param key_scope: the owner scope every nonce key leads with (``{key_scope}.{digest}``),
            for a ledger kept in a bucket SHARED by many owners -- the platform's
            ``proxy_assertion_nonces``, which every pod binds and in which each pod is granted only
            the keys under its own :func:`~threetears.nats.subject_permissions.kv_key_scope_for`.
            ``None`` keys by the digest alone, for a bucket this ledger has to itself. Owners never
            share a ledger this way, which is sound because an assertion is bound to the one pod it
            was issued for: its replay to another owner fails verification before the guard is asked
        :ptype key_scope: str | None
        :param max_bytes: the bucket's byte bound, set by the declaration (the owner reconciles it onto
            a live bucket in place); ``None`` declares none. Size it from the measured steady state:
            a nonce lives ``ttl_seconds``, so the bucket holds about (writes a second) x
            ``ttl_seconds`` x (bytes a stored nonce takes) and never grows past that. A full bucket
            refuses the next nonce (``discard: new``), which this guard reports as a refused
            artifact -- failing closed on its own bucket rather than filling the NATS servers'
            shared memory store for every other bucket. Only a declaring guard sizes its bucket
        :ptype max_bytes: int | None
        :param storage: what the declared bucket is kept in: ``"memory"`` (the default), or ``"file"`` where the NATS
            servers give no memory. Files change nothing of the wipe rule: a bucket made again is newer, and a proof
            from before it is refused
        :ptype storage: Literal["memory", "file"]
        :param replicas: how many servers hold the declared bucket; ``None`` one
        :ptype replicas: int | None
        :raises ValueError: when ``ttl_seconds`` is not positive, the tolerance is negative,
            ``key_scope`` is not one literal subject token, ``max_bytes`` is not positive, or a
            bind-only guard is given a ``max_bytes``
        :raises TypeError: when the guard declares its bucket and the client cannot declare one
        """
        if ttl_seconds <= 0:
            raise ValueError(f"ReplayGuard ttl_seconds must be positive, got {ttl_seconds}")
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError(f"ReplayGuard max_bytes must be positive, got {max_bytes}")
        if max_bytes is not None and not create_if_missing:
            raise ValueError(
                f"ReplayGuard for {bucket_name!r} binds a bucket another identity declares and sizes; "
                f"a bind-only guard takes no max_bytes"
            )
        if verifier_future_tolerance < timedelta(0):
            raise ValueError(
                f"ReplayGuard verifier_future_tolerance must not be negative, got {verifier_future_tolerance}"
            )
        # refused here rather than at bind, so a service whose client cannot own its nonce bucket
        # fails at construction, not at its first artifact
        if create_if_missing and not callable(getattr(nats_client, "ensure_kv_bucket", None)):
            raise TypeError(
                f"ReplayGuard declares its bucket {bucket_name!r} as its owner and needs a client with "
                f"ensure_kv_bucket; {type(nats_client).__name__} has none. Pass a NatsClient, or "
                f"create_if_missing=False to bind a bucket another identity declares"
            )
        self._key_scope = validated_key_scope(key_scope, primitive="ReplayGuard")
        self._client = nats_client
        self._bucket_name = bucket_name
        self._ttl = timedelta(seconds=ttl_seconds)
        self._verifier_future_tolerance = verifier_future_tolerance
        self._anchor = anchor
        self._create_if_missing = create_if_missing
        self._max_bytes = max_bytes
        self._storage = storage
        self._replicas = replicas
        # Read once, at bind, and kept: the anchor is a fact about this ledger's whole history, so
        # re-reading it per artifact would put a durable round trip on the hot path to learn
        # something that cannot change while the process runs. A failed read stays None and is
        # tried again at the next record.
        self._ledger_first_existed: datetime | None = None
        self._bucket: "KvBucketLike | None" = None
        self._bucket_lock = asyncio.Lock()

    @property
    def bucket_name(self) -> str:
        """the configured bucket suffix.

        :return: bucket name
        :rtype: str
        """
        return self._bucket_name

    @property
    def retention(self) -> timedelta:
        """how long a recorded nonce is remembered, so a verifier can check it outlives its artifacts.

        :return: the configured ttl
        :rtype: timedelta
        """
        return self._ttl

    @property
    def verifier_future_tolerance(self) -> timedelta:
        """the verifier future tolerance this guard's wipe check was sized for.

        :return: the configured tolerance, excluding the drift allowance
        :rtype: timedelta
        """
        return self._verifier_future_tolerance

    def require_covers(self, future_tolerance: timedelta) -> None:
        """refuse to serve a verifier whose future tolerance this guard was not sized for.

        A verifier that accepts issue times further ahead than the guard expects would let a
        replay stamped at that edge past the wipe check, with nothing to say so. Calling this where
        the verifier is configured turns that silent hole into a startup failure.

        :param future_tolerance: how far ahead of its clock the calling verifier accepts an issue
            time
        :ptype future_tolerance: timedelta
        :return: None
        :rtype: None
        :raises ValueError: when ``future_tolerance`` exceeds this guard's configured tolerance
        """
        if future_tolerance > self._verifier_future_tolerance:
            raise ValueError(
                f"ReplayGuard {self._bucket_name!r} was sized for a verifier future tolerance of "
                f"{self._verifier_future_tolerance}, but its verifier accepts issue times up to "
                f"{future_tolerance} ahead; a replay stamped at that edge would pass the wipe check. "
                "Construct the guard with verifier_future_tolerance at least the verifier's future tolerance."
            )

    async def record_unique(self, nonce: str, *, issued_at: datetime) -> bool:
        """record ``nonce``; return ``True`` if FRESH, ``False`` if it must be REFUSED.

        Refused means either already recorded (a replay), or issued before the bucket's current
        incarnation began, allowing for the verifier's future tolerance and
        :data:`CLOCK_DRIFT_ALLOWANCE` -- an artifact whose earlier sighting a wipe may have erased.
        The nonce is recorded either way, so a refused artifact stays refused.

        The nonce is hashed into a fixed, KV-safe key, so any nonce format is accepted and the raw
        nonce is never stored as a key. Backed by CAS create-if-absent, so the fresh/replay
        decision is atomic even under concurrent calls on different replicas.

        :param nonce: the per-assertion nonce to consume
        :ptype nonce: str
        :param issued_at: no later than the earliest moment the artifact could first have been
            accepted -- normally its signed issue time. MUST be timezone-aware
        :ptype issued_at: datetime
        :return: ``True`` when the artifact may be used, ``False`` when it must be refused
        :rtype: bool
        :raises ValueError: when ``issued_at`` is timezone-naive
        :raises threetears.nats.KvError: on a KV transport failure, when the bucket's creation
            time cannot be read, or when the create is refused over a key nobody holds (its replicas
            have no quorum) -- the caller MUST treat this as a failed check and DENY
            (fail-closed), never as fresh
        """
        if issued_at.tzinfo is None:
            raise ValueError("ReplayGuard.record_unique requires a timezone-aware issued_at")
        bucket = await self._bound_bucket()
        # the anchor BEFORE the create, so the ledger's first-existence moment is never stamped
        # after a nonce it has to predate. A no-op once read; this is where a bind-time read that
        # failed is retried, because a retry after the create would reopen the race bind closes.
        await self._read_anchor()
        key = self._key(nonce)
        revision = await bucket.create(key=key, value=b"1")
        fresh = revision is not None  # None == key already existed == replay
        if not fresh and await bucket.get(key=key) is None:
            # a create refused over a key nobody holds: replicas without a quorum take the first write, never
            # confirm it, and refuse its retry. Nothing says whether this nonce was seen, so it is not called a replay
            raise KvError(f"the ledger {self._bucket_name!r} cannot tell whether an artifact was used before")
        if fresh:
            # read only after the create: a wipe landing between the two can only move this
            # later, which refuses more, never less.
            date_created = await self._date_begun(bucket)
            refusal_reach = self._verifier_future_tolerance + CLOCK_DRIFT_ALLOWANCE
            refuses_before = await self._refuses_artifacts_issued_before(date_created)
            if refuses_before is not None and issued_at < refuses_before:
                log.warning(
                    "ReplayGuard refused an artifact issued before its bucket was created; "
                    "the bucket was wiped or is new, so an earlier sighting cannot be ruled out",
                    extra={
                        "extra_data": {
                            "bucket": self._bucket_name,
                            "issued_at": issued_at.isoformat(),
                            "bucket_date_created": date_created.isoformat(),
                            "refusal_reach_seconds": refusal_reach.total_seconds(),
                        }
                    },
                )
                fresh = False
        return fresh

    async def refusing_until(self) -> datetime | None:
        """whether this guard is inside its post-wipe refusal window right now, and until when.

        The question a surface asks BEFORE it looks at a credential or an artifact, so it can
        answer every request in the window with one retryable reply that depends on nothing the
        caller sent. Without it the refusal surfaces wherever the artifact happens to be checked
        -- on a password login, after the password verified, where the only answer that leaks
        nothing is the one a wrong password gets.

        It depends only on the bucket's creation time, the reach, and the anchor: never on an
        artifact. The moment it returns is computed by the one function :meth:`record_unique`
        uses, so the two cannot disagree: inside the window, an artifact issued before the
        returned moment is refused, and one issued at or after it is not refused by the wipe
        rule.

        ``None`` means the guard is not refusing by the wipe rule NOW: either its bucket did not
        replace a lost one, or the reach has passed on this host's clock. After that an artifact
        can still be refused for it -- one issued inside the reach and presented late -- and
        that is a property of the artifact, not of the moment.

        It records no nonce. Like :meth:`bind` it opens the bucket when nothing has, and reads
        (stamping, if nothing has) the anchor. It costs one creation-time read from the broker
        per call.

        :return: the moment the window ends, timezone-aware UTC, or ``None`` when the guard is
            not inside it
        :rtype: datetime | None
        :raises threetears.nats.KvError: when the bucket cannot be opened or its creation time
            cannot be read -- the caller MUST NOT read that as "not refusing"
        """
        bucket = await self._bound_bucket()
        await self._read_anchor()
        refuses_before = await self._refuses_artifacts_issued_before(await self._date_begun(bucket))
        inside = refuses_before is not None and datetime.now(UTC) < refuses_before
        return refuses_before if inside else None

    async def _refuses_artifacts_issued_before(self, date_created: datetime) -> datetime | None:
        """the wipe rule, once: the issue time below which an artifact is refused, if the rule applies.

        The single computation behind :meth:`record_unique`'s refusal and
        :meth:`refusing_until`'s answer.

        :param date_created: the bucket's creation time, from the broker's clock
        :ptype date_created: datetime
        :return: the bucket's creation time plus the refusal reach when this bucket replaced a
            lost one, else ``None``
        :rtype: datetime | None
        """
        replaced = await self._bucket_replaced_a_lost_one(date_created)
        return date_created + self._verifier_future_tolerance + CLOCK_DRIFT_ALLOWANCE if replaced else None

    async def _bucket_replaced_a_lost_one(self, date_created: datetime) -> bool:
        """whether this bucket replaced an earlier one whose nonces were lost.

        The watermark exists for that case alone. Without an anchor the guard cannot tell it
        from a first run and must assume it, which is what makes a fresh deployment refuse
        artifacts it has no reason to doubt.

        **Every failure answers ``True``.** An anchor that cannot be read, or written, leaves the
        guard exactly as blind as having none, and the blind answer is the conservative one. It
        must never be the permissive one: an anchor whose write silently failed would read as
        absent forever, and a guard that treated absence as proof of a first run would skip the
        watermark after every wipe.

        :param date_created: the bucket's creation time, from the broker's clock
        :ptype date_created: datetime
        :return: whether the watermark should be applied
        :rtype: bool
        """
        replaced = True
        if self._anchor is not None:
            if self._ledger_first_existed is not None:
                # The anchor is stamped on this fleet's clock and the creation time on the
                # broker's, so the same drift the watermark allows for applies to the
                # comparison. Inside that band the two happened together, which is a first run.
                replaced = self._ledger_first_existed < date_created - CLOCK_DRIFT_ALLOWANCE
        return replaced

    async def _read_anchor(self) -> None:
        """read this ledger's first-existence moment, stamping it now if nothing has, once per process.

        **A failure logs and leaves the moment unknown**, which :meth:`_bucket_replaced_a_lost_one`
        answers conservatively, and the read is tried again at the next record, before its create.
        It is only ever called before a nonce is created, never after, because a first stamp that
        lands after a nonce's create can post-date a wipe that erased that nonce. It never raises:
        an anchor that cannot be read leaves the guard exactly as blind as having none, which is a
        reason to keep the watermark, not to refuse to run.

        :return: None
        :rtype: None
        """
        if self._anchor is not None and self._ledger_first_existed is None:
            try:
                self._ledger_first_existed = await self._anchor.first_existed(self._bucket_name, now=datetime.now(UTC))
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- see below
                # Deliberately broad, and narrow in effect: an anchor is a Protocol, so the
                # storage failures an implementation raises are not this module's to
                # enumerate. Every one of them means the same thing here -- the guard cannot
                # tell -- and the answer is to keep today's conservative behaviour. Logged
                # with the type and message, because a permanently unreachable anchor is a
                # silent return to a window an operator was told had gone.
                contain(
                    exc,
                    log=log,
                    what="replay anchor unreadable; falling back to the creation-time watermark",
                    extra={
                        "bucket": self._bucket_name,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )

    async def bind(self) -> None:
        """open this guard's KV bucket, creating it when absent unless built bind-only. Idempotent and async-safe.

        **A service calls this at startup, before it serves any artifact.** After a wipe the
        guard refuses every artifact issued before its bucket's creation time plus the refusal
        reach, and the bucket is created by whichever call opens it first. Binding at start moves
        that creation time before any artifact this process could issue or accept, so after a
        NATS wipe the watermark refuses only artifacts issued before the service started, or
        within the reach of its start. Left to the first :meth:`record_unique`, the bucket is
        created at first USE instead, and every artifact issued between the service starting and
        that first use -- including the one that triggered it -- is refused as a possible replay
        although it was issued after the service came up. After a restart that surfaces as a
        failed login or a refused tool call with nothing wrong but the order of two events.

        **It returns nothing.** The bucket is the ledger's storage, and a caller that held it
        could write or delete nonce keys around the hashing and create-if-absent that make a
        sighting single-use -- deleting one reopens a replay.

        **It reads, and if nothing has yet stamped it, stamps the anchor**, so this ledger's
        first-existence moment is fixed before this process records its first nonce. Left to the
        first record, the anchor is read after that nonce's create: a wipe landing between the
        two, with another replica's record stamping the anchor first, would put the ledger's
        birth AFTER the wipe, read as a first run, and admit a replay of that nonce. An anchor
        read or write failure never fails the bind -- it is logged, the guard keeps the
        conservative watermark, and the read is tried again before the next record's create.
        Only a bucket that cannot be opened fails it, because without the bucket nothing can be
        recorded at all; a service that binds at startup therefore fails to start, and is
        restarted, rather than coming up and refusing every artifact.

        **It hooks the client's reconnect**, once per guard, when the client's type offers
        ``add_reconnect_callback`` (:class:`threetears.nats.NatsClient` does). After each NATS
        reconnect the hook touches the bucket, so a bucket a broker restart wiped under this
        running process is recreated as the connection comes back, rather than by the next
        artifact -- which would otherwise be refused as having been issued before a bucket that
        did not yet exist. This improves availability only. Correctness never rests on it:
        :meth:`record_unique` reads the creation time fresh after every fresh create, so a wipe
        at any moment, hooked or not, can only make the check stricter. The hook never raises
        into the reconnect path; a failed touch is logged, and the next record recreates the
        bucket as it always has. Whether the hook was registered is logged once, here.

        **Precondition: one guard per bucket per client, kept for the client's life.** The client
        offers no way to remove a hook, so the hook lives as long as the client and pins this
        guard. A guard built again and again over one long-lived client -- a ``ToolServer``
        rebuilt over an injected connection, say -- leaves one hook per build, each holding its
        guard and costing one stream-info round trip per reconnect. Build the guard once and
        reuse it.

        :meth:`record_unique` calls this too, so a guard nobody bound still works; it only pays
        that window. Every caller shares one open: concurrent calls wait on the first rather than
        opening the bucket again, and later calls return without a round trip.

        :return: None
        :rtype: None
        :raises threetears.nats.KvError: when the bucket cannot be opened or created
        """
        await self._bound_bucket()

    async def _bound_bucket(self) -> "KvBucketLike":
        """the bucket handle, binding it first when nothing has.

        :return: the bound bucket handle
        :rtype: KvBucketLike
        :raises threetears.nats.KvError: when the bucket cannot be opened or created
        """
        if self._bucket is None:
            async with self._bucket_lock:
                if self._bucket is None:
                    # memory storage: a wipe is detected by record_unique's creation-time check,
                    # not survived. see the module docstring.
                    bucket = await self._open_bucket()
                    await self._begin(bucket)
                    # after the bucket exists, so a first run stamps a moment no earlier than its
                    # creation; before the handle is published, so no record runs ahead of it.
                    await self._read_anchor()
                    reconnect_hooked = self._hook_reconnect()
                    self._bucket = bucket
                    log.info(
                        "ReplayGuard bound its bucket",
                        extra={
                            "extra_data": {
                                "bucket": self._bucket_name,
                                "anchor_read": self._ledger_first_existed is not None,
                                "reconnect_hooked": reconnect_hooked,
                            }
                        },
                    )
        return self._bucket

    async def _begin(self, bucket: "KvBucketLike") -> None:
        """write the bucket's first message, when it can tell by it that it lost what it held.

        One that is there already stays as it is: only the very first message of a stream counts. A failure is logged and
        costs only time: the first artifact is the first message then, and is refused.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :return: None
        :rtype: None
        """
        if _tells_when_it_began(bucket):
            try:
                await bucket.create(key=self._key(_BEGINNING), value=b"1")
            except KvError as exc:
                contain(exc, log=log, what="ReplayGuard could not begin its bucket; the next artifact does")

    async def _date_begun(self, bucket: "KvBucketLike") -> datetime:
        """when what the bucket holds began, or its creation time from a bucket that cannot tell.

        :param bucket: the bucket
        :ptype bucket: KvBucketLike
        :return: the time, by the broker's clock
        :rtype: datetime
        :raises threetears.nats.KvError: when it cannot be read
        """
        if _tells_when_it_began(bucket):
            return await cast("_TellsWhenItBegan", bucket).date_begun()
        return await bucket.date_created()

    async def _open_bucket(self) -> "KvBucketLike":
        """declare the bucket as its owner, or bind it when this guard is bind-only.

        A declaring guard OWNS its bucket: the declaration reconciles the live bucket's whole
        shape, so a bucket left on file storage -- by a release that opened it before it was
        declared, or by hand -- is recreated on memory, empty, rather than bound as it is with a
        warning at every boot. Emptying it is safe, and that rests on this module's own check, not
        on hope: a recreate gives the bucket a new creation time, and :meth:`record_unique` reads
        that time after every fresh create and refuses anything issued before it (plus the
        refusal reach) -- the same rule that makes a broker wipe safe. A nonce lost with the old
        bucket can therefore only be presented again inside a window the guard already refuses.
        The declaration is remembered by the client and repeated after a reconnect, so a wiped
        bucket also comes back on memory.

        :return: the bucket handle
        :rtype: KvBucketLike
        :raises threetears.nats.KvError: when the bucket cannot be declared or opened
        """
        if self._create_if_missing:
            declaring = cast("KvDeclaring", self._client)
            bucket = await declaring.ensure_kv_bucket(
                name=self._bucket_name,
                ttl=self._ttl,
                storage=self._storage,
                history=1,
                create_if_missing=True,
                # only a bucket in memory has an owner that may make it again in another shape
                owns_bucket=self._storage == "memory",
                drop_file_storage=self._storage == "memory",
                replicas=self._replicas,
                max_bytes=self._max_bytes,
            )
        else:
            bucket = await self._client.kv_bucket(
                name=self._bucket_name,
                ttl=self._ttl,
                create_if_missing=False,
                history=1,
            )
        return bucket

    def _hook_reconnect(self) -> bool:
        """register :meth:`_rebind_after_reconnect` with the client, when the client offers hooks.

        Checked on the client's TYPE: the capability is a method the class defines, and a test
        double that answers every attribute must not be mistaken for a client that has one.

        :return: whether a hook was registered
        :rtype: bool
        """
        # A BIND-ONLY guard hooks nothing: the touch exists to RECREATE a wiped bucket, which such
        # a guard cannot do. It would only wait for the declarer (the bind waits for an absent
        # bucket), and it would wait inside the client's reconnect callbacks, which run one after
        # another -- holding up every hook registered after it. Its next record re-binds anyway.
        hooked = self._create_if_missing and callable(getattr(type(self._client), "add_reconnect_callback", None))
        if hooked:
            hooking = cast("_ReconnectHooking", self._client)
            hooking.add_reconnect_callback(self._rebind_after_reconnect)
        return hooked

    async def _rebind_after_reconnect(self) -> None:
        """touch the bucket after a reconnect, so a wiped one is recreated now; never raises.

        Reading the creation time goes through the wrapper's self-heal, which recreates a
        vanished stream with the bucket's original configuration. The creation time it logs says
        which happened: unchanged, the bucket survived; a new moment, it was recreated.

        :return: None
        :rtype: None
        """
        bucket = self._bucket
        if bucket is not None:
            try:
                date_created = await bucket.date_created()
                await self._begin(bucket)
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- runs inside the client's reconnect path
                # a hook must not be what fails a reconnect, and nothing is lost by missing
                # this touch: the next record recreates the bucket, as it did before the hook.
                contain(
                    exc,
                    log=log,
                    what=(
                        "ReplayGuard could not touch its bucket after a NATS reconnect; the next record "
                        "recreates it if it was wiped"
                    ),
                    extra={"bucket": self._bucket_name, "error": f"{type(exc).__name__}: {exc}"},
                )
            else:
                log.info(
                    "ReplayGuard touched its bucket after a NATS reconnect",
                    extra={
                        "extra_data": {"bucket": self._bucket_name, "bucket_date_created": date_created.isoformat()}
                    },
                )

    def _key(self, nonce: str) -> str:
        """hash the nonce into a fixed-length, KV-safe key (also avoids storing the raw nonce).

        :param nonce: the nonce to key
        :ptype nonce: str
        :return: the digest, led by the owner scope when the guard has one
        :rtype: str
        """
        return owner_scoped_key(self._key_scope, hashlib.sha256(nonce.encode("utf-8")).hexdigest())
