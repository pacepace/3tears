"""in-memory fake of :class:`threetears.nats.NatsKvBucket` + :class:`~threetears.nats.NatsClient`.

published rather than kept per-repo: every consumer that touches KV was
writing its own double of this same narrow surface, and a double that
drifts from the wrapper is how a KV bug ships green.

**every operation yields to the event loop before it touches state.** a
double whose methods never await cannot interleave, so `asyncio.gather`
runs each call to completion in turn and a read-then-write store passes
the concurrency test a real broker would fail. that is not hypothetical:
it is how a non-atomic redemption and a dropped revision guard both
survived a full suite. mirrors the wrapper surface consumers actually
use:

- :meth:`FakeKvBucket.create` returns the new revision on success or
  ``None`` on CAS conflict (key already present).
- :meth:`FakeKvBucket.get` returns ``bytes | None``.
- :meth:`FakeKvBucket.get_entry` returns ``(bytes, revision) | None``.
- :meth:`FakeKvBucket.get_latest` returns ``(bytes | None, revision)``: the
  key's latest message, a deletion marker included, with revision ``0`` for
  a key that has none.
- :meth:`FakeKvBucket.update` returns the new revision on success or
  ``None`` on CAS conflict: it lands only when the key's latest message --
  live value, deletion marker, or none at all for revision ``0`` -- is at the
  expected revision, as the server's expected-last-subject-sequence does.
- :meth:`FakeKvBucket.delete` leaves a marker with its own revision, as a
  real delete publishes one; :meth:`FakeKvBucket.create` lands over it.
- :meth:`FakeKvBucket.delete` accepts an optional ``revision`` and
  returns ``True`` on success or absent key, ``False`` on CAS mismatch.
- :meth:`FakeKvBucket.delete` accepts an optional ``marker_ttl``: its marker
  is removed once the bucket's clock passes it (:meth:`FakeKvBucket.advance_clock`),
  leaving the key nothing, as the real wrapper's lapsing purge marker is.
  :attr:`FakeKvBucket.stored_messages` and :attr:`FakeKvBucket.stored_bytes`
  report what the bucket holds, markers included.
- :meth:`FakeKvBucket.date_created` reports when the bucket was created, and
  :meth:`FakeKvBucket.wipe` empties it, moves that time forward and restarts
  its revisions at 1, which is what a broker restart does to a memory-backed
  bucket once something has recreated it; :meth:`FakeKvBucket.vanish` leaves
  it absent until the next operation recreates it, as the real wrapper's
  self-heal does -- through a handle that may create it. Through a BIND-ONLY
  handle (a bucket named in ``declared_buckets``, or bound with
  ``ensure_kv_bucket(create_if_missing=False)``) the operation raises
  :class:`threetears.nats.KvBucketNotFoundError` instead and the bucket stays
  absent, as the real handle does once its wait for the declarer is spent.
- a bind-only open of an absent bucket (``kv_bucket`` / ``ensure_kv_bucket``
  with ``create_if_missing=False``) raises
  :class:`threetears.nats.KvBucketNotFoundError`, which is a ``KvError``, as
  the real client does.
- :meth:`FakeKvBucket.become_unreachable` makes every operation raise a given
  error, before it touches state, until :meth:`FakeKvBucket.become_reachable`:
  an outage that loses nothing, as distinct from a vanished bucket.
- a bucket given ``granted_key_scope`` is one a pod reaches through its grant on a shared bucket
  (``subject_permissions.kv_owner_keys``: ``<scope>.>`` only): every operation on a key, or a listing
  or watch of a prefix, outside ``<scope>.`` raises :class:`threetears.nats.KvError` before it touches
  state, as the real call raises once its unanswered request runs out its deadline (a permissions
  violation is never answered), and the key is kept in :attr:`FakeKvBucket.refused_keys`. Raised at
  once: the double never waits. ``None`` (the default) grants every key.
- :meth:`FakeKvBucket.watch_key` yields the key's latest message -- a value,
  or a deletion marker with ``value=None`` -- then every later write or
  delete of that key, as :meth:`threetears.nats.NatsKvBucket.watch_key`
  does. It yields :class:`threetears.nats.kv_watch.KvKeyUpdate`, the same
  type, so a consumer's test runs the code path production runs.
- :meth:`FakeKvBucket.watch_prefix` yields every key under a prefix as it stands, ``None`` once
  caught up, then every later change, as :meth:`threetears.nats.NatsKvBucket.watch_prefix` does: a
  removal only of a key it yielded, a key that went while its pushes were lost
  (:meth:`FakeKvBucket.lose_watch_pushes`) reported as deleted at the catch-up a reconnect forces
  (:meth:`FakeKvBucket.catch_up_watches`, run by :meth:`FakeNatsClient.reconnect`).
  :meth:`FakeNatsClient.disconnect` loses the connection: every open prefix watch fails with
  :class:`threetears.nats.KvError`, :attr:`FakeKvBucket.connection_lost` answers ``True`` and pushes are lost until
  :meth:`FakeNatsClient.reconnect`, which catches the watches up and resolves the future
  :meth:`FakeKvBucket.next_reconnect` handed out, as the real client's reconnect signal does.
  :meth:`FakeKvBucket.fail_watches` fails every open prefix watch with a given error while connected (a refusal).
- a bucket given ``subject_delete_marker_ttl`` (``FakeNatsClient.ensure_kv_bucket``) places the
  server's ``MaxAge`` marker when a per-entry TTL runs out -- at the moment
  :meth:`FakeKvBucket.advance_clock` passes it -- and every watch of the key is told it went, as
  NATS ADR-43 limit markers tell them; the marker lapses after that lifetime. Without it a lapsed
  entry leaves nothing and tells no watcher, as on a stream without the setting.
- :meth:`FakeNatsClient.add_reconnect_callback` registers a hook and
  :meth:`FakeNatsClient.reconnect` runs every hook, as a real reconnect does.
- :meth:`FakeNatsClient.ensure_kv_bucket` declares as the real client does, and remembers a
  declaration that may create, on memory or file storage; :meth:`FakeNatsClient.restart_broker`
  loses every bucket, puts back only the remembered ones, runs each declaration's ``on_restored``
  refill with its bucket (one that raises stays owed, :meth:`FakeNatsClient.refill_owed`), then
  runs the reconnect hooks. A declaration that ``still_wanted`` says is no longer wanted is
  forgotten instead of put back.
- a bucket declared with ``max_bytes`` refuses, with :class:`threetears.nats.KvError`, a write that
  would bring what it holds to the bound, as a ``discard: new`` stream does -- unless the write
  replaces a key's latest message no smaller than itself, which the server admits at the bound
  because it drops that message as it stores the new one. What it holds is counted the way the
  server's memory store counts it: per retained message (the latest per key, deletion markers
  included), the subject ``$KV.<bucket>.<key>``, the value, a delete marker's ``KV-Operation``
  header, and 16 bytes of overhead. The headers a TTL or CAS write carries are not counted, so the
  double's total runs a few dozen bytes per such message under the server's.

the fake stores data in a plain dict keyed by bucket name so multiple
buckets created from the same client share no state. revision counter
is bucket-local and monotonic per incarnation: a wiped or vanished bucket
starts again at 1, as a recreated stream's sequence does.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, TypeVar

from uuid import uuid7

from pydantic import BaseModel

from threetears.core.frozen_state import frozen, hashed_map, with_entry, without_entry
from threetears.core.loop_turns import LoopTurns, stepped
from threetears.nats.change_log import ChangeLogEntry, ChangeLogState
from threetears.nats.errors import (
    ChangeLogKeyMovedError,
    KvBucketNotFoundError,
    KvConfigMismatch,
    KvError,
    KvFullError,
    KvReadRefusedError,
    KvRollupRefusedError,
    KvValueTooLargeError,
    PublishError,
)
from threetears.nats.kv_watch import DEFAULT_KEY_WATCH_HEARTBEAT, DEFAULT_KEY_WATCH_RETRY, KvKeyUpdate
from threetears.observe import contain, get_logger

if TYPE_CHECKING:
    from threetears.nats.client import PublishPin
    from threetears.nats.subjects import Subject

__all__ = ["FakeChangeLog", "FakeKvBucket", "FakeNatsClient", "FakeSubscription"]

log = get_logger(__name__)

#: the envelope a typed subscription decodes each message into
_Envelope = TypeVar("_Envelope", bound=BaseModel)

#: the bytes nats-server's memory store adds to each message's subject, headers and value when it
#: counts a stream's size against ``max_bytes``
_STORED_MESSAGE_OVERHEAD = 16

#: the header block a KV delete publishes its marker with, as nats-py encodes it
_DELETE_MARKER_HEADERS = b"NATS/1.0\r\nKV-Operation: DEL\r\n\r\n"

#: the header block of the marker the server places when a key goes by age, on a stream with limit markers (ADR-43)
_MAX_AGE_MARKER_HEADERS = b"NATS/1.0\r\nNats-Marker-Reason: MaxAge\r\n\r\n"

#: the characters a prefix watch refuses, as the real one does
_PREFIX_WATCH_FORBIDDEN = frozenset({"*", ">", " ", "\t", "\r", "\n"})


class _YieldOnce:
    """suspend the coroutine once, handing control back to the event loop.

    deliberately NOT ``asyncio.sleep(0)``: several suites spy on ``asyncio.sleep`` to assert a
    code path does not back off, and a double that slept would be counted as the code under
    test sleeping.
    """

    def __await__(self) -> Generator[None, None, None]:
        yield


@dataclass
class _Entry:
    """internal storage entry.

    :ivar expires_at: the bucket-clock time the server would remove a per-entry-TTL entry, or
        ``None`` for an entry that lives as long as the bucket
    """

    value: bytes
    revision: int
    expires_at: timedelta | None = None


@dataclass
class _Refill:
    """a remembered declaration's refill, and whether its bucket is owed it.

    :ivar on_restored: the declarer's refill, handed the bucket
    :ivar owed: whether the bucket was created again since a refill last returned
    """

    on_restored: Callable[[FakeKvBucket], Awaitable[None]]
    owed: bool = False


def _utc_now() -> datetime:
    """the clock of a fake nobody gave one.

    :return: the time
    :rtype: datetime
    """
    # prawduct:allow prawduct/test-scope -- code under test compares a bucket's times with its own real clock
    return datetime.now(UTC)


def _without_one[T](held: tuple[T, ...], gone: T) -> tuple[T, ...]:
    """``held`` without its first ``gone`` (by equality, as ``list.remove``).

    :param held: the items
    :ptype held: tuple
    :param gone: the one to drop
    :ptype gone: Any
    :return: the rest, in order
    :rtype: tuple
    :raises ValueError: when ``held`` has no ``gone``, as ``list.remove`` does
    """
    at = held.index(gone)
    return held[:at] + held[at + 1 :]


# parity-with: threetears.nats.kv.KvBucketLike
class FakeKvBucket:
    """in-memory fake mirroring :class:`threetears.nats.NatsKvBucket`.

    methods take kw-only args matching the wrapper surface so test
    fixtures exercise the same call shape production code uses.
    """

    def __init__(
        self,
        bucket_name: str,
        ttl: timedelta | None = None,
        storage: str = "memory",
        direct: bool | None = None,
        may_create: bool = True,
        max_bytes: int | None = None,
        subject_delete_marker_ttl: timedelta | None = None,
        *,
        granted_key_scope: str | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        """initialize empty fake bucket with zero revision counter.

        :param bucket_name: full bucket name (with namespace prefix)
        :ptype bucket_name: str
        :param ttl: the bucket TTL this bucket was opened with. Recorded and
            reported by :attr:`ttl` rather than applied -- the fake does not
            expire entries. It is carried because production code reads it back
            (``nats_distributed_lock`` compares the bucket's TTL against the one
            it asked for), and a double that cannot answer a question the real
            bucket answers is a double that hides the call.
        :ptype ttl: timedelta | None
        :param storage: the backing this bucket was opened with. Recorded and reported by
            :attr:`storage` for the same reason as ``ttl``: whether a caller asked for
            ``memory`` or ``file`` is a real difference in a clustered broker -- memory
            state is not reliably readable by another replica -- and a double that cannot
            answer it hides the choice
        :ptype storage: str
        :param direct: whether the bucket was opened with direct gets. Recorded and reported
            by :attr:`direct` for the same reason: a pod granted ``DIRECT.GET`` on one key
            and not ``STREAM.MSG.GET`` blocks on every read of a bucket opened without them
        :ptype direct: bool | None
        :param may_create: whether operations through this handle recreate the bucket once it has
            vanished, as a real handle opened with ``create_if_missing=True`` does. ``False`` is a
            bind-only handle, whose operations on a vanished bucket raise
            :class:`threetears.nats.KvBucketNotFoundError` instead; see :meth:`set_may_create`
        :ptype may_create: bool
        :param max_bytes: the most bytes the bucket may hold, applied as a ``discard: new`` stream
            applies it (see the module docstring); ``None``, zero or negative for no bound
        :ptype max_bytes: int | None
        :param subject_delete_marker_ttl: the server's limit markers: a key whose per-entry TTL runs out
            leaves a ``MaxAge`` marker living this long, and its watchers are told (see the module
            docstring); ``None`` for none
        :ptype subject_delete_marker_ttl: timedelta | None
        :param granted_key_scope: the owner scope a pod's grant on this bucket covers (``<scope>.>``,
            ``subject_permissions.kv_owner_keys``): any key or prefix outside ``<scope>.`` is refused, as the broker
            refuses it (see the module docstring). WHY: a key a pod's code forgot to scope passed every test on an
            ungranted double and was refused on the real pod, each read costing the call's deadline (2026-12-09).
            ``None`` grants every key
        :ptype granted_key_scope: str | None
        :param now: the server's clock, by which the bucket is made and its first message dated
        :ptype now: Callable[[], datetime]
        :return: None
        :rtype: None
        :raises ValueError: when ``subject_delete_marker_ttl`` is under one second, as the real declaration refuses;
            when ``granted_key_scope`` is not one literal subject token
        """
        _check_marker_ttl(bucket_name, subject_delete_marker_ttl)
        if granted_key_scope is not None and (
            not granted_key_scope or any(char in "*>. \t\r\n" for char in granted_key_scope)
        ):
            raise ValueError(f"granted_key_scope must be one literal subject token, got {granted_key_scope!r}")
        self._granted_key_scope = granted_key_scope
        self._now = now
        # every key or prefix the grant refused, in order: read-only, replaced whole
        self._refused_keys: tuple[str, ...] = ()
        self._marker_ttl = subject_delete_marker_ttl
        self._bucket_name = bucket_name
        self._may_create = may_create
        self._ttl = ttl
        self._storage = storage
        self._direct = direct
        self._max_bytes = max_bytes
        # every map below is a read-only snapshot replaced whole: a fake that changed one in place could hide the very
        # races (a reader holding it across an await) it exists to catch. The ones that grow with keys are hashed maps
        # (frozen_state.hashed_map, a persistent hash trie): a write makes anew its key's leaf and path, never the whole
        # map (a 33,786-row refill held the loop 15 ms a write when each copied every key), and what they store is their
        # live keys however long a test writes. Measured (2026-12-03, CPU, median of 7, host shared, load ~13 on 10
        # cores), a 33,786-write refill of two maps: logged map 407 ms, hashed 235, sorted (B-tree) 410; the same keys
        # written again: 230, 134, 241. Their order is no order: keys() sorts by revision, as the real bucket lists them
        self._entries: Mapping[str, _Entry] = hashed_map()
        # the stored size of each key's latest message (its value or its deletion marker), and their
        # total: what a bounded bucket counts against ``max_bytes``
        self._sizes: Mapping[str, int] = hashed_map()
        self._stored_bytes = 0
        # the revision of each deleted key's marker: its latest message once its value is gone.
        self._markers: Mapping[str, int] = hashed_map()
        # the bucket-clock time the server removes a marker given a lifetime (``delete``'s
        # ``marker_ttl``), by key; a marker absent here lives as long as the bucket.
        self._marker_expiry: Mapping[str, timedelta] = hashed_map()
        self._revision = 0
        self._date_created = self._now()
        # when what it holds began: as it was made, unless it was emptied since (:meth:`empty_as_it_was`), and then
        # with its next message; None until that one
        self._date_begun: datetime | None = self._date_created
        # set by vanish(): the stream is gone until the next operation recreates it.
        self._vanished = False
        # set by become_unreachable(): every operation raises it until become_reachable().
        self._unreachable_error: Exception | None = None
        # a clock only this bucket reads, moved by advance_clock, so a test can make a per-entry
        # TTL lapse without sleeping.
        self._elapsed = timedelta(0)
        # one queue per open watch_key iterator, keyed by the key it watches.
        self._key_watchers: Mapping[str, tuple[asyncio.Queue[KvKeyUpdate], ...]] = frozen()
        # one (prefix, queue) per open watch_prefix iterator; a None in a queue asks it to catch up, an exception
        # fails it
        self._prefix_watchers: tuple[tuple[str, asyncio.Queue[KvKeyUpdate | Exception | None]], ...] = ()
        # set by lose_watch_pushes(): changes are not pushed to prefix watches until they catch up
        self._pushes_lost = False
        # set by lose_connection(), cleared by reconnected(); the future the next reconnect resolves, as the real
        # client's ReconnectSignal hands it out
        self._connection_lost = False
        self._next_reconnect: asyncio.Future[None] | None = None

    @property
    def granted_key_scope(self) -> str | None:
        """the owner scope this bucket's grant covers; ``None`` when it grants every key.

        :return: the scope, or ``None``
        :rtype: str | None
        """
        return self._granted_key_scope

    @property
    def refused_keys(self) -> tuple[str, ...]:
        """every key or prefix the grant refused (:attr:`granted_key_scope`), in order, for a test asserting that
        nothing was refused even where the code under test contains the error.

        :return: the refused keys and prefixes
        :rtype: tuple[str, ...]
        """
        return self._refused_keys

    def _granted(self, operation: str, key: str) -> None:
        """refuse ``key`` when the bucket's grant does not cover it, as the broker refuses it.

        :param operation: the operation, for the error
        :ptype operation: str
        :param key: the key, or the prefix of a listing or watch
        :ptype key: str
        :return: None
        :rtype: None
        :raises KvError: when :attr:`granted_key_scope` is set and ``key`` does not start with ``<scope>.``: the
            error the real call raises once its unanswered request runs out its deadline (no server error code)
        """
        scope = self._granted_key_scope
        if scope is None or key.startswith(f"{scope}."):
            return
        self._refused_keys = (*self._refused_keys, key)
        raise KvError(
            f"KV {operation} failed: bucket={self._bucket_name} key={key}: no answer before the deadline; this "
            f"connection's grant covers only {scope}.> (a NATS permissions violation is never answered)"
        )

    async def _arrive(self) -> None:
        """what every operation does first: yield to the loop, fail if unreachable, heal if vanished.

        The yield is so ``gather()`` genuinely interleaves. An unreachable bucket raises before it
        touches any state, so nothing lands and nothing heals while it is down. The heal mirrors
        the real wrapper, which recreates a vanished stream on the next operation through a handle
        that may create it, so the recreated bucket's creation time is the moment of that
        operation. A bind-only handle may not: the real one re-binds, finds nothing, and raises
        once its wait for the declarer is spent, leaving the bucket absent.

        :return: None
        :rtype: None
        :raises Exception: the error :meth:`become_unreachable` was given, while it is set
        :raises KvBucketNotFoundError: the bucket has vanished and this handle is bind-only
        """
        await _YieldOnce()
        if self._unreachable_error is not None:
            raise self._unreachable_error
        if self._vanished and not self._may_create:
            raise KvBucketNotFoundError(
                f"KV bucket {self._bucket_name!r} does not exist, and this handle only binds it: its "
                f"declarer must create it again",
                bucket=self._bucket_name,
            )
        if self._vanished:
            self._vanished = False
            self._date_created = self._date_begun = self._now()
            self._revision = 0
            self._markers = hashed_map()
            self._marker_expiry = hashed_map()

    def advance_clock(self, delta: timedelta) -> None:
        """move this bucket's clock forward, lapsing any per-entry TTL it passes.

        :param delta: how far to move the clock; must not be negative
        :ptype delta: timedelta
        :return: None
        :rtype: None
        :raises ValueError: when ``delta`` is negative
        """
        if delta < timedelta(0):
            raise ValueError("FakeKvBucket.advance_clock cannot move the clock backwards")
        self._elapsed += delta
        if self._marker_ttl is not None:
            # the server removes a lapsed entry when its TTL runs out, not when it is next read, and with limit
            # markers on it tells the key's watchers then: every lapsed entry goes now
            for key in tuple(self._entries):
                self._live(key)

    def _live(self, key: str) -> _Entry | None:
        """the entry under ``key``, or ``None`` once its per-entry TTL has lapsed.

        :param key: key to look up
        :ptype key: str
        :return: the live entry, or ``None``
        :rtype: _Entry | None
        """
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at is not None and self._elapsed >= entry.expires_at:
            # the server removes a lapsed entry's message, leaving no marker behind -- unless the stream has limit
            # markers, when it places a MaxAge marker in its place (ADR-43)
            self._entries = without_entry(self._entries, key)
            self._forget_size(key)
            self._mark_aged(key, entry.expires_at)
            entry = None
        return entry

    def _mark_aged(self, key: str, lapsed_at: timedelta) -> None:
        """the ``MaxAge`` marker the server places when ``key``'s entry went by age, on a stream with limit markers,
        and its watchers told; nothing on one without. The server places it whatever the bound (it replaces the
        entry), and it lives the stream's marker lifetime from the moment the entry lapsed.

        :param key: the key whose entry lapsed
        :ptype key: str
        :param lapsed_at: the bucket-clock time it lapsed
        :ptype lapsed_at: timedelta
        :return: None
        :rtype: None
        """
        if self._marker_ttl is None:
            return
        self._revision += 1
        self._date_begun = self._date_begun or self._now()
        size = len(f"$KV.{self._bucket_name}.{key}") + len(_MAX_AGE_MARKER_HEADERS) + _STORED_MESSAGE_OVERHEAD
        self._stored_bytes += size
        self._sizes = with_entry(self._sizes, key, size)
        self._markers = with_entry(self._markers, key, self._revision)
        self._marker_expiry = with_entry(self._marker_expiry, key, lapsed_at + self._marker_ttl)
        self._notify(KvKeyUpdate(key=key, value=None, revision=self._revision))

    def _latest_revision(self, key: str) -> int:
        """the revision of the key's latest message: its live value, its deletion marker, or 0.

        :param key: key to look up
        :ptype key: str
        :return: the revision an expected-last-subject-sequence write must name
        :rtype: int
        """
        entry = self._live(key)
        if entry is not None:
            return entry.revision
        marker = self._marker(key)
        return marker if marker is not None else 0

    def _write(self, key: str, value: bytes, ttl: timedelta | None) -> int:
        """append one message for ``key`` and return its revision.

        :param key: key to write
        :ptype key: str
        :param value: bytes payload
        :ptype value: bytes
        :param ttl: per-entry lifetime, or ``None``
        :ptype ttl: timedelta | None
        :return: the new revision
        :rtype: int
        """
        expires_at = self._expiry(ttl)
        self._store_size(key, len(value))
        self._revision += 1
        self._date_begun = self._date_begun or self._now()
        self._entries = with_entry(
            self._entries, key, _Entry(value=value, revision=self._revision, expires_at=expires_at)
        )
        self._markers = without_entry(self._markers, key)
        self._marker_expiry = without_entry(self._marker_expiry, key)
        self._notify(KvKeyUpdate(key=key, value=value, revision=self._revision))
        return self._revision

    def _mark_deleted(self, key: str, ttl: timedelta | None = None) -> None:
        """append the deletion marker a real delete publishes, the key's latest message from now on.

        :param key: the deleted key
        :ptype key: str
        :param ttl: the marker's lifetime on this bucket's clock, after which it is removed and the
            key holds nothing; ``None`` keeps it as long as the bucket
        :ptype ttl: timedelta | None
        :return: None
        :rtype: None
        :raises KvError: when the marker would bring a bounded bucket to its bound
        :raises ValueError: when ``ttl`` is under one second, as the real wrapper refuses
        """
        expires_at = self._expiry(ttl)
        self._store_size(key, len(_DELETE_MARKER_HEADERS))
        self._revision += 1
        self._date_begun = self._date_begun or self._now()
        self._markers = with_entry(self._markers, key, self._revision)
        if expires_at is None:
            self._marker_expiry = without_entry(self._marker_expiry, key)
        else:
            self._marker_expiry = with_entry(self._marker_expiry, key, expires_at)
        self._notify(KvKeyUpdate(key=key, value=None, revision=self._revision))

    def _store_size(self, key: str, payload: int) -> None:
        """admit one new message for ``key`` against the bound, then count it in place of the old one.

        :param key: the key the message is written under
        :ptype key: str
        :param payload: the message's header and value bytes
        :ptype payload: int
        :return: None
        :rtype: None
        :raises KvError: when the message would bring the bucket to its bound and does not replace a
            message of the key no smaller than itself -- the server's ``maximum bytes exceeded``
        """
        size = len(f"$KV.{self._bucket_name}.{key}") + payload + _STORED_MESSAGE_OVERHEAD
        bound = self._max_bytes
        if bound is not None and bound > 0:
            for held in list(self._entries):
                # the server removes an expired message on its own, so a lapsed entry frees its
                # room whether or not its key is read again
                self._live(held)
            for marked in list(self._marker_expiry):
                self._marker(marked)
        old = self._sizes.get(key)
        if bound is not None and bound > 0 and self._stored_bytes + size >= bound and (old is None or old < size):
            raise KvError(
                f"KV write refused: bucket={self._bucket_name} key={key}: maximum bytes exceeded "
                f"({self._stored_bytes} held, {size} more, bound {bound})"
            )
        self._stored_bytes += size - (old or 0)
        self._sizes = with_entry(self._sizes, key, size)

    def _forget_size(self, key: str) -> None:
        """stop counting ``key``'s message, which the server no longer holds.

        :param key: the key whose message is gone
        :ptype key: str
        :return: None
        :rtype: None
        """
        self._stored_bytes -= self._sizes.get(key, 0)
        self._sizes = without_entry(self._sizes, key)

    def _marker(self, key: str) -> int | None:
        """the revision of ``key``'s deletion marker, or ``None`` once it has none or it lapsed.

        :param key: key to look up
        :ptype key: str
        :return: the marker's revision, or ``None``
        :rtype: int | None
        """
        expires_at = self._marker_expiry.get(key)
        if expires_at is not None and self._elapsed >= expires_at:
            # the server removes a lapsed marker as it does a lapsed entry, leaving the key nothing
            self._marker_expiry = without_entry(self._marker_expiry, key)
            self._markers = without_entry(self._markers, key)
            self._forget_size(key)
        return self._markers.get(key)

    @property
    def stored_messages(self) -> int:
        """how many messages the bucket holds: each key's latest, live value or deletion marker.

        :return: the count, after removing every lapsed entry and marker
        :rtype: int
        """
        for key in list(self._entries):
            self._live(key)
        for key in list(self._marker_expiry):
            self._marker(key)
        return len(self._entries) + len(self._markers)

    @property
    def stored_bytes(self) -> int:
        """the bytes the bucket holds, as a bounded bucket counts them (see the module docstring).

        :return: the total, after removing every lapsed entry and marker
        :rtype: int
        """
        _ = self.stored_messages
        return self._stored_bytes

    def _notify(self, update: KvKeyUpdate) -> None:
        """hand one new message to every open watch of its key.

        :param update: the message just appended
        :ptype update: KvKeyUpdate
        :return: None
        :rtype: None
        """
        for queue in self._key_watchers.get(update.key, ()):
            queue.put_nowait(update)
        if self._pushes_lost:
            # a short disconnect: the server counts a push to an unacknowledging consumer delivered, and this one
            # never arrives; the prefix watch learns of it at the catch-up a reconnect forces
            return
        for prefix, prefix_queue in self._prefix_watchers:
            if update.key.startswith(prefix):
                prefix_queue.put_nowait(update)

    def _latest_message(self, key: str) -> KvKeyUpdate | None:
        """the key's latest message as a watch first delivers it, or ``None`` when it has none.

        :param key: key to look up
        :ptype key: str
        :return: the live value, the deletion marker, or ``None``
        :rtype: KvKeyUpdate | None
        """
        entry = self._live(key)
        marker = self._marker(key)
        latest: KvKeyUpdate | None = None
        if entry is not None:
            latest = KvKeyUpdate(key=key, value=entry.value, revision=entry.revision)
        elif marker is not None:
            latest = KvKeyUpdate(key=key, value=None, revision=marker)
        return latest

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
        """the key's latest message, then every later write or delete of it, until iteration stops.

        Mirrors :meth:`threetears.nats.NatsKvBucket.watch_key`: a delete arrives with
        ``value=None``, and a key with no message yields nothing until one is written. There is no
        consumer to lose in memory, so ``heartbeat`` and ``retry`` are accepted and unused.

        :param key: the key to watch; one literal key, never a wildcard
        :ptype key: str
        :param heartbeat: accepted for signature parity; unused
        :ptype heartbeat: timedelta
        :param retry: accepted for signature parity; unused
        :ptype retry: timedelta
        :param on_open: called once the watch is registered
        :ptype on_open: Callable[[], None] | None
        :param on_gone: called once it is not any more
        :ptype on_gone: Callable[[], None] | None
        :return: the key's messages, in order
        :rtype: AsyncGenerator[KvKeyUpdate]
        :raises ValueError: when ``key`` is empty or not literal, as the real watch refuses it
        """
        del heartbeat, retry, token_wildcards
        if not key or any(char in "*> \t\r\n" for char in key):
            raise ValueError(f"watch_key needs one literal key, got {key!r}")
        await self._arrive()
        self._granted("watch_key", key)
        queue: asyncio.Queue[KvKeyUpdate] = asyncio.Queue()
        # registered and read with no await between, so no write can fall between the two.
        self._key_watchers = with_entry(self._key_watchers, key, (*self._key_watchers.get(key, ()), queue))
        try:
            if on_open is not None:
                on_open()
            latest = self._latest_message(key)
            if latest is not None:
                yield latest
            while True:
                yield await queue.get()
        finally:
            watchers = tuple(held for held in self._key_watchers.get(key, ()) if held is not queue)
            if watchers:
                self._key_watchers = with_entry(self._key_watchers, key, watchers)
            else:
                self._key_watchers = without_entry(self._key_watchers, key)

    @property
    def watched_prefixes(self) -> tuple[str, ...]:
        """the prefix of every :meth:`watch_prefix` open now, one per watch, so a test can count the watches a
        follower keeps.

        :return: the prefixes, in the order the watches opened
        :rtype: tuple[str, ...]
        """
        return tuple(prefix for prefix, _queue in self._prefix_watchers)

    async def watch_prefix(
        self,
        *,
        prefix: str,
        heartbeat: timedelta = DEFAULT_KEY_WATCH_HEARTBEAT,
        retry: timedelta = DEFAULT_KEY_WATCH_RETRY,
    ) -> AsyncGenerator[KvKeyUpdate | None]:
        """every key under ``prefix`` as it stands, ``None`` once caught up, then every later change, until iteration
        stops.

        Mirrors :meth:`threetears.nats.NatsKvBucket.watch_prefix`: each live key's latest value first, then ``None``;
        a value is yielded once per revision and value; a removal (a delete, a purge, a ``MaxAge`` marker) only of a
        key it yielded. Pushes lost to a short disconnect (:meth:`lose_watch_pushes`) are made good at the catch-up a
        reconnect forces (:meth:`catch_up_watches`): each changed key yielded, each vanished one yielded as deleted,
        then ``None`` again. ``heartbeat`` and ``retry`` are accepted and unused: there is no consumer to lose.

        :param prefix: ``""`` or a literal prefix ending in ``.``
        :ptype prefix: str
        :param heartbeat: accepted for signature parity; unused
        :ptype heartbeat: timedelta
        :param retry: accepted for signature parity; unused
        :ptype retry: timedelta
        :return: each key's updates, and ``None`` each time the watch has caught up with the prefix
        :rtype: AsyncGenerator[KvKeyUpdate | None]
        :raises ValueError: when ``prefix`` carries a wildcard or whitespace, or does not end on a token boundary, as
            the real watch refuses it
        """
        del heartbeat, retry
        if any(char in _PREFIX_WATCH_FORBIDDEN for char in prefix) or (prefix and not prefix.endswith(".")):
            raise ValueError(f"watch_prefix needs '' or a literal prefix ending in '.', got {prefix!r}")
        await self._arrive()
        self._granted("watch_prefix", prefix)
        queue: asyncio.Queue[KvKeyUpdate | Exception | None] = asyncio.Queue()
        watcher = (prefix, queue)
        # registered and read with no await between, so no write can fall between the two
        self._prefix_watchers = (*self._prefix_watchers, watcher)
        known: dict[str, tuple[int, bytes]] = {}
        try:
            for update in self._caught_up(prefix, known):
                yield update
            while True:
                pushed = await queue.get()
                if isinstance(pushed, Exception):
                    raise pushed
                if pushed is None:
                    for update in self._caught_up(prefix, known):
                        yield update
                elif pushed.deleted:
                    if known.pop(pushed.key, None) is not None:
                        yield pushed
                elif pushed.value is not None and known.get(pushed.key) != (pushed.revision, pushed.value):
                    known[pushed.key] = (pushed.revision, pushed.value)
                    yield pushed
        finally:
            self._prefix_watchers = tuple(held for held in self._prefix_watchers if held is not watcher)

    def _caught_up(self, prefix: str, known: dict[str, tuple[int, bytes]]) -> list[KvKeyUpdate | None]:
        """what a prefix watch yields as its consumer delivers every key's latest: each live key not yielded at its
        revision and value, each yielded key no longer live as deleted, then ``None``. ``known`` is brought up to
        date. Taken whole, with no await, so it is one moment's state.

        :param prefix: the watch's prefix
        :ptype prefix: str
        :param known: each yielded key's revision and value
        :ptype known: dict[str, tuple[int, bytes]]
        :return: the updates, ``None`` last
        :rtype: list[KvKeyUpdate | None]
        """
        updates: list[KvKeyUpdate | None] = []
        live: set[str] = set()
        for key in tuple(self._entries):
            entry = self._live(key)
            if entry is None or not key.startswith(prefix):
                continue
            live.add(key)
            if known.get(key) != (entry.revision, entry.value):
                known[key] = (entry.revision, entry.value)
                updates.append(KvKeyUpdate(key=key, value=entry.value, revision=entry.revision))
        for key in sorted(set(known) - live):
            del known[key]
            updates.append(KvKeyUpdate(key=key, value=None, revision=0))
        updates.append(None)
        return updates

    def lose_watch_pushes(self) -> None:
        """from now on, changes are not pushed to this bucket's prefix watches, as a short disconnect loses the pushes
        the server sent an unacknowledging consumer, until :meth:`catch_up_watches` (or
        :meth:`FakeNatsClient.reconnect`) makes them catch up. Writes land as ever.

        :return: None
        :rtype: None
        """
        self._pushes_lost = True

    def lose_connection(self) -> None:
        """the client's connection is lost (:meth:`FakeNatsClient.disconnect`): every open prefix watch fails with a
        :class:`threetears.nats.KvError`, :attr:`connection_lost` answers ``True`` and pushes are lost until
        :meth:`reconnected`. Writes land as ever (another process's connection lives).

        :return: None
        :rtype: None
        """
        self._connection_lost = True
        self._pushes_lost = True
        for prefix, queue in self._prefix_watchers:
            queue.put_nowait(KvError(f"watch of {prefix!r} on {self._bucket_name}: the connection was lost"))

    def reconnected(self) -> None:
        """the client's connection is back (:meth:`FakeNatsClient.reconnect`): every prefix watch catches up
        (:meth:`catch_up_watches`), then the future :meth:`next_reconnect` handed out resolves.

        :return: None
        :rtype: None
        """
        self._connection_lost = False
        self.catch_up_watches()
        pending, self._next_reconnect = self._next_reconnect, None
        if pending is not None and not pending.done():
            pending.set_result(None)

    def fail_watches(self, error: Exception) -> None:
        """every open prefix watch fails with ``error`` while the connection lives: a refusal, never a lost
        connection.

        :param error: what each watch raises
        :ptype error: Exception
        :return: None
        :rtype: None
        """
        for _prefix, queue in self._prefix_watchers:
            queue.put_nowait(error)

    def next_reconnect(self) -> asyncio.Future[None]:
        """the future the client's next reconnect resolves, as :meth:`threetears.nats.NatsKvBucket.next_reconnect`
        hands it out: every caller before it gets the same one.

        :return: the future
        :rtype: asyncio.Future[None]
        """
        pending = self._next_reconnect
        if pending is None or pending.done():
            pending = asyncio.get_running_loop().create_future()
            self._next_reconnect = pending
        return pending

    @property
    def connection_lost(self) -> bool:
        """whether the client's connection is down and reconnecting (:meth:`lose_connection`).

        :return: ``True`` while a reconnect is awaited
        :rtype: bool
        """
        return self._connection_lost

    def catch_up_watches(self) -> None:
        """every prefix watch catches up, as one does when a reconnect replaces its consumer: each key changed or gone
        since it last saw it is yielded, then ``None``; pushes are delivered again.

        :return: None
        :rtype: None
        """
        self._pushes_lost = False
        for _prefix, queue in self._prefix_watchers:
            queue.put_nowait(None)

    @property
    def subject_delete_marker_ttl(self) -> timedelta | None:
        """the lifetime of the server's limit markers on this bucket; ``None`` when it places none.

        :return: the marker lifetime
        :rtype: timedelta | None
        """
        return self._marker_ttl

    async def limit_marker_ttl(self) -> timedelta | None:
        """the lifetime of the server's limit markers on this bucket, as the server would report it now
        (:meth:`threetears.nats.NatsKvBucket.limit_marker_ttl`); ``None`` when it places none.

        :return: the marker lifetime, or ``None``
        :rtype: timedelta | None
        """
        await self._arrive()
        return self._marker_ttl

    def _expiry(self, ttl: timedelta | None) -> timedelta | None:
        """the bucket-clock removal time for an entry written now with ``ttl``.

        :param ttl: the per-entry lifetime, or ``None``
        :ptype ttl: timedelta | None
        :return: the removal time, or ``None``
        :rtype: timedelta | None
        :raises ValueError: when ``ttl`` is under one second, as the real wrapper refuses
        """
        if ttl is None:
            return None
        if ttl < timedelta(seconds=1):
            raise ValueError(f"a per-entry KV TTL must be at least one second, got {ttl}")
        return self._elapsed + ttl

    async def date_created(self) -> datetime:
        """when this bucket was created, or last wiped.

        :return: timezone-aware UTC creation time
        :rtype: datetime
        """
        await self._arrive()
        return self._date_created

    async def date_begun(self) -> datetime:
        """since when this bucket has held what was written to it: :meth:`date_created`, unless it was emptied since
        (:meth:`empty_as_it_was`); then the time of its first message after that, and now while there is none.

        :return: timezone-aware UTC time
        :rtype: datetime
        """
        await self._arrive()
        return self._date_begun or self._now()

    def keys(self) -> tuple[str, ...]:
        """every live key in the bucket, for a test asserting on what was stored.

        Public because the alternative is reaching into the fake's entries, which the underscore
        contract forbids across classes and which every consumer was otherwise doing.

        :return: the live keys, in stream order: by the revision of each key's latest message, as the real bucket
            lists them (a key written again moves to the end)
        :rtype: tuple[str, ...]
        """
        live = {key: entry.revision for key in tuple(self._entries) if (entry := self._live(key)) is not None}
        return tuple(sorted(live, key=live.__getitem__))

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        """every live key starting with ``prefix``, as :meth:`threetears.nats.kv.NatsKvBucket.list_keys`.

        :param prefix: keep keys starting with this; ``""`` lists every key
        :ptype prefix: str
        :return: the live keys, in stream order (see :meth:`keys`)
        :rtype: list[str]
        :raises ValueError: when ``prefix`` carries a wildcard or whitespace, as the real one does
        """
        if any(char in prefix for char in ("*", ">", " ", "\t", "\r", "\n")):
            raise ValueError(f"list_keys needs a literal prefix, got {prefix!r}")
        await self._arrive()
        self._granted("list_keys", prefix)
        return [key for key in self.keys() if key.startswith(prefix)]

    def wipe(self, *, date_created: datetime | None = None) -> None:
        """empty the bucket, give it a new creation time and restart its revisions, as a broker restart does.

        Every handle a test holds keeps working afterwards and silently sees the empty
        bucket -- the same property the real wrapper has, and the one a wipe-detecting
        caller exists to handle.

        :param date_created: the new creation time; ``None`` uses now. Must be timezone-aware.
        :ptype date_created: datetime | None
        :return: None
        :rtype: None
        :raises ValueError: when ``date_created`` is timezone-naive
        """
        if date_created is not None and date_created.tzinfo is None:
            raise ValueError("FakeKvBucket.wipe requires a timezone-aware date_created")
        self._entries = hashed_map()
        self._markers = hashed_map()
        self._marker_expiry = hashed_map()
        self._sizes = hashed_map()
        self._stored_bytes = 0
        self._date_created = date_created if date_created is not None else self._now()
        self._date_begun = self._date_created
        self._vanished = False
        # the revision is the stream sequence, and a recreated stream starts it again.
        self._revision = 0

    def empty_as_it_was(self) -> None:
        """empty the bucket and restart its revisions under the creation time it has, as a memory bucket is once every
        server of its cluster restarted with its disk kept: only :meth:`date_begun` tells.

        :return: None
        :rtype: None
        """
        self.wipe(date_created=self._date_created)
        self._date_begun = None

    def vanish(self) -> None:
        """lose the bucket the way a broker restart does, leaving it absent until next used.

        Where :meth:`wipe` models a bucket some other caller already recreated, this models the
        moment in between: the entries are gone, and the next operation through a handle that
        may create (:attr:`may_create`) recreates the bucket, taking that operation's moment as its
        creation time. That is what the real wrapper's self-heal does, and it is the difference
        between recreating a bucket when the broker comes back and recreating it whenever someone
        next happens to use it. Through a bind-only handle the operation raises
        :class:`threetears.nats.KvBucketNotFoundError` instead, until a declaration puts the bucket
        back, as the real bind-only handle does once its wait for the declarer is spent.

        :return: None
        :rtype: None
        """
        self._entries = hashed_map()
        self._markers = hashed_map()
        self._marker_expiry = hashed_map()
        self._sizes = hashed_map()
        self._stored_bytes = 0
        self._vanished = True

    @property
    def may_create(self) -> bool:
        """whether operations through this handle recreate the bucket once it has vanished.

        :return: ``True`` for a handle opened as the real ``create_if_missing=True`` one is
        :rtype: bool
        """
        return self._may_create

    def set_may_create(self, may_create: bool) -> None:
        """record how the client's one handle on this bucket is now opened.

        The real client caches one handle per bucket, and a declaration replaces it with one opened
        the way the declaration asked -- ``create_if_missing=True`` heals a vanished bucket, a bind
        does not. :class:`FakeNatsClient` calls this as its declarations do the same.

        :param may_create: ``True`` when the handle may recreate the bucket
        :ptype may_create: bool
        :return: None
        :rtype: None
        """
        self._may_create = may_create

    @property
    def is_vanished(self) -> bool:
        """whether the bucket is absent, lost to :meth:`vanish` and not yet recreated by an operation.

        :return: ``True`` while the bucket does not exist on the broker
        :rtype: bool
        """
        return self._vanished

    def reconcile(
        self,
        *,
        ttl: timedelta | None,
        direct: bool,
        storage: str | None = None,
        max_bytes: int | None = None,
        subject_delete_marker_ttl: timedelta | None = None,
    ) -> None:
        """take a declaration's reconciled fields, as a real declaration does.

        Entries are kept, except across a change of storage: JetStream cannot change a live stream's
        storage, so a declaration that owns its bucket deletes the stream and creates it again, empty.

        :param ttl: the declared bucket TTL; ``None`` means no expiry
        :ptype ttl: timedelta | None
        :param direct: the declared ``allow_direct`` value
        :ptype direct: bool
        :param storage: the declared storage, ``"memory"`` or ``"file"``; ``None`` keeps the live one
        :ptype storage: str | None
        :param max_bytes: the declared bound; ``None`` keeps the live one, as a declaration naming no
            bound asks nothing of it. entries already held past a lowered bound are kept, as the
            server keeps them, and only later writes are refused
        :ptype max_bytes: int | None
        :param subject_delete_marker_ttl: the declared limit markers' lifetime; ``None`` keeps the live one, as the
            real declaration never turns them off (enable-only)
        :ptype subject_delete_marker_ttl: timedelta | None
        :return: None
        :rtype: None
        :raises ValueError: when ``subject_delete_marker_ttl`` is under one second
        """
        _check_marker_ttl(self._bucket_name, subject_delete_marker_ttl)
        if subject_delete_marker_ttl is not None:
            self._marker_ttl = subject_delete_marker_ttl
        self._ttl = ttl
        self._direct = direct
        if max_bytes is not None:
            self._max_bytes = max_bytes
        if storage is not None and storage != self._storage:
            self.wipe()
            self._storage = storage

    def become_unreachable(self, error: Exception) -> None:
        """make every operation raise ``error`` until :meth:`become_reachable`, as a lost broker does.

        Unlike :meth:`vanish`, nothing is lost: the bucket cannot be reached, so no write lands
        and no read answers, and when it is reachable again its entries and revisions are exactly
        as they were. This is the outage a coordination primitive must ride out -- a lease that
        gives up a claim over one failed renewal, or keeps one past its TTL because its renewals
        keep failing, is wrong in opposite directions, and only a bucket that fails on demand
        lets a test hold either.

        :param error: what each operation raises, as the real client would: a
            ``ConnectionError``, ``TimeoutError`` or the client's own error type
        :ptype error: Exception
        :return: None
        :rtype: None
        """
        self._unreachable_error = error

    def become_reachable(self) -> None:
        """end :meth:`become_unreachable`: operations reach the bucket again, its state intact.

        :return: None
        :rtype: None
        """
        self._unreachable_error = None

    @property
    def unreachable_error(self) -> Exception | None:
        """the error every operation raises while the bucket is unreachable; ``None`` when reachable.

        :return: the error, or ``None``
        :rtype: Exception | None
        """
        return self._unreachable_error

    @property
    def ttl(self) -> timedelta | None:
        """the TTL this bucket was opened with; ``None`` means no expiry.

        :return: the bucket TTL
        :rtype: timedelta | None
        """
        return self._ttl

    @property
    def max_bytes(self) -> int | None:
        """the bound this bucket refuses writes at; ``None`` for none.

        :return: the bound as declared
        :rtype: int | None
        """
        return self._max_bytes

    @property
    def storage(self) -> str:
        """the backing this bucket was opened with (``memory`` or ``file``).

        :return: storage name as the caller asked for it
        :rtype: str
        """
        return self._storage

    @property
    def direct(self) -> bool | None:
        """whether this bucket was opened with direct gets; ``None`` means the caller left the default.

        :return: the ``direct`` flag as the caller asked for it
        :rtype: bool | None
        """
        return self._direct

    @property
    def name(self) -> str:
        """fully-qualified bucket name.

        :return: bucket name
        :rtype: str
        """
        return self._bucket_name

    async def create(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int | None:
        """create-if-absent. returns new revision or ``None`` on conflict.

        :param key: key to insert
        :ptype key: str
        :param value: bytes payload
        :ptype value: bytes
        :param ttl: per-entry lifetime on this bucket's clock (see :meth:`advance_clock`), or ``None``
        :ptype ttl: timedelta | None
        :return: new revision number, or ``None`` if key already exists
        :rtype: int | None
        """
        await self._arrive()
        self._granted("create", key)
        if self._live(key) is not None:
            return None
        return self._write(key, value, ttl)

    async def get(self, *, key: str) -> bytes | None:
        """get value bytes for key. returns ``None`` on miss.

        :param key: key to read
        :ptype key: str
        :return: stored bytes or ``None``
        :rtype: bytes | None
        """
        await self._arrive()
        self._granted("get", key)
        entry = self._live(key)
        if entry is None:
            return None
        return entry.value

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        """get value + revision tuple. returns ``None`` on miss.

        :param key: key to read
        :ptype key: str
        :return: ``(value, revision)`` tuple or ``None``
        :rtype: tuple[bytes, int] | None
        """
        await self._arrive()
        self._granted("get_entry", key)
        entry = self._live(key)
        if entry is None:
            return None
        return (entry.value, entry.revision)

    async def get_latest(self, *, key: str) -> tuple[bytes | None, int]:
        """the key's latest message: its value, and its revision even when it is a deletion.

        :param key: key to read
        :ptype key: str
        :return: ``(value, revision)`` for a live value, ``(None, marker revision)`` for a deleted
            key, ``(None, 0)`` for a key with no message
        :rtype: tuple[bytes | None, int]
        """
        await self._arrive()
        self._granted("get_latest", key)
        entry = self._live(key)
        if entry is None:
            marker = self._marker(key)
            return (None, marker if marker is not None else 0)
        return (entry.value, entry.revision)

    async def get_latest_many(
        self, *, keys: Sequence[str], batched: bool = False
    ) -> dict[str, tuple[bytes | None, int]]:
        """:meth:`get_latest` of many keys, as :meth:`threetears.nats.kv.NatsKvBucket.get_latest_many` answers them.

        :param keys: the keys to read
        :ptype keys: Sequence[str]
        :param batched: whether the real one would batch; the answers are the same either way
        :ptype batched: bool
        :return: each key -> ``(value, revision)``
        :rtype: dict[str, tuple[bytes | None, int]]
        """
        del batched
        return {key: await self.get_latest(key=key) for key in dict.fromkeys(keys)}

    async def update(self, *, key: str, value: bytes, revision: int, ttl: timedelta | None = None) -> int | None:
        """CAS update. returns new revision or ``None`` on mismatch.

        :param key: key to update
        :ptype key: str
        :param value: new bytes payload
        :ptype value: bytes
        :param revision: expected current revision
        :ptype revision: int
        :param ttl: per-entry lifetime for the new entry on this bucket's clock, or ``None``
        :ptype ttl: timedelta | None
        :return: new revision, or ``None`` when the key's latest message is not at ``revision``
        :rtype: int | None
        """
        await self._arrive()
        self._granted("update", key)
        if self._latest_revision(key) != revision:
            return None
        return self._write(key, value, ttl)

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: timedelta | None = None) -> bool:
        """delete a key, optionally guarded by a CAS revision.

        :param key: key to remove
        :ptype key: str
        :param revision: expected current revision; ``None`` skips CAS
        :ptype revision: int | None
        :param marker_ttl: the marker's lifetime on this bucket's clock (see :meth:`advance_clock`),
            after which it is removed and the key holds nothing, as the real wrapper's lapsing purge
            marker is; ``None`` keeps it as long as the bucket
        :ptype marker_ttl: timedelta | None
        :return: ``True`` on success; ``False`` on CAS mismatch, INCLUDING when the key is
            already gone. an unguarded delete of an absent key is still ``True`` (idempotent).
        :rtype: bool
        """
        await self._arrive()
        self._granted("delete", key)
        entry = self._live(key)
        if entry is None:
            # A revision-guarded delete of a key that is no longer there LOST the race -- it
            # cannot have been the caller whose revision matched. Returning True here made
            # every concurrent redemption look like a winner, which is how a non-atomic claim
            # passed a concurrency test. An unguarded one still publishes a marker, as the real
            # server does: a delete is a message whether or not the key held anything.
            if revision is None:
                self._mark_deleted(key, marker_ttl)
            return revision is None
        if revision is not None and entry.revision != revision:
            return False
        # a real delete publishes a marker, which is the key's latest message from now on. marked
        # first: a bounded bucket may refuse the marker, and then the value stays.
        self._mark_deleted(key, marker_ttl)
        self._entries = without_entry(self._entries, key)
        return True

    async def put(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int:
        """unconditional write. returns new revision.

        :param key: key to write
        :ptype key: str
        :param value: bytes payload
        :ptype value: bytes
        :param ttl: a per-entry lifetime, honoured against this bucket's own clock (see
            :meth:`advance_clock`) exactly as :meth:`create` and :meth:`update` honour theirs
        :ptype ttl: timedelta | None
        :return: new revision number
        :rtype: int
        """
        await self._arrive()
        self._granted("put", key)
        return self._write(key, value, ttl)


def _check_marker_ttl(bucket: str, marker_ttl: timedelta | None) -> None:
    """refuse a limit markers' lifetime under one second, as the real declaration does.

    :param bucket: the bucket's name, for the message
    :ptype bucket: str
    :param marker_ttl: the lifetime, or ``None``
    :ptype marker_ttl: timedelta | None
    :return: None
    :rtype: None
    :raises ValueError: when it is under one second
    """
    if marker_ttl is not None and marker_ttl < timedelta(seconds=1):
        raise ValueError(
            f"KV bucket {bucket!r}: subject_delete_marker_ttl must be at least one second (the server's minimum), "
            f"got {marker_ttl}; pass None to leave limit markers off"
        )


def _subject_matches(pattern: str, key: str) -> bool:
    """whether ``key`` matches the subject filter ``pattern``, as the broker matches: ``*`` one token, ``>`` the rest.

    :param pattern: the filter, or a literal key
    :ptype pattern: str
    :param key: the key
    :ptype key: str
    :return: whether it matches
    :rtype: bool
    """
    wanted, given = pattern.split("."), key.split(".")
    for index, token in enumerate(wanted):
        if token == ">":
            return len(given) > index
        if index >= len(given) or (token != "*" and token != given[index]):
            return False
    return len(given) == len(wanted)


#: from this many records held, :meth:`FakeChangeLog.records_after` matches them on a thread taking turns with the
#: caller's loop (:func:`_records_matched`), never in the caller's turn. Why (test_changes_off_loop, 2026-12-16): the
#: server matches a read's records in its own process and the client takes them a message at a time over many turns;
#: this stand-in matched all 4,000 in the caller's one turn, 1.6-3.2 ms of the loop's CPU, and was the longest hold of
#: changes_of and of the walk: 2.0-3.8 ms against the 5 ms bound (12 runs, macOS arm64 at a load of 40 on 10 CPUs),
#: past it on brooks-nas (5.0 and 5.6 ms, CI 2026-12-16). Matched on a thread taking turns: 1.2-1.3 ms, the turns'
#: own floor (the same runs). Below it (about 0.3 ms of matching) the read stays in the turn, as a small log is read
_MATCH_INLINE: Final = 512


def _records_matched(
    held: Sequence[ChangeLogEntry], key: str, seq: int, upto: int, loop: asyncio.AbstractEventLoop | None
) -> list[ChangeLogEntry]:
    """the records of ``held`` under ``key`` (or a filter) after ``seq`` and up to ``upto``, as the server matches
    them; on a thread taking turns with ``loop`` (:data:`_MATCH_INLINE`), or in the caller's turn with ``loop`` None.

    :param held: the log's records as the read found them, in order
    :ptype held: Sequence[ChangeLogEntry]
    :param key: the key or filter
    :ptype key: str
    :param seq: the sequence to read past
    :ptype seq: int
    :param upto: the last sequence wanted
    :ptype upto: int
    :param loop: the caller's event loop, handed the turns; None when run on it
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the records, in order; built here and handed back whole
    :rtype: list[ChangeLogEntry]
    """
    each = held if loop is None else stepped(held, LoopTurns(loop))
    return [entry for entry in each if seq < entry.seq <= upto and _subject_matches(key, entry.key)]


# parity-with: threetears.nats.kv.NatsChangeLog
class FakeChangeLog:
    """in-memory stand-in for :class:`threetears.nats.NatsChangeLog`: one stream, every key's history kept.

    Sequences are the stream's, shared by every key; an append returns the one it took. A log is absent
    until declared, and :meth:`vanish` takes it away as a broker restart on memory storage does.
    """

    def __init__(self, bucket: str) -> None:
        """start absent: a log exists once declared.

        :param bucket: the bucket name
        :ptype bucket: str
        :return: None
        :rtype: None
        """
        self._bucket = bucket
        self._present = False
        #: whether a declare found a record in it and labelled it, and whether it was emptied since
        #: (:meth:`empty_as_it_was`)
        self._labelled = False
        self._emptied = False
        self._incarnation = ""
        self._continues: tuple[str, int | None] | None = None
        self._restoring: str | None = None
        #: the cleanup floor the owner published, and the incarnation it was published for
        self._floor: tuple[str, int] | None = None
        #: how far the log has aged out, as the owner published it, and the incarnation it was published for
        self._aged_through: tuple[str, int] | None = None
        #: whether the log takes kept records (the stream's ``allow_msg_ttl``): never turned off once on
        self._keeps = False
        #: the sequences of the kept records it holds: never dropped by :meth:`age_out`. Replaced whole
        self._kept: frozenset[int] = frozenset()
        #: every key a purge removed records of, in order, with the sequence it removed through
        self.removed: list[tuple[str, int]] = []
        #: the keyed reads of a key's last record (:meth:`last`), and the appends refused for naming a key's last
        #: record wrongly: what a test counts of a writer's chain (plan 2 T7b)
        self.last_reads = 0
        self.key_moved = 0
        self._entries: list[ChangeLogEntry] = []
        self._next_seq = 1
        self._max_bytes: int | None = None
        self._max_age: timedelta | None = None
        #: whether the log permits a superseding append (``allow_rollup_hdrs``); a declared log does not
        self._rollups = False
        #: the one key a log declared with an anchor takes until it is opened to every key; None once open
        self._open_to: str | None = None
        #: a test sets it to fail the opening of a log declared with an anchor, after the anchor is in
        self.refuse_open: Exception | None = None
        self._bytes = 0
        #: both read-only snapshots, replaced whole
        self._seen_ids: Mapping[str, int] = frozen()
        self._watchers: Mapping[str, tuple[asyncio.Queue[KvKeyUpdate | None], ...]] = frozen()
        #: set, and replaced, when every watch loses its consumer (:meth:`lose_consumers`)
        self._consumers_lost = asyncio.Event()
        #: a test clears it to have the server refuse every new consumer, which a watch never raises for
        self.takes_consumers = asyncio.Event()
        self.takes_consumers.set()
        self.unreachable: Exception | None = None
        #: a test sets it to fail appends: called with each msg_id, it returns the error to raise, or None
        self.refuse_append: Callable[[str], Exception | None] | None = None
        #: a test sets it to the broker's advertised ``max_payload``: a record over it is refused before anything is
        #: stored, as the client refuses the publish (``NatsChangeLog.append``); ``None`` refuses none for its size
        self.max_payload: int | None = None
        #: a test sets it to the subject patterns a pod's grant names (``s-x.>``, ``_all.groups.e``): a read of
        #: any other key is refused as the broker refuses a subject the grant does not cover, and a read by sequence
        #: (:meth:`at`, :meth:`next_after`) always, as no pod grant names that body-keyed verb. ``None`` grants all
        self.granted_reads: tuple[str, ...] | None = None
        #: every key or filter read, in order, for a test that asserts what a reader asked for
        self.read_keys: list[str] = []

    @property
    def bucket(self) -> str:
        """the bucket name the log is shaped as.

        :return: the name
        :rtype: str
        """
        return self._bucket

    def _reachable(self) -> None:
        """raise the failure a test set, as an unreachable broker would.

        :return: None
        :rtype: None
        """
        if self.unreachable is not None:
            raise self.unreachable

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

        With ``anchor`` the log is created open only to the anchor's key, the anchor appended, then the log opened to
        every key, as the real log does; a live log still open only to that key is finished the same way.

        A log emptied under its old settings is begun again under another incarnation, keeping what was appended since.

        :param max_age: how long a record is kept; recorded
        :ptype max_age: timedelta
        :param max_bytes: the most it holds; enforced
        :ptype max_bytes: int
        :param replicas: ignored by the fake
        :ptype replicas: int | None
        :param incarnation: the incarnation to create it under; ``None`` mints one
        :ptype incarnation: str | None
        :param first_seq: the first sequence it assigns; ``None`` starts at one
        :ptype first_seq: int | None
        :param continues: for a restore, the lost log's incarnation and the sequence its notes cover it from
        :ptype continues: tuple[str, int | None] | None
        :param restoring: for a restore not yet finished, the lost log's incarnation
        :ptype restoring: str | None
        :param anchor: the log's first record, ``(key, value)``; ``None`` opens it to every key at once
        :ptype anchor: tuple[str, bytes] | None
        :return: what it holds
        :rtype: ChangeLogState
        """
        self._reachable()
        if self._emptied:
            self._open_to = None if anchor is None else anchor[0]
            self._continues = continues
            self._restoring = restoring
            self._incarnation = incarnation or f"{self._incarnation}-again"
            self._emptied = self._labelled = False
        if not self._present:
            self._open_to = None if anchor is None else anchor[0]
            self._present = True
            self._continues = continues
            self._restoring = restoring
            self._floor = None
            self._aged_through = None
            self._keeps = False
            self._kept = frozenset()
            self._incarnation = incarnation or f"fake-{uuid7()}"
            self._max_bytes = max_bytes
            self._max_age = max_age
            self._rollups = False
            self._entries = []
            self._bytes = 0
            self._seen_ids = frozen()
            self._next_seq = first_seq or 1
            self._labelled = False
        if anchor is not None and self._open_to is not None:
            key, value = anchor
            if await self.last(key) is None:
                await self.append(key, value, msg_id=f"anchor-{self._incarnation}")
            if self.refuse_open is not None:
                raise self.refuse_open
            self._open_to = None
        self._labelled = self._labelled or self._next_seq > 1
        state = await self.state()
        assert state is not None
        return state

    async def state(self) -> ChangeLogState | None:
        """what the log holds, or ``None`` when absent, or emptied under its old settings and not declared since.

        :return: the state
        :rtype: ChangeLogState | None
        """
        self._reachable()
        if not self._present or self._emptied:
            return None
        first = self._entries[0].seq if self._entries else self._next_seq
        return ChangeLogState(
            first_seq=first,
            last_seq=self._next_seq - 1,
            bytes=self._bytes,
            max_bytes=self._max_bytes,
            incarnation=self._incarnation,
            continues=None if self._continues is None else self._continues[0],
            covered_from=None if self._continues is None else self._continues[1],
            max_age=self._max_age,
            restoring=self._restoring,
            tells_its_loss=self._labelled,
            cleanup_floor=self._floor[1] if self._floor is not None and self._floor[0] == self._incarnation else None,
            open_to_writers=self._open_to is None,
            keeps_records=self._keeps,
            aged_out_through=(
                self._aged_through[1]
                if self._aged_through is not None and self._aged_through[0] == self._incarnation
                else None
            ),
        )

    async def label_restored(self, *, continues: tuple[str, int | None]) -> ChangeLogState:
        """say the restore is whole: the log continues ``continues`` and is no longer being restored.

        :param continues: the lost log's incarnation and the sequence its notes cover it from
        :ptype continues: tuple[str, int | None]
        :return: what it holds after
        :rtype: ChangeLogState
        """
        self._present_or_raise()
        self._continues = continues
        self._restoring = None
        state = await self.state()
        assert state is not None
        return state

    async def label_cleanup_floor(self, floor: int) -> ChangeLogState:
        """publish the restore window's cleanup floor F for the log's current incarnation.

        :param floor: F
        :ptype floor: int
        :return: what it holds after
        :rtype: ChangeLogState
        """
        self._present_or_raise()
        self._floor = (self._incarnation, floor)
        state = await self.state()
        assert state is not None
        return state

    async def label_aged_out_through(self, through: int) -> ChangeLogState:
        """publish how far the log has aged out, N, for its current incarnation.

        :param through: N
        :ptype through: int
        :return: what it holds after
        :rtype: ChangeLogState
        """
        self._present_or_raise()
        self._aged_through = (self._incarnation, through)
        state = await self.state()
        assert state is not None
        return state

    async def raise_bound(
        self, max_bytes: int, *, rollups: bool, keep_records: bool = False
    ) -> dict[str, tuple[Any, Any]]:
        """raise the bound to ``max_bytes`` when lower (never lowering it), with ``rollups`` permit them, and with
        ``keep_records`` permit kept records (never turned off again).

        :param max_bytes: the bound the log should hold at least
        :ptype max_bytes: int
        :param rollups: whether to permit superseding appends
        :ptype rollups: bool
        :param keep_records: whether to permit kept appends
        :ptype keep_records: bool
        :return: each setting changed, as ``{field: (before, after)}``; empty when nothing changed
        :rtype: dict[str, tuple[Any, Any]]
        :raises KvBucketNotFoundError: when the log is absent
        """
        self._present_or_raise()
        await _YieldOnce()
        changes: dict[str, tuple[Any, Any]] = {}
        if self._max_bytes is not None and 0 < self._max_bytes < max_bytes:
            changes["max_bytes"] = (self._max_bytes, max_bytes)
            self._max_bytes = max_bytes
        if rollups and not self._rollups:
            changes["allow_rollup_hdrs"] = (False, True)
            self._rollups = True
        if keep_records and not self._keeps:
            changes["allow_msg_ttl"] = (False, True)
            self._keeps = True
        return changes

    @property
    def max_bytes(self) -> int | None:
        """the byte bound it holds: as declared, or as :meth:`raise_bound` raised it.

        :return: the bound
        :rtype: int | None
        """
        return self._max_bytes

    @property
    def max_age(self) -> timedelta | None:
        """the record lifetime it was declared with.

        :return: the lifetime
        :rtype: timedelta | None
        """
        return self._max_age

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
        """append one record, deduplicated by ``msg_id``, and say its sequence.

        With ``expected_last`` the record lands only where the key's last record held is that sequence (``0``: none),
        as the server checks ``Nats-Expected-Last-Subject-Sequence``; otherwise refused with
        :class:`~threetears.nats.errors.ChangeLogKeyMovedError` and nothing stored (counted in :attr:`key_moved`).

        With ``keep`` the record is never dropped by :meth:`age_out`; refused, as the server refuses a ``Nats-TTL``
        header, while the log takes no kept records (:meth:`raise_bound` with ``keep_records``).

        With ``supersedes`` the record replaces every older record under ``key``, as the server's
        ``Nats-Rollup: sub`` does: stored first, so refused at the bound like any append, then every older record
        of that key dropped, the log's first sequence moving past them when the oldest was among them. Refused
        with :class:`~threetears.nats.errors.KvRollupRefusedError` while rollups are not permitted
        (:meth:`raise_bound`).

        :param key: the key
        :ptype key: str
        :param value: the record
        :ptype value: bytes
        :param msg_id: the append's identity
        :ptype msg_id: str
        :param supersedes: whether this record replaces every older record under ``key``
        :ptype supersedes: bool
        :param keep: whether the record never expires by age
        :ptype keep: bool
        :param expected_last: the key's last record the append names, or ``None``
        :ptype expected_last: int | None
        :return: the sequence
        :rtype: int
        :raises KvRollupRefusedError: when ``supersedes`` and the log does not permit rollups
        :raises KvError: when ``keep`` and the log takes no kept records
        :raises ChangeLogKeyMovedError: when ``expected_last`` is not the key's last record
        """
        self._reachable()
        if not self._present:
            raise KvBucketNotFoundError(f"change log {self._bucket} is absent", bucket=self._bucket)
        if self.refuse_append is not None and (refusal := self.refuse_append(msg_id)) is not None:
            raise refusal
        if self.max_payload is not None and len(value) > self.max_payload:
            raise KvValueTooLargeError(
                f"change log {self._bucket} refused an append: the record is {len(value)} bytes, over the broker's "
                f"max_payload of {self.max_payload} bytes",
                bucket=self._bucket,
                size=len(value),
                limit=self.max_payload,
            )
        if self._open_to is not None and key != self._open_to:
            # a log open only to its anchor's subject: the publish finds no stream, as the server answers it
            raise KvBucketNotFoundError(f"change log {self._bucket} is absent", bucket=self._bucket)
        if msg_id in self._seen_ids:
            return self._seen_ids[msg_id]
        if supersedes and not self._rollups:
            raise KvRollupRefusedError(
                f"change log {self._bucket} refused a superseding append: rollup not permitted", bucket=self._bucket
            )
        if keep and not self._keeps:
            raise KvError(f"change log {self._bucket} refused an append: per-message TTL is disabled")
        if expected_last is not None:
            held = next((entry.seq for entry in reversed(self._entries) if entry.key == key), 0)
            if held != expected_last:
                self.key_moved += 1
                raise ChangeLogKeyMovedError(
                    f"change log {self._bucket} refused an append: wrong last sequence: {held}",
                    bucket=self._bucket,
                    key=key,
                )
        size = len(key) + len(value) + _STORED_MESSAGE_OVERHEAD
        if self._max_bytes is not None and self._bytes + size > self._max_bytes:
            raise KvFullError(
                f"change log {self._bucket} refused an append: maximum bytes exceeded", bucket=self._bucket
            )
        seq = self._next_seq
        self._next_seq += 1
        self._entries.append(ChangeLogEntry(seq=seq, key=key, value=value, kept=keep))
        if keep:
            self._kept = self._kept | {seq}
        self._bytes += size
        if supersedes:
            superseded = [entry for entry in self._entries if entry.key == key and entry.seq < seq]
            self._entries = [entry for entry in self._entries if entry.key != key or entry.seq >= seq]
            self._bytes -= sum(len(entry.key) + len(entry.value) + _STORED_MESSAGE_OVERHEAD for entry in superseded)
        self._seen_ids = with_entry(self._seen_ids, msg_id, seq)
        for watched, queues in self._watchers.items():
            if _subject_matches(watched, key):
                for queue in queues:
                    queue.put_nowait(KvKeyUpdate(key=key, value=value, revision=seq))
        await _YieldOnce()
        return seq

    async def last(self, key: str) -> ChangeLogEntry | None:
        """the newest record under ``key``.

        :param key: the key
        :ptype key: str
        :return: the record, or ``None``
        :rtype: ChangeLogEntry | None
        """
        self._granted(key)
        self._present_or_raise()
        self.last_reads += 1
        return next((entry for entry in reversed(self._entries) if _subject_matches(key, entry.key)), None)

    async def at(self, seq: int) -> ChangeLogEntry | None:
        """the record at ``seq``.

        :param seq: the sequence
        :ptype seq: int
        :return: the record, or ``None``
        :rtype: ChangeLogEntry | None
        :raises KvReadRefusedError: when :attr:`granted_reads` is set: a pod's grant never names the message get
        """
        self._by_sequence_granted()
        self._present_or_raise()
        return next((entry for entry in self._entries if entry.seq == seq), None)

    async def first_held(self, seq: int) -> ChangeLogEntry | None:
        """the first record held at or after ``seq``, of any key.

        :param seq: the sequence to look from
        :ptype seq: int
        :return: the record, or ``None`` when none is held from ``seq`` on
        :rtype: ChangeLogEntry | None
        :raises KvReadRefusedError: when :attr:`granted_reads` is set: a pod's grant never names the message get
        """
        self._by_sequence_granted()
        self._present_or_raise()
        return next((entry for entry in self._entries if entry.seq >= seq), None)

    async def oldest_unkept(self, seq: int) -> tuple[int | None, int]:
        """the oldest record at or after ``seq`` that was not appended kept, and the records read to find it (each
        kept record passed, and the answer).

        :param seq: the sequence to look from
        :ptype seq: int
        :return: its sequence, or ``None`` when every record from ``seq`` on is kept; and the records read
        :rtype: tuple[int | None, int]
        :raises KvReadRefusedError: when :attr:`granted_reads` is set: a pod's grant never names the message get
        """
        self._by_sequence_granted()
        self._present_or_raise()
        reads = 0
        for entry in self._entries:
            if entry.seq < seq:
                continue
            reads += 1
            if entry.seq not in self._kept:
                return entry.seq, reads
        return None, reads + 1

    async def newest_gone(self, start: int, head: int) -> tuple[int | None, int]:
        """the newest sequence from ``start`` to ``head`` the log no longer holds, read back from ``head`` one sequence
        at a time, and the records read to find it (each held one passed, and the answer).

        :param start: the first sequence that may answer
        :ptype start: int
        :param head: the log's head, where the read starts
        :ptype head: int
        :return: its sequence, or ``None`` when every one from ``start`` to ``head`` is held; and the records read
        :rtype: tuple[int | None, int]
        :raises KvReadRefusedError: when :attr:`granted_reads` is set: a pod's grant never names the message get
        """
        self._by_sequence_granted()
        self._present_or_raise()
        held = {entry.seq for entry in self._entries}
        gone: int | None = None
        reads = 0
        at = head
        while gone is None and at >= max(start, 1):
            reads += 1
            if at not in held:
                gone = at
            at -= 1
        return gone, reads

    async def remove_through(self, key: str, seq: int) -> None:
        """remove every record under ``key`` up to and including ``seq``, as a purge of the key's subject does.

        :param key: the key
        :ptype key: str
        :param seq: the newest sequence to remove
        :ptype seq: int
        :return: None
        :rtype: None
        """
        self._present_or_raise()
        gone = [entry for entry in self._entries if entry.key == key and entry.seq <= seq]
        self._entries = [entry for entry in self._entries if entry.key != key or entry.seq > seq]
        self._bytes -= sum(len(entry.key) + len(entry.value) + _STORED_MESSAGE_OVERHEAD for entry in gone)
        self._kept = self._kept - {entry.seq for entry in gone}
        self.removed.append((key, seq))

    def advance_head(self, count: int) -> None:
        """move the log's head on by ``count`` records no test reads, held nowhere (they aged out as they came): a night
        of other tables' records at no cost a record.

        :param count: the records
        :ptype count: int
        :return: None
        :rtype: None
        """
        self._next_seq += count

    def holds(self, seq: int) -> bool:
        """whether the log holds a record at ``seq``, for a test.

        :param seq: the sequence
        :ptype seq: int
        :return: whether it does
        :rtype: bool
        """
        return any(entry.seq == seq for entry in self._entries)

    async def next_after(self, key: str, seq: int) -> ChangeLogEntry | None:
        """the first record under ``key`` after ``seq``.

        :param key: the key
        :ptype key: str
        :param seq: the sequence to look past
        :ptype seq: int
        :return: the record, or ``None``
        :rtype: ChangeLogEntry | None
        :raises KvReadRefusedError: when :attr:`granted_reads` is set: its key rides in the body of a message get
        """
        self._by_sequence_granted()
        self._granted(key)
        self._present_or_raise()
        return next((entry for entry in self._entries if _subject_matches(key, entry.key) and entry.seq > seq), None)

    async def records_after(self, key: str, seq: int, upto: int) -> list[ChangeLogEntry]:
        """every record under ``key`` (or a filter) after ``seq`` and up to ``upto``.

        :param key: the key or filter
        :ptype key: str
        :param seq: the sequence to read past
        :ptype seq: int
        :param upto: the last sequence wanted
        :ptype upto: int
        :return: the records, in order
        :rtype: list[ChangeLogEntry]
        """
        self._granted(key)
        self._present_or_raise()
        # the log as the read finds it: a copy of the list (in C, microseconds), so appends while the thread matches
        # are not in this read, as a consumer reads to the last message held when it was made
        held = tuple(self._entries)
        if len(held) < _MATCH_INLINE:
            return _records_matched(held, key, seq, upto, None)
        # the server's work (matching every record held), never the caller's loop turn (_MATCH_INLINE)
        return await asyncio.to_thread(_records_matched, held, key, seq, upto, asyncio.get_running_loop())

    def _granted(self, key: str) -> None:
        """record a read of ``key`` and refuse it when the test's grant does not cover it.

        :param key: the key or filter read
        :ptype key: str
        :return: None
        :rtype: None
        :raises KvReadRefusedError: when :attr:`granted_reads` is set and no pattern of it covers ``key``, as the
            real log raises a read the server refused
        """
        self.read_keys.append(key)
        if self.granted_reads is not None and not any(_subject_matches(grant, key) for grant in self.granted_reads):
            subject = f"$KV.{self._bucket}.{key}"
            raise KvReadRefusedError(f"permissions violation for subject {subject}", subject=subject)

    def _by_sequence_granted(self) -> None:
        """refuse a message get on a pod's connection, as the broker does.

        :return: None
        :rtype: None
        :raises KvReadRefusedError: when :attr:`granted_reads` is set: a message get
            (``$JS.API.STREAM.MSG.GET``) carries its subject in its body, where no grant can narrow it, so
            ``subject_permissions`` grants no pod that verb, whatever keys it reads
        """
        if self.granted_reads is not None:
            subject = f"$JS.API.STREAM.MSG.GET.KV_{self._bucket}"
            raise KvReadRefusedError(
                f"change log KV_{self._bucket} record by sequence was refused: this connection's grant does not name "
                f"{subject.lower()!r}",
                subject=subject.lower(),
            )

    def _present_or_raise(self) -> None:
        """raise as the real log does when it is absent or unreachable.

        :return: None
        :rtype: None
        """
        self._reachable()
        if not self._present:
            raise KvBucketNotFoundError(f"change log {self._bucket} is absent", bucket=self._bucket)

    async def watch(
        self,
        key: str,
        *,
        on_open: Callable[[], None] | None = None,
        on_gone: Callable[[], None] | None = None,
    ) -> AsyncGenerator[KvKeyUpdate]:
        """the newest record under ``key``, then every later one.

        :param key: the key
        :ptype key: str
        :param on_open: called once the watch is registered
        :ptype on_open: Callable[[], None] | None
        :param on_gone: called once it is not any more
        :ptype on_gone: Callable[[], None] | None
        :return: the records as key updates
        :rtype: AsyncGenerator[KvKeyUpdate]
        """
        self._granted(key)
        last: KvKeyUpdate | None = None
        while True:
            lost = self._consumers_lost
            async with aclosing(self._one_consumer(key, lost, on_open, on_gone)) as updates:
                async for update in updates:
                    if update != last:
                        last = update
                        yield update

    async def _one_consumer(
        self, key: str, lost: asyncio.Event, on_open: Callable[[], None] | None, on_gone: Callable[[], None] | None
    ) -> AsyncGenerator[KvKeyUpdate]:
        """what one consumer of a watch delivers, until ``lost``: the newest record under ``key``, then later ones.

        :param key: the key
        :ptype key: str
        :param lost: set when the consumer is lost
        :ptype lost: asyncio.Event
        :param on_open: called once it is registered
        :ptype on_open: Callable[[], None] | None
        :param on_gone: called once it is not any more
        :ptype on_gone: Callable[[], None] | None
        :return: the records as key updates
        :rtype: AsyncGenerator[KvKeyUpdate]
        """
        await self.takes_consumers.wait()
        queue: asyncio.Queue[KvKeyUpdate | None] = asyncio.Queue()
        self._watchers = with_entry(self._watchers, key, (*self._watchers.get(key, ()), queue))
        try:
            if on_open is not None:
                on_open()
            latest = await self.last(key) if self._present else None
            if latest is not None:
                yield KvKeyUpdate(key=key, value=latest.value, revision=latest.seq)
            while not lost.is_set():
                update = await queue.get()
                if update is not None:
                    yield update
        finally:
            if on_gone is not None:
                on_gone()
            self._watchers = with_entry(self._watchers, key, _without_one(self._watchers[key], queue))

    def lose_consumers(self) -> None:
        """end every watch's consumer, as a restart of the servers does: each watch makes another, which is handed the
        key's newest record again. A record appended in between is not missed; that the log is empty is not told."""
        self._consumers_lost.set()
        self._consumers_lost = asyncio.Event()
        for queues in self._watchers.values():
            for queue in queues:
                queue.put_nowait(None)

    def age_out(self, upto: int) -> None:
        """drop every record up to and including sequence ``upto``, oldest first, as retention does; a kept record
        stays, as one appended ``Nats-TTL: never`` does, and holds the log's front where it is the oldest.

        :param upto: the newest sequence to drop
        :ptype upto: int
        :return: None
        :rtype: None
        """
        gone = [entry for entry in self._entries if entry.seq <= upto and entry.seq not in self._kept]
        self._entries = [entry for entry in self._entries if entry.seq > upto or entry.seq in self._kept]
        self._bytes -= sum(len(entry.key) + len(entry.value) + _STORED_MESSAGE_OVERHEAD for entry in gone)
        if not self._entries:
            self._next_seq = max(self._next_seq, upto + 1)

    def vanish(self) -> None:
        """take the log away, as a broker restart on memory storage does."""
        self._present = False
        self._labelled = self._emptied = False
        self._entries = []
        self._kept = frozenset()
        self._bytes = 0

    def empty_as_it_was(self) -> None:
        """empty the log and number from one again under the settings and the incarnation it had, as a memory stream is
        once every server of its cluster restarted. Whether it is known for lost is the label's to say, as on the real
        one: a log no declare labelled goes on as if nothing had happened."""
        self._entries = []
        self._kept = frozenset()
        self._bytes = 0
        self._next_seq = 1
        self._seen_ids = frozen()
        self._emptied = self._labelled


# parity-with: threetears.nats.capabilities.SubscriptionHandle
class FakeSubscription:
    """the handle :meth:`FakeNatsClient.subscribe_typed` hands back: a
    :class:`threetears.nats.SubscriptionHandle`, as the real client's ``Subscription`` is.

    :param subject: the subject subscribed, as the caller gave it
    :ptype subject: Any
    :param entry: the callback and envelope type this subscription registered
    :ptype entry: tuple[Any, Any]
    """

    __slots__ = ("_subject", "entry", "_closed")

    def __init__(self, *, subject: Any, entry: tuple[Any, Any]) -> None:
        """hold the subject and the registration.

        :param subject: the subject subscribed, as the caller gave it
        :ptype subject: Any
        :param entry: the callback and envelope type this subscription registered
        :ptype entry: tuple[Any, Any]
        :return: None
        :rtype: None
        """
        self._subject = subject
        self.entry = entry
        self._closed = False

    @property
    def subject(self) -> Any:
        """the subject subscribed, as the caller gave it.

        :return: the subject
        :rtype: Any
        """
        return self._subject

    @property
    def is_closed(self) -> bool:
        """whether :meth:`FakeNatsClient.unsubscribe` has ended this subscription.

        :return: True once ended
        :rtype: bool
        """
        return self._closed

    def mark_closed(self) -> None:
        """end this subscription, as :meth:`FakeNatsClient.unsubscribe` does.

        :return: None
        :rtype: None
        """
        self._closed = True


# parity-with: threetears.nats.kv.NatsClientLike
class FakeNatsClient:
    """fake NATS wrapper exposing :meth:`kv_bucket` returning :class:`FakeKvBucket`.

    a :class:`threetears.nats.kv.NatsClientLike`, as :class:`threetears.nats.NatsClient` is: a
    consumer that holds its client typed by that protocol takes this fake in its tests with no cast.

    matches the narrow surface KV consumers depend on. the bucket
    cache mirrors :class:`NatsClient`'s internal cache: repeat
    ``kv_bucket`` calls for the same name return the same instance.

    :meth:`publish` and :meth:`subscribe_typed` are here because every
    ``BaseCollection`` write publishes a cache invalidation: a fake with
    only ``kv_bucket`` cannot stand in for a collection's client at all,
    and each consumer was otherwise left to discover that and write its
    own. Published messages are delivered to whatever subscribed on the
    same subject through this instance and kept in
    :attr:`published`, so a test can assert on the broadcast or run a
    real listener against it.
    """

    def __init__(
        self,
        *,
        bucket_age: timedelta | None = None,
        declared_buckets: Iterable[str] = (),
        namespace: str = "test",
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        """initialize with a bucket registry holding only what a declarer already created.

        :param bucket_age: how long ago every bucket this client creates reports having been
            created. ``None`` means now, which is the real client's behaviour for a fresh bucket.

            **What this exists for.** ``ReplayGuard`` refuses an artifact issued before its
            bucket was created plus the verifier's tolerance, because after a wipe it cannot
            rule out an earlier sighting. A fake bucket created at the instant the test mints
            its artifact is inside that window BY CONSTRUCTION, so every verifier test written
            the obvious way fails with a replay refusal that has nothing to do with replay. The
            same trap is documented for the first real call after a broker restart.

            A test about replay semantics should therefore ask for an ESTABLISHED bucket, and
            this is the one-line way to get one; a test about the watermark itself leaves this
            ``None`` and uses :meth:`FakeKvBucket.wipe` to place the creation time deliberately.
        :ptype bucket_age: timedelta | None
        :param declared_buckets: bucket names another identity has already declared, as the
            platform's hub declares every bucket a pod binds. A pod's primitives open bind-only
            (``create_if_missing=False``), and a bind of a bucket nobody declared raises
            :class:`threetears.nats.KvBucketNotFoundError` -- so a
            test of pod code over this fake names the buckets the hub would have declared,
            rather than every such test failing with an absent bucket that has nothing to do with
            what it tests. Each is created in the default shape (no TTL, memory storage)
        :ptype declared_buckets: Iterable[str]
        :param namespace: what :attr:`namespace` answers, as the real client answers the namespace it
            connected with; bucket names here are never prefixed with it
        :ptype namespace: str
        :param now: the clock of every bucket this client makes
        :ptype now: Callable[[], datetime]
        :return: None
        :rtype: None
        :raises ValueError: when ``bucket_age`` is negative
        """
        if bucket_age is not None and bucket_age < timedelta(0):
            raise ValueError(f"FakeNatsClient bucket_age must not be negative, got {bucket_age}")
        self._bucket_age = bucket_age
        self._now = now
        # every map and set below is a read-only snapshot replaced whole
        # declared by ANOTHER identity: this client only binds them, so it never recreates one
        self._buckets: Mapping[str, FakeKvBucket] = frozen(
            {
                name: self._new_bucket(name=name, ttl=None, storage="memory", direct=None, may_create=False)
                for name in declared_buckets
            }
        )
        self._namespace = namespace
        self.published: list[Any] = []
        # every JetStream publish, in order: (subject, payload)
        self.jetstream_published: list[tuple[Subject, bytes]] = []
        self._subscribers: Mapping[str, tuple[tuple[Any, Any], ...]] = frozen()
        self._reconnect_callbacks: list[Callable[[], Awaitable[None]]] = []
        #: what :meth:`ping` answers: whether the broker answers a round trip; a test sets it False for one that
        #: has stopped answering while the connection still reads as connected
        self.answers_ping = True
        # what the real client remembers: every bucket this client declared through
        # :meth:`ensure_kv_bucket` with a create, on memory or file storage, and so puts back after a
        # reconnect. names only -- the fake bucket carries its own config.
        self._remembered: frozenset[str] = frozenset()
        # bucket name -> the declarer's refill (``ensure_kv_bucket(on_restored=...)``) and whether the
        # bucket is owed it, as the real client remembers it with the declaration.
        self._refills: Mapping[str, _Refill] = frozen()
        # bucket name -> the declaration's ``still_wanted``, asked before each restoration
        self._still_wanted: Mapping[str, Callable[[], Awaitable[bool]]] = frozen()
        # change log name -> its in-memory log, shared by every caller of :meth:`change_log`
        self._change_logs: Mapping[str, FakeChangeLog] = frozen()

    @property
    def namespace(self) -> str:
        """the subject namespace this client was given, as the real client answers the one it connected with.

        :return: namespace prefix
        :rtype: str
        """
        return self._namespace

    @property
    def remembered_declarations(self) -> frozenset[str]:
        """every bucket this client would create again after a reconnect, as the real client does.

        Exactly the buckets declared through :meth:`ensure_kv_bucket` with
        ``create_if_missing=True``, whatever their storage: a restart can lose file storage as well
        as memory (on Kubernetes the volume goes with the pod). An ordinary :meth:`kv_bucket` open
        and a bind-only declaration are never remembered, so a test can assert which form a
        declarer used rather than only that the bucket exists.

        :return: the remembered bucket names
        :rtype: frozenset[str]
        """
        return frozenset(self._remembered)

    def bucket_exists(self, name: str) -> bool:
        """whether the broker holds this bucket right now: created, and not lost to a restart since.

        :param name: bucket suffix, as passed to :meth:`kv_bucket`
        :ptype name: str
        :return: ``True`` when the bucket exists
        :rtype: bool
        """
        bucket = self._buckets.get(name)
        return bucket is not None and not bucket.is_vanished

    def change_log(self, name: str) -> FakeChangeLog:
        """the change log named ``name``, as :meth:`threetears.nats.NatsClient.change_log` binds it.

        :param name: the bucket name suffix; the fake skips the namespace prefix
        :ptype name: str
        :return: the one in-memory log by that name
        :rtype: FakeChangeLog
        """
        held = self._change_logs.get(name)
        if held is None:
            held = FakeChangeLog(name)
            self._change_logs = with_entry(self._change_logs, name, held)
        return held

    async def restart_broker(self) -> None:
        """lose every bucket to a broker restart, put back the remembered ones, then run the reconnect hooks.

        The real sequence on a restart that lost the broker's storage -- memory storage always, and
        file storage too when the volume went with the pod, as it can on Kubernetes, so the fake
        loses both: every bucket loses its entries; the client creates
        each declaration it remembers again, empty, before any hook it was given runs; every other
        bucket stays absent until an operation through a handle that may create it recreates it
        (the wrapper's self-heal, :meth:`FakeKvBucket.vanish`) -- through a bind-only handle the
        operation raises :class:`threetears.nats.KvBucketNotFoundError` until a declaration puts
        the bucket back. Entries are put back only by their declarer: a declaration given
        ``on_restored`` is owed its refill once its bucket is created again, and :meth:`reconnect`
        runs it with the bucket. A declaration whose ``still_wanted`` answers ``False`` is forgotten
        first, and its bucket stays absent like any other; one whose ``still_wanted`` raises is
        logged at ERROR and restored, as the real client does.

        :return: None
        :rtype: None
        """
        for name, still_wanted in self._still_wanted.items():
            if name not in self._remembered:
                continue
            try:
                wanted = bool(await still_wanted())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- logged; the declaration is kept, as in the real client
                contain(
                    exc,
                    log=log,
                    what=f"asking whether KV bucket {name} is still wanted failed; it is restored: {exc}",
                    level="error",
                )
                wanted = True
            if not wanted:
                # forgotten instead of put back, as the real restoration does
                self._remembered = self._remembered - {name}
                self._refills = without_entry(self._refills, name)
                self._still_wanted = without_entry(self._still_wanted, name)
        for name, bucket in self._buckets.items():
            if name in self._remembered:
                bucket.wipe()
                refill = self._refills.get(name)
                if refill is not None:
                    refill.owed = True
            else:
                bucket.vanish()
        await self.reconnect()

    def refill_owed(self, name: str) -> bool:
        """whether the declaration of ``name`` is owed its refill: its bucket was created again and no refill has returned since.

        :param name: bucket name, as declared
        :ptype name: str
        :return: ``True`` while a refill is owed; ``False`` for a declaration with no refill
        :rtype: bool
        """
        refill = self._refills.get(name)
        return refill is not None and refill.owed

    async def _run_owed_refills(self) -> None:
        """run each owed refill with its bucket, as the real client's refill round does.

        A refill settles the debt only by returning. One that raises is logged at ERROR naming the
        bucket and stays owed for the next :meth:`reconnect`; a cancellation propagates and leaves
        it owed.

        :return: None
        :rtype: None
        """
        for name, refill in self._refills.items():
            if not refill.owed:
                continue
            try:
                await refill.on_restored(self._buckets[name])
            except Exception as exc:  # noqa: BLE001 -- a declarer's hook; logged and left owed, as the real client does
                contain(
                    exc,
                    log=log,
                    what=f"refilling KV bucket {name} failed: {type(exc).__name__}: {exc} -- it stays owed",
                    level="error",
                )
                continue
            refill.owed = False

    async def ping(self, *, timeout: float | None = None) -> bool:
        """a health probe's round trip, as the real client makes it: answered by :attr:`answers_ping`, which a test
        sets False for a broker that has stopped answering.

        :param timeout: seconds the real client would wait (its own default when None); nothing is waited on here
        :ptype timeout: float | None
        :return: whether the broker answered
        :rtype: bool
        """
        del timeout
        return self.answers_ping

    def add_reconnect_callback(self, callback: Callable[[], Awaitable[None]]) -> None:
        """register an async hook run after each reconnect, as the real client does.

        :param callback: an argument-less coroutine function
        :ptype callback: Callable[[], Awaitable[None]]
        :return: None
        :rtype: None
        """
        self._reconnect_callbacks.append(callback)

    def disconnect(self) -> None:
        """lose the connection, as a network blip does: every bucket's open prefix watches fail and their pushes are
        lost until :meth:`reconnect` (:meth:`FakeKvBucket.lose_connection`).

        :return: None
        :rtype: None
        """
        for bucket in self._buckets.values():
            bucket.lose_connection()

    async def reconnect(self) -> None:
        """run every owed refill, make every prefix watch catch up and resolve each bucket's reconnect future
        (:meth:`FakeKvBucket.reconnected`), then every reconnect hook in registration order, as the real client does.

        The real client's restoration, registered ahead of every hook, takes up any refill still
        owed; the fake runs those first, in line. A hook that raises is logged and does not stop the
        others, matching the real dispatcher.

        :return: None
        :rtype: None
        """
        await self._run_owed_refills()
        for bucket in self._buckets.values():
            # the real reconnect hook replaces every key watch's consumer, which redelivers each key's latest, and
            # resolves the reconnect signal a follower waits on
            bucket.reconnected()
        for callback in list(self._reconnect_callbacks):
            try:
                await callback()
            except Exception as exc:  # noqa: BLE001 -- one bad hook must not abort the others, as in the real client
                contain(exc, log=log, what=f"reconnect callback failed: {exc}")

    async def publish(
        self,
        *args: Any,
        subject: Any = None,
        message: BaseModel | None = None,
        reply_to: Any = None,
    ) -> None:
        """record a message and deliver it to this client's subscribers on that subject.

        The real client's two forms, refused as it refuses them: ``publish(subject=..., message=...)``
        records the model in :attr:`published`; the raw shorthand ``publish(subject, payload_bytes)``
        delivers the bytes to each typed subscriber, decoded as its envelope, and records nothing.

        :param args: the raw shorthand ``(subject, payload_bytes)``
        :ptype args: Any
        :param subject: the subject published to (keyword form); stringified for the subscriber lookup
        :ptype subject: Any
        :param message: the typed envelope (keyword form)
        :ptype message: BaseModel | None
        :param reply_to: ignored; present so the surface matches the real client
        :ptype reply_to: Any
        :return: None
        :rtype: None
        :raises PublishError: when the positional form is not exactly ``(subject, bytes)``, or the keyword
            form lacks ``subject`` or ``message``, as the real client raises
        """
        del reply_to
        if args:
            if len(args) != 2:
                raise PublishError(
                    f"publish positional form requires exactly (subject, payload_bytes); got {len(args)} args"
                )
            raw_subject, payload = args
            if not isinstance(payload, bytes | bytearray | memoryview):
                raise PublishError(f"publish positional payload must be bytes-like; got {type(payload).__name__}")
            for callback, message_type in self._subscribers.get(str(raw_subject), ()):
                await callback(message_type.model_validate_json(bytes(payload)))
            return
        if subject is None or message is None:
            raise PublishError(
                "publish requires either positional (subject, payload_bytes) or kwargs subject= and message="
            )
        self.published.append(message)
        for callback, message_type in self._subscribers.get(str(subject), ()):
            await callback(message_type.model_validate_json(message.model_dump_json()))

    async def publish_raw(
        self,
        *,
        subject: Subject,
        payload: bytes,
        reply_to: Subject | None = None,
        pin: PublishPin | None = None,
    ) -> None:
        """deliver raw bytes to this client's subscribers on that subject, decoded as each one's envelope.

        The keyword form of the raw shorthand ``publish(subject, payload_bytes)``: recorded nowhere, as
        that form is not.

        :param subject: the subject published to; stringified for the subscriber lookup
        :ptype subject: Subject
        :param payload: the serialized message
        :ptype payload: bytes
        :param reply_to: ignored; present so the surface matches the real client
        :ptype reply_to: Subject | None
        :param pin: ignored; the fake has one connection, so order is kept anyway
        :ptype pin: PublishPin | None
        :return: None
        :rtype: None
        """
        del reply_to, pin
        await self.publish(subject, payload)

    async def jetstream_publish(
        self,
        *,
        subject: Subject,
        payload: bytes,
        timeout: timedelta | float = timedelta(seconds=10),
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """record a JetStream publish in :attr:`jetstream_published`; the fake holds no stream, so it is acknowledged at once.

        :param subject: the JetStream subject
        :ptype subject: Subject
        :param payload: the serialized message
        :ptype payload: bytes
        :param timeout: ignored; nothing waits for an acknowledgement
        :ptype timeout: timedelta | float
        :param headers: ignored; the fake keeps the payload only
        :ptype headers: Mapping[str, str] | None
        :return: None
        :rtype: None
        """
        del timeout, headers
        self.jetstream_published.append((subject, payload))

    async def subscribe_typed(
        self,
        *,
        subject: Any,
        cb: Callable[[_Envelope], Awaitable[None]],
        message_type: type[_Envelope],
        queue: str | None = None,
        max_in_flight: int | None = None,
        deadletter_on_failure: bool = True,
        one_of_several_answerers: bool = False,
    ) -> FakeSubscription:
        """register a typed subscriber, so a real listener can run against this fake.

        :param subject: the subject to subscribe to; stringified for the lookup
        :ptype subject: Any
        :param cb: the async callback the listener supplies
        :ptype cb: Callable[[_Envelope], Awaitable[None]]
        :param message_type: the Pydantic envelope to validate into
        :ptype message_type: type[_Envelope]
        :param queue: ignored; the fake delivers every message to every subscriber
        :ptype queue: str | None
        :param max_in_flight: ignored; the fake delivers inline
        :ptype max_in_flight: int | None
        :param deadletter_on_failure: ignored; a callback's error reaches the publisher
        :ptype deadletter_on_failure: bool
        :param one_of_several_answerers: ignored; the fake sends no failure answer for any subscription
        :ptype one_of_several_answerers: bool
        :return: the subscription's handle, given back to :meth:`unsubscribe`
        :rtype: FakeSubscription
        """
        del queue, max_in_flight, deadletter_on_failure, one_of_several_answerers
        entry: tuple[Any, Any] = (cb, message_type)
        self._subscribers = with_entry(
            self._subscribers, str(subject), (*self._subscribers.get(str(subject), ()), entry)
        )
        return FakeSubscription(subject=subject, entry=entry)

    async def unsubscribe(self, sub: object) -> None:
        """drop the one subscription this handle names.

        Only that one: two L2-live registries in one process subscribe and stop independently,
        and a fake that cleared every subscriber could not express one listener stopping while
        another kept running -- so a test written against it passed or failed for reasons
        unrelated to the code under test.

        :param sub: the handle :meth:`subscribe_typed` returned; any other is ignored
        :ptype sub: object
        :return: None
        :rtype: None
        """
        if not isinstance(sub, FakeSubscription) or sub.is_closed:
            return
        sub.mark_closed()
        subject = str(sub.subject)
        entries = self._subscribers.get(subject)
        if entries is None or sub.entry not in entries:
            return
        entries = _without_one(entries, sub.entry)
        if entries:
            self._subscribers = with_entry(self._subscribers, subject, entries)
        else:
            self._subscribers = without_entry(self._subscribers, subject)

    async def kv_bucket(
        self,
        *,
        name: str,
        ttl: timedelta | None = None,
        storage: str = "memory",
        create_if_missing: bool = True,
        history: int = 1,
        direct: bool | None = None,
        replicas: int | None = None,
    ) -> FakeKvBucket:
        """return existing bucket or create one. idempotent.

        :param name: bucket suffix; the fake skips the namespace
            prefix the real wrapper layers on top
        :ptype name: str
        :param ttl: recorded and reported by :attr:`FakeKvBucket.ttl`; not applied
        :ptype ttl: timedelta | None
        :param storage: recorded and reported by :attr:`FakeKvBucket.storage`, so a test can
            witness which backing a caller asked for. Not otherwise applied -- the fake is
            always in-process
        :ptype storage: str
        :param create_if_missing: when ``False`` and bucket absent, raises
        :ptype create_if_missing: bool
        :param history: ignored by fake
        :ptype history: int
        :param direct: recorded and reported by :attr:`FakeKvBucket.direct`; not applied
        :ptype direct: bool | None
        :param replicas: how many servers hold the bucket; checked as the real one checks it, and
            otherwise ignored, as the fake broker is one server
        :ptype replicas: int | None
        :return: fake bucket; the cached handle when this client opened the bucket before, as the real
            client's cache returns it without asking the broker
        :rtype: FakeKvBucket
        :raises KvBucketNotFoundError: when ``create_if_missing=False`` and the bucket was never created
        :raises ValueError: when ``replicas`` is given and not positive, as the real one
        """
        del history
        if replicas is not None and replicas <= 0:
            raise ValueError(f"KV bucket {name!r} needs at least one replica, got {replicas!r}")
        bucket = self._buckets.get(name)
        if bucket is None:
            if not create_if_missing:
                raise KvBucketNotFoundError(
                    f"KV bucket {name!r} does not exist, and this open only binds it", bucket=name
                )
            bucket = self._new_bucket(
                name=name, ttl=ttl if isinstance(ttl, timedelta) else None, storage=storage, direct=direct
            )
            self._buckets = with_entry(self._buckets, name, bucket)
        return bucket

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
        on_restored: Callable[[FakeKvBucket], Awaitable[None]] | None = None,
        max_bytes: int | None = None,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
        replicas: int | None = None,
        subject_delete_marker_ttl: timedelta | None = None,
    ) -> FakeKvBucket:
        """declare a bucket -- create it, or reconcile a live one in place -- or bind one somebody declared.

        Mirrors :meth:`threetears.nats.NatsClient.ensure_kv_bucket`: a declaration shares the one
        handle :meth:`kv_bucket` hands out, a declaration of a live bucket takes the declared
        ``direct`` with its entries kept -- and the declared TTL and storage only when its declarer
        owns the bucket (``owns_bucket``), as only then does the real one reconcile them, a changed
        storage emptying the bucket as the real recreate does, and a live FILE bucket refused unless
        ``drop_file_storage`` -- and a declaration that may create,
        whatever its storage, is remembered (:attr:`remembered_declarations`) and put back by
        :meth:`restart_broker`, its ``on_restored`` refill with it (:meth:`refill_owed`).

        :param name: bucket suffix; the fake skips the namespace prefix
        :ptype name: str
        :param ttl: the declared bucket TTL; recorded, not applied
        :ptype ttl: timedelta | None
        :param storage: ``"memory"`` or ``"file"``; recorded on a bucket this call creates
        :ptype storage: str
        :param history: ignored by fake
        :ptype history: int
        :param direct: the declared ``allow_direct`` value; recorded
        :ptype direct: bool
        :param create_if_missing: ``True`` declares; ``False`` binds and raises when the bucket is absent
        :ptype create_if_missing: bool
        :param owns_bucket: the declarer owns the bucket's whole shape, so a live bucket takes the
            declared TTL and storage; only with ``create_if_missing`` on memory storage
        :ptype owns_bucket: bool
        :param drop_file_storage: the owner may recreate a bucket live on file storage, emptying it;
            without it such a bucket is refused and left untouched. only with ``owns_bucket``
        :ptype drop_file_storage: bool
        :param prefix_namespace: accepted for signature parity with the real client, where ``False``
            names the bucket exactly. the fake has no namespace, so ``name`` is the bucket's name
            either way
        :ptype prefix_namespace: bool
        :param on_restored: the declarer's refill, remembered with the declaration and run with the
            bucket by :meth:`reconnect` once :meth:`restart_broker` has created it again; a
            re-declaration without it gives it up. only with ``create_if_missing``
        :ptype on_restored: Callable[[FakeKvBucket], Awaitable[None]] | None
        :param max_bytes: the bucket's bound, enforced as a ``discard: new`` stream does (see the
            module docstring); set on a bucket this call creates, and on a live one only by its owner,
            as the real declaration reconciles it only then. ``None`` asks nothing of a live bucket
        :ptype max_bytes: int | None
        :param still_wanted: asked by :meth:`restart_broker` before putting this declaration back; one
            answering ``False`` is forgotten instead. remembered with the declaration; a
            re-declaration without it gives it up
        :ptype still_wanted: Callable[[], Awaitable[bool]] | None
        :param replicas: how many servers hold the bucket; checked as the real one checks it, and
            otherwise ignored, as the fake broker is one server
        :ptype replicas: int | None
        :param subject_delete_marker_ttl: turn on the server's limit markers (see the module docstring): set on a
            bucket this call creates or recreates, and on a live one when it has none or its owner declares another
            lifetime -- enable-only, as the real declaration reconciles it; ``None`` asks nothing
        :ptype subject_delete_marker_ttl: timedelta | None
        :return: the bucket, the same instance every later open receives
        :rtype: FakeKvBucket
        :raises ValueError: when ``replicas`` is given and not positive, as the real one,
            or ``subject_delete_marker_ttl`` is under one second,
            or ``owns_bucket=True`` with ``create_if_missing=False`` or file storage,
            or ``drop_file_storage=True`` without ``owns_bucket``, or ``on_restored`` with
            ``create_if_missing=False``, as the real one
        :raises KvConfigMismatch: when an owner finds the bucket live on file storage without
            ``drop_file_storage``, as the real one; the bucket is left as it is
        :raises KvBucketNotFoundError: when ``create_if_missing=False`` and the bucket is absent --
            never created, or lost to :meth:`FakeKvBucket.vanish` -- since a declaration asks the
            broker rather than the client's cache
        """
        del history, prefix_namespace
        if replicas is not None and replicas <= 0:
            raise ValueError(f"KV bucket {name!r} needs at least one replica, got {replicas!r}")
        if on_restored is not None and not create_if_missing:
            raise ValueError(
                f"KV bucket {name!r}: on_restored needs create_if_missing=True -- a bind-only open never "
                f"creates the bucket, so a refill could never be owed"
            )
        if drop_file_storage and not owns_bucket:
            raise ValueError(
                f"KV bucket {name!r}: drop_file_storage=True needs owns_bucket=True -- only the bucket's "
                f"owner may recreate it"
            )
        if owns_bucket and not create_if_missing:
            raise ValueError(
                f"KV bucket {name!r}: owns_bucket=True needs create_if_missing=True -- only the bucket's "
                f"declarer may own it, and a bind-only open declares nothing"
            )
        if owns_bucket and storage != "memory":
            raise ValueError(
                f"KV bucket {name!r}: owns_bucket=True needs storage='memory' -- an owner reconciles "
                f"storage drift by deleting the stream and its entries, which is safe only for a bucket whose "
                f"contents are ephemeral by design"
            )
        bucket = self._buckets.get(name)
        absent = bucket is None or bucket.is_vanished
        if absent and not create_if_missing:
            raise KvBucketNotFoundError(
                f"KV bucket {name!r} does not exist, and this declaration only binds it", bucket=name
            )
        if bucket is None:
            bucket = self._new_bucket(
                name=name,
                ttl=ttl,
                storage=storage,
                direct=direct,
                max_bytes=max_bytes,
                subject_delete_marker_ttl=subject_delete_marker_ttl,
            )
            self._buckets = with_entry(self._buckets, name, bucket)
        elif create_if_missing:
            # a declaration CREATES a lost bucket with its own shape; a live one keeps its TTL and
            # storage unless the declarer owns the bucket, as the real declaration reconciles them only then
            takes_shape = owns_bucket or bucket.is_vanished
            if (
                owns_bucket
                and not bucket.is_vanished
                and bucket.storage == "file"
                and storage != "file"
                and not drop_file_storage
            ):
                raise KvConfigMismatch(
                    f"KV bucket {name!r} is live on file storage and its owner declares it on {storage}; "
                    f"recreating it would drop entries a NATS restart would have kept, and this "
                    f"declaration was not given drop_file_storage=True. it is left as it is."
                )
            if bucket.is_vanished:
                # the declaration creates the lost bucket now, empty, as the real one creates its stream
                bucket.wipe()
            # limit markers are enable-only: a live bucket without them gets them, and only its owner (or a
            # recreation) changes the lifetime of the ones it has
            markers = subject_delete_marker_ttl if takes_shape or bucket.subject_delete_marker_ttl is None else None
            bucket.reconcile(
                ttl=ttl if takes_shape else bucket.ttl,
                direct=direct,
                storage=storage if takes_shape else None,
                max_bytes=max_bytes if takes_shape else None,
                subject_delete_marker_ttl=markers,
            )
        # the real declaration replaces the client's one cached handle with one opened as it asked
        bucket.set_may_create(create_if_missing)
        if create_if_missing:
            self._remembered = self._remembered | {name}
            # the latest declaration's refill is the one remembered; one that keeps a refill keeps
            # whatever is still owed
            if still_wanted is None:
                self._still_wanted = without_entry(self._still_wanted, name)
            else:
                self._still_wanted = with_entry(self._still_wanted, name, still_wanted)
            refill = self._refills.get(name)
            if on_restored is None:
                self._refills = without_entry(self._refills, name)
            elif refill is None:
                self._refills = with_entry(self._refills, name, _Refill(on_restored=on_restored))
            else:
                refill.on_restored = on_restored
        return bucket

    def _new_bucket(
        self,
        *,
        name: str,
        ttl: timedelta | None,
        storage: str,
        direct: bool | None,
        may_create: bool = True,
        max_bytes: int | None = None,
        subject_delete_marker_ttl: timedelta | None = None,
    ) -> FakeKvBucket:
        """create one fake bucket, aged by ``bucket_age`` when the client was given one.

        :param name: bucket name
        :ptype name: str
        :param ttl: recorded TTL
        :ptype ttl: timedelta | None
        :param storage: recorded storage
        :ptype storage: str
        :param direct: recorded direct-get flag
        :ptype direct: bool | None
        :param may_create: whether operations through the handle recreate a vanished bucket
        :ptype may_create: bool
        :param max_bytes: the bucket's bound, or ``None``
        :ptype max_bytes: int | None
        :param subject_delete_marker_ttl: the limit markers' lifetime, or ``None``
        :ptype subject_delete_marker_ttl: timedelta | None
        :return: the bucket
        :rtype: FakeKvBucket
        """
        bucket = FakeKvBucket(
            bucket_name=name,
            ttl=ttl,
            storage=storage,
            direct=direct,
            may_create=may_create,
            max_bytes=max_bytes,
            subject_delete_marker_ttl=subject_delete_marker_ttl,
            now=self._now,
        )
        if self._bucket_age is not None:
            # `wipe` is how a creation time is placed, and on a bucket with no entries it
            # removes nothing -- so this ages the bucket without pretending anything was lost.
            bucket.wipe(date_created=self._now() - self._bucket_age)
        return bucket
