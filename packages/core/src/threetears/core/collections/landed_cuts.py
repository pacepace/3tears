"""a cut's landed version, announced in NATS, and the replicas that hear it: the change-broadcast half of "file sets that
follow a copy", beside the claim (:mod:`~threetears.core.collections.cut_claims`).

**Why.** One replica claims a cut and writes its next file; every other replica that skipped the cut
(``Outcome.HELD_ELSEWHERE``) holds an index naming the cut's old chain. Nothing told it the holder had landed, and
nothing told it when a holder failed or died, so it learned only at its own next move, and a quiet set never moved it
(the owner's decision of 2026-12-08: announce on the change-broadcast system, watch the claim, all of it in 3tears on its
existing key-watch, lease and claim parts, nothing in the consumer).

**The note** (:class:`LandedCuts`): one in-memory NATS key per cut, under the claim's lease's owner scope
(:meth:`~threetears.core.coordination.KVLease.stored_key`; ``<prefix>.<set segments>.<cut>``) in the bucket the lease
keeps its lasting state in (:meth:`~threetears.core.coordination.KVLease.state_bucket`: the platform's ``pod-state``,
apart from the leases since 2026-12-11 so the notes cannot crowd a lease out), holding the version the cut's listing
names. It only rises: :meth:`LandedCuts.announce` raises it by compare-and-set, never lowers it, and a lost race to a
higher value is success. ``CutClaims(..., landed=)`` announces under the lease, after the listing is read again and
confirms the advance (``Outcome.ADVANCED``) and before the lease is released, so a replica that hears the claim end has
already been pushed the note; and repairs it on ``Outcome.CURRENT`` (the holder that listed the version died before it
announced, or NATS lost the note), from the listing it read under the lease. A note is a key and an int: no TTL (it
lives as long as the bucket; a lost one is put back by the next claim of the cut that finds it current). While old and
new pods run side by side a note is read from ``pod-state`` first, then from ``leases`` (``pod_state.PodStateBucket``).

**The follow** (:class:`LandedFollow`): one object a replica runs over the sets it holds, named by the leading
segments their names share (one set's name is the one-set case), over prefix watches (``NatsKvBucket.watch_prefix``:
the sets' claims in the leases bucket, and the sets' landed notes in the state bucket, both the pod-state and the
leases bucket while pods move over: :mod:`~threetears.core.coordination.pod_state`), however many sets: a cut's keys carry its
set's segments, so the set is read back from each key and every callback is given the full ``CutKey``. WHY one over
many: a consumer with one set a report (30 or more a replica) ran two watches a set. It calls the consumer back:

- ``landed(cut, version)`` when a note is above the version the consumer says it holds (``held(cut)``): the consumer
  reads that one cut's listing and hands it to its index. 3tears reads no file for it.
- ``reclaim(cut)`` when a claim of a cut THIS replica skipped ends -- released (a purge marker), lapsed under a dead
  holder (the server's ``MaxAge`` marker; ``CutClaims`` requires expiring keys), or gone across a reconnect -- and the
  holder did not land what this replica wanted: the cut is handed back, and the consumer claims it in its own next pass
  through the same ``CutClaims`` (claimed: the listing read again, CURRENT or the pass's own ``advance``; held by
  another again: skipped again, and followed again). The decision is 3tears'; the work stays in the consumer's pass,
  the only place it can run (its pins, its sources, its per-pass state). "Landed what this replica wanted" is read,
  not asked: the cut's listing (``live.json``, one read by name) reaches the position the skip carried
  (``CutOutcome.wanted``) and the cut's note (one read by key, or the push already heard) names that listed version.
  So a normal landing hands nothing back (the ``landed`` path runs from the note), and a holder that failed, died,
  landed short of this replica's position, or died after listing and before announcing is handed back: its next pass
  finds the cut CURRENT, repairs the note, and the ``landed`` path runs from that note.

Which cuts this replica skipped is pushed to the follow by the claims themselves (``CutClaims.on_outcome``), at the
claim's end, so a release that lands before the consumer's own pass ends is not missed; when the follow has not yet
seen the holding it skipped, it reads that one claim key (a keyed read) and settles the cut if it is already free. A
skip pushed before :meth:`LandedFollow.run` is running (or while a watch is down) is settled the same way once the
claims watch has caught up: each skip whose claim the catch-up does not show held has its key read once, so a holder
that let go before the replay (whose key the replay never shows) still ends in ``landed`` or ``reclaim``.

*Renewals cost nothing.* A held cut's key is renewed every third of its TTL (about 6 messages a minute a held cut,
both watches' pushes counted); a renewal keeps the entry's ``holder`` and ``acquired_at``
(:class:`~threetears.core.coordination.LeaseHolding`), so it is compared in memory and dropped. *A start costs one
comparison a key:* each watch first replays every key's latest, compared in memory; nothing is called unless a note is
above what the consumer holds. *A reconnect loses nothing:* the NATS layer's watch catches up after every reconnect
(each key's latest redelivered, a key gone in the gap reported removed). *No clock of its own:* no timer, poll, sleep
or TTL here; the only clock is the lease's TTL, enforced by NATS. *A disconnect ends nothing:* ``watch_prefix`` already
retries its consumer and catches up after a reconnect, and a watch that still stops while the client's connection is
lost (``KvPrefixWatching.connection_lost``) is started again when the client reconnects -- the reconnect signal's
future (``next_reconnect``, taken before each start, so a reconnect that races the failure is never missed), an event,
not a timer; after a start a claim seen held and not replayed is heard ended (the NATS watch's own catch-up covers one
consumer's life). A watch that fails while the connection lives (a refused grant, a closed client) ends
:meth:`LandedFollow.run` with that error, for the caller to treat as the pod's fault. Memory is keys and ints: the highest note heard per cut, the
holding seen per cut, the cuts skipped.

Nothing here knows who reads a page: work is caused by a data change, never by a page load.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from collections.abc import Mapping
from contextlib import aclosing
from typing import TYPE_CHECKING, Final

from threetears.core.collections.cut_claims import (
    CutClaims,
    CutKey,
    CutOutcome,
    CutPosition,
    Outcome,
    cut_lease_key,
    reaches,
)
from threetears.core.coordination.lease import LeaseHolding
from threetears.core.coordination.pod_state import state_buckets
from threetears.core.frozen_state import hashed_map, with_entry, without_entry
from threetears.nats.errors import KvConfigMismatch
from threetears.nats.kv_watch import KvKeyUpdate, KvPrefixWatching
from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter

if TYPE_CHECKING:
    from threetears.core.coordination import KVLease

__all__ = [
    "Held",
    "Landed",
    "LandedCuts",
    "LandedFollow",
    "NIGHT_SET_GROUP_BYTES",
    "Reclaim",
]

log = get_logger(__name__)

#: the landed notes' keys' leading token, so a note is never another key of the bucket it sits in (``pod-state``, or the
#: shared leases bucket where a pod has no ``pod-state``)
_LANDED_PREFIX: Final = "file-set-landed"

#: what one night-size group of sets' landed notes and set positions hold in the ``pod-state`` bucket (apart from the
#: leases since 2026-12-11: ``threetears.core.coordination.pod_state``), as the NATS server's memory store counts a
#: message (subject + headers + value + 16 bytes), so the bucket's cap is set from a number the code proves: groups
#: held at once x this, with the failed records' few keys. A group is the sets one consumer run
#: writes together: on cobalt dev, the reports product's report set, 21 sets (15 reports, 6 with their internal twin)
#: of 1,075 cuts. The arithmetic, at that shape:
#:
#: - a note, 1,075 of them, 238,380 bytes (about 222 each): the subject ``$KV.aibots-pod-state.`` + the stored key
#:   ``tool_pod-<32 hex>.file-set-landed.<category>.<set>.<report>[.internal].<state>`` (about 126), the version as
#:   decimal text (an epoch, 17), the compare-and-set header its write carries (``Nats-Expected-Last-Subject-Sequence``
#:   at a 10-digit revision, 61) and the store's 16;
#: - a set's position, 21 of them, 13,141 bytes (about 626 each): six tables' ``<incarnation>:<count>@<place>`` and
#:   the ``#named`` mark, with the same header and overhead;
#: - 251,521 bytes in all, rounded up to the next KiB here (in the leases bucket's shorter subject, 3 bytes a key
#:   less: 248,233).
#:
#: Neither is ever removed (a note lives as long as the bucket). ``test_landed_cuts``' size test builds the group from
#: the code's own keys and encoders and asserts the sum sits in the KiB under this, so a note made one byte bigger
#: (1,075 bytes a group) fails it, and so does a smaller one until this is lowered to match
NIGHT_SET_GROUP_BYTES: Final = 251_904

#: how many times an announcement writes again after a compare-and-set lost to another writer: each loss is another
#: writer's note, read again, and one at or past this version ends it; a second try nearly always lands
_ANNOUNCE_TRIES: Final = 8

#: every announcement, by what it did to the note: ``raised`` (written to this version) or ``held`` (the note was
#: already at or past it: a repair that found nothing to repair, or a race lost to a higher version)
_ANNOUNCED = counter(
    "file_set_landed_announced_total",
    description="announcements of a file-set cut's landed version, by what they did: raised (the note written to the "
    "version) or held (the note already at or past it)",
    label_names=("result",),
)


def _landed_key(cut: CutKey, prefix: str = _LANDED_PREFIX) -> str:
    """the key naming a cut's landed note, before the lease's owner scope: ``<prefix>.<set segments>.<cut>`` (the set's
    ``/`` as the key's ``.``), the shape of the cut's claim key (``cut_claims.cut_lease_key``), so two cuts never share
    one.

    :param cut: the cut
    :ptype cut: CutKey
    :param prefix: the key's leading token (``_LANDED_PREFIX``)
    :ptype prefix: str
    :return: the key
    :rtype: str
    """
    return ".".join((prefix, *cut.set_name.split("/"), cut.cut))


def _version_of(value: bytes) -> int | None:
    """a note's version, or None when its value is not one (it is then written over)."""
    try:
        version = int(value.decode("ascii"))
    except UnicodeDecodeError, ValueError:
        # NOSILENT: a value that is no version answers None: announce writes over it, and the follow logs it
        return None
    return version if version >= 0 else None


class _LandedNoteContendedError(RuntimeError):
    """an announcement lost every compare-and-set it tried: other writers kept moving the note. ``CutClaims`` logs it;
    the next claim of the cut repairs the note."""


class LandedCuts:
    """the cuts' landed notes, beside their claims: under the owner scope of the lease the claims are held under, in the
    bucket that lease keeps its lasting state in (:meth:`~threetears.core.coordination.KVLease.state_bucket`), so the
    pod's grant admits them.

    :param lease: the lease the cuts' claims are held under (``CutClaims``'s); its owner scope and its state bucket
        are the notes' (:meth:`~threetears.core.coordination.KVLease.stored_key`)
    :ptype lease: KVLease
    :param prefix: the notes' keys' leading token (``_LANDED_PREFIX``)
    :ptype prefix: str
    """

    def __init__(self, lease: KVLease, *, prefix: str = _LANDED_PREFIX) -> None:
        self._lease = lease
        self._prefix = prefix

    @property
    def lease(self) -> KVLease:
        """the lease whose owner scope and state bucket the notes live under.

        :return: the lease
        :rtype: KVLease
        """
        return self._lease

    @property
    def prefix(self) -> str:
        """the notes' keys' leading token.

        :return: the prefix
        :rtype: str
        """
        return self._prefix

    def stored_key(self, cut: CutKey) -> str:
        """the KV key a cut's note is stored under: the cut's ``<prefix>.<set segments>.<cut>``, led by the lease's owner scope.

        :param cut: the cut
        :ptype cut: CutKey
        :return: the key
        :rtype: str
        """
        return self._lease.stored_key(_landed_key(cut, self._prefix))

    async def announce(self, cut: CutKey, version: int) -> int:
        """raise the cut's note to ``version`` by compare-and-set; never lower it. One read by key, and one write when
        the note is behind (created when absent); a lost race is read again, and a note at or past ``version`` ends it.

        :param cut: the cut
        :ptype cut: CutKey
        :param version: the version the cut's listing names
        :ptype version: int
        :return: the version the note holds once this call ends, at or past ``version``
        :rtype: int
        :raises ValueError: when ``version`` is negative
        :raises _LandedNoteContendedError: when every compare-and-set lost
        """
        if version < 0:
            raise ValueError(f"a landed version is never negative, got {version}")
        bucket = await self._lease.state_bucket()
        key = self.stored_key(cut)
        value = str(version).encode("ascii")
        for _ in range(_ANNOUNCE_TRIES):
            entry = await bucket.get_entry(key=key)
            held = None if entry is None else _version_of(entry[0])
            if held is not None and held >= version:
                _ANNOUNCED.labels(result="held").inc()
                return held
            if entry is None:
                landed = await bucket.create(key=key, value=value)
            else:
                landed = await bucket.update(key=key, value=value, revision=entry[1])
            if landed is not None:
                _ANNOUNCED.labels(result="raised").inc()
                return version
        raise _LandedNoteContendedError(
            f"the landed note {key!r} lost {_ANNOUNCE_TRIES} compare-and-sets in a row to other writers; the next "
            "claim of the cut repairs it"
        )

    async def read(self, cut: CutKey) -> int | None:
        """the version the cut's note holds now: one read by key.

        :param cut: the cut
        :ptype cut: CutKey
        :return: the version, or None when the cut has no note (or its value is no version)
        :rtype: int | None
        """
        bucket = await self._lease.state_bucket()
        entry = await bucket.get_entry(key=self.stored_key(cut))
        return None if entry is None else _version_of(entry[0])


#: the version this replica holds for a cut (the one its index names), or None when it holds none
Held = Callable[[CutKey], Awaitable[int | None]]
#: a note for a cut above what this replica holds: the consumer reads that cut's listing and hands it to its index
Landed = Callable[[CutKey, int], Awaitable[None]]
#: a cut this replica skipped is handed back: its holder let go without landing what this replica wanted, so the
#: consumer claims it in its own next pass. Synchronous on purpose: it runs on the follow's task and only records the
#: cut and wakes the pass (an event, a queue's ``put_nowait``); the work is never done in it
Reclaim = Callable[[CutKey], None]

#: what a follow did, by event: ``landed`` (the consumer told of a note above what it held), ``handed_back`` (a skipped
#: cut's claim ended short of what this replica wanted and the consumer was told to claim it), ``failed`` (a cut's
#: callback or read raised; logged, the follow goes on)
_FOLLOWED = counter(
    "file_set_landed_follow_total",
    description="what a replica's follow of a file set did: landed (told the consumer of a note above what it held), "
    "handed_back (a skipped cut's claim ended short of what it wanted; the consumer's next pass claims it), failed (a "
    "cut's callback or read raised)",
    label_names=("event",),
)

#: a claim key's last message as the follow saw it: the holding, the raw value of an entry no lease wrote, or None
#: once removed
_Seen = LeaseHolding | bytes | None


class LandedFollow:
    """one replica's follow of its file sets: their landed notes and their cuts' claims, heard by push (the module's
    "The follow"). Run :meth:`run` as a task for as long as the replica holds the sets; cancel it to stop.

    **Which sets** (``sets``): one set's name, or the leading segments every followed set's name shares (a report
    set's ``<category>/<set>``, whose sets are ``<category>/<set>/<report>``); ``""`` follows every set under the
    claims' key prefix. A set is followed when its name is ``sets`` or continues it past a ``/``. Two watches in all,
    whatever the number of sets (the notes under the common prefix, the claims under it): a cut's keys carry its set's
    segments (``<prefix>.<set segments>.<cut>``, the cut the last token), so the set is read back from the key and every
    callback is given the full :class:`CutKey`, which names its set. Following one set is the case where ``sets`` is
    that set's name; a set nested under it (``<set>/<more>``) is followed too.

    **The consumer's contract** (three callbacks; the follow runs no work of the consumer's):

    - ``held(cut)``: answer the version this replica's index names for the cut (None: none). Read-only and quick; may
      be called from the follow's task at any time, also while a pass runs.
    - ``landed(cut, version)``: a note is above what ``held`` answered: read that one cut's listing and hand it to the
      index (after which ``held`` answers at least ``version``); ``claims.live(cut, with_times=)`` reads it, so the
      consumer needs no listing of its own. May raise: that cut fails loudly, the follow goes on.
    - ``reclaim(cut)``: a cut this replica skipped came back: claim it in the next pass, through the same ``claims``,
      with that pass's ``advance`` and wanted position. Called once per ended claim that did not land what the skip
      wanted, from the follow's task; it must not block, await or do the work (record the cut, wake the pass).
    - The claims must be the ones the passes run (``CutClaims(..., landed=LandedCuts(lease))``), so every skip is
      pushed to the follow as it ends (``CutClaims.on_outcome``).

    :param claims: this replica's claims (the ones its own passes run), announcing to their notes
        (``CutClaims(..., landed=LandedCuts(lease))``)
    :ptype claims: CutClaims
    :param sets: the set followed, or the leading segments of every set followed (``""``: every set)
    :ptype sets: str
    :param held: the version this replica holds for a cut (:data:`Held`)
    :ptype held: Held
    :param landed: told of a note above what this replica holds (:data:`Landed`)
    :ptype landed: Landed
    :param reclaim: told of a skipped cut whose claim ended short of what this replica wanted (:data:`Reclaim`)
    :ptype reclaim: Reclaim
    :raises ValueError: when ``claims`` announce no notes, or ``sets`` has an empty segment
    """

    def __init__(self, claims: CutClaims, sets: str, *, held: Held, landed: Landed, reclaim: Reclaim) -> None:
        notes = claims.landed
        if notes is None:
            raise ValueError(
                "a landed follow hears the notes its claims announce: build the claims with "
                "CutClaims(lease, ..., landed=LandedCuts(lease))"
            )
        segments = tuple(sets.split("/")) if sets else ()
        if not all(segments):
            raise ValueError(f"a followed set's leading segments are plain and '/'-joined, got {sets!r}")
        self._claims = claims
        self._notes = notes
        self._sets = sets
        self._segments = segments
        self._held = held
        self._landed = landed
        self._reclaim = reclaim
        self._claim_prefix = claims.lease.stored_key(".".join((claims.key_prefix, *segments))) + "."
        self._note_prefix = notes.lease.stored_key(".".join((notes.prefix, *segments))) + "."
        self._own = claims.lease.pod_id
        # keys and small values only: the highest note heard per cut, the last claim message seen per cut, and per cut
        # skipped the position the skip wanted (one per cut, so all three grow with the sets' cuts, never with time).
        # Each a read-only snapshot replaced whole (threetears.core.frozen_state); a HashedMap, as they grow with cuts
        self._heard: Mapping[CutKey, int] = hashed_map()
        self._seen: Mapping[CutKey, _Seen] = hashed_map()
        self._skipped: Mapping[CutKey, CutPosition] = hashed_map()
        # the cuts being settled (their claim's end read against what was wanted), and those whose claim may have ended
        # meanwhile
        self._busy: frozenset[CutKey] = frozenset()
        self._recheck: frozenset[CutKey] = frozenset()
        self._tasks: frozenset[asyncio.Task[None]] = frozenset()
        # the watches that have replayed every key's latest since the follow started, by label (``_CLAIMS`` and one
        # per bucket the notes are watched in), and every label the follow runs
        self._caught_up: frozenset[str] = frozenset()
        self._watches: frozenset[str] = frozenset({_CLAIMS, _notes_label(0)})
        self._running = False
        # hooked at construction, not in run(), so a skip pushed before run() is recorded (settled at the catch-up)
        self._unhook = claims.on_outcome(self._claimed)

    def close(self) -> None:
        """stop hearing the claims' outcomes (``CutClaims.on_outcome``'s remover), for a follow given up for good
        while its claims live on; cancel :meth:`run` first. Called again, nothing.

        :return: nothing
        :rtype: None
        """
        self._unhook()

    @property
    def sets(self) -> str:
        """the set followed, or the leading segments of every set followed (``""``: every set).

        :return: the sets
        :rtype: str
        """
        return self._sets

    def follows(self, set_name: str) -> bool:
        """whether ``set_name`` is one of the sets followed: ``sets`` itself, or a name continuing it past a ``/``.

        :param set_name: a file set's name
        :ptype set_name: str
        :return: True when followed
        :rtype: bool
        """
        return not self._sets or set_name == self._sets or set_name.startswith(f"{self._sets}/")

    @property
    def caught_up(self) -> bool:
        """whether both watches have replayed every key's latest since the follow started: from then on every change
        is heard as it happens.

        :return: True once caught up
        :rtype: bool
        """
        return self._caught_up == self._watches

    async def run(self) -> None:
        """follow the sets until cancelled: every watch (the claims, and the notes in each bucket the state is kept
        in), each resumed on the client's reconnect when it stops with the connection lost (the module says how). An
        ended ``run()`` is a fault: the consumer fails loudly.

        :return: nothing; it ends only when cancelled, or raises
        :rtype: None
        :raises TypeError: when the leases bucket cannot watch a prefix (a bucket handle that is not 3tears' own)
        :raises KvConfigMismatch: when the leases bucket places no limit markers, so a dead holder's expired claim
            would never be heard
        :raises Exception: what a watch raised while the connection lived (a refused grant, a closed client): no
            reconnect mends it
        """
        claims = await self._watching(self._claims.lease, await self._claims.lease.bucket())
        # the notes in every bucket they are kept in: the pod-state bucket, and the leases bucket an old pod still
        # writes them to while pods move over (``pod_state.state_buckets``); one bucket otherwise
        notes = [
            await self._watching(self._notes.lease, bucket)
            for bucket in state_buckets(await self._notes.lease.state_bucket())
        ]
        await self._markers_on(claims, self._claims.lease)
        self._watches = frozenset({_CLAIMS, *(_notes_label(at) for at in range(len(notes)))})
        self._running = True
        try:
            async with asyncio.TaskGroup() as group:
                for at, bucket in enumerate(notes):
                    group.create_task(self._follow(bucket, self._note_prefix, self._on_note, _notes_label(at)))
                group.create_task(self._follow(claims, self._claim_prefix, self._on_claim, _CLAIMS))
        except ExceptionGroup as ended:
            # one watch's fault ends both; raised as itself, so the caller sees the watch's error, not a group
            raise ended.exceptions[0] from None
        finally:
            self._running = False
            self._caught_up = frozenset()
            tasks = tuple(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _watching(lease: KVLease, bucket: object) -> KvPrefixWatching:
        if not isinstance(bucket, KvPrefixWatching):
            raise TypeError(
                f"the leases bucket {lease.bucket_name!r} cannot watch a prefix ({type(bucket).__name__} has no "
                "watch_prefix): open it through threetears.nats (NatsClient.kv_bucket / ensure_kv_bucket), whose "
                "bucket handle watches one"
            )
        return bucket

    @staticmethod
    async def _markers_on(bucket: KvPrefixWatching, lease: KVLease) -> None:
        """refuse a leases bucket without the server's limit markers, at the start: a dead holder's claim then lapses
        under its per-key TTL with no message, the follow is never told, and the cut waits for the next data change.
        Checked here, not only where the bucket is declared (the declarer already refuses a server that drops the
        setting): a process that only binds the bucket reads its stream's configuration with the bind's own
        ``STREAM.INFO``, which every KV grant carries, so the refusal is in 3tears, not left to each consumer."""
        if await bucket.limit_marker_ttl() is None:
            raise KvConfigMismatch(
                f"the leases bucket {lease.bucket_name!r} places no limit markers, so a claim that expires under a "
                "dead holder leaves no message and no replica following the set is told: its declarer (the hub) must "
                "declare it with ensure_kv_bucket(..., subject_delete_marker_ttl=<at least 1 s>) on NATS server "
                "2.11+; a declaration only turns them on, so redeclaring the live bucket is enough"
            )

    async def _follow(
        self,
        bucket: KvPrefixWatching,
        prefix: str,
        heard: Callable[[CutKey, KvKeyUpdate], Awaitable[None]],
        label: str,
    ) -> None:
        """one watch for as long as the follow runs. A watch that fails (or ends) while the connection is lost is
        started again when the client reconnects; any other failure is raised, ending :meth:`run`. After a start, a cut
        seen before and not redelivered by the time the watch has caught up is heard as removed (the watch's own
        catch-up covers only one consumer's life)."""
        while True:
            # taken BEFORE the watch starts, as the key watch takes its own: a reconnect at any moment of this watch's
            # life resolves it, so a failure that races the reconnect is restarted at once, never left waiting
            reconnect = bucket.next_reconnect()
            replayed: set[CutKey] | None = set()
            try:
                # sender-posture: own-consumer -- a note or claim counts only through the KV prefix watch, which takes
                # an update only with its own consumer's ack reply
                async with aclosing(bucket.watch_prefix(prefix=prefix)) as watch:
                    async for update in watch:
                        if update is None:
                            if replayed is not None:
                                await self._gone_unseen(label, replayed, heard)
                                replayed = None
                            self._caught_up = self._caught_up | {label}
                            if label == _CLAIMS:
                                self._skips_unseen()
                            continue
                        cut = _cut_of(update.key, prefix, self._segments)
                        if cut is None:
                            continue
                        if replayed is not None:
                            replayed.add(cut)
                        await heard(cut, update)
            except asyncio.CancelledError:
                raise
            # prawduct:allow prawduct/broad-except -- a watch that fails with the connection lost resumes on the
            # reconnect; any other failure is raised, ending run()
            except Exception as exc:  # noqa: BLE001
                self._caught_up = self._caught_up - {label}
                if reconnect is None or not _resumable(bucket, reconnect):
                    raise
                contain(exc, log=log, what=_RESUMING, extra={"sets": self._sets, "prefix": prefix})
                await asyncio.wait({reconnect})
                continue
            # the watch ended on its own, which a prefix watch never does while its connection lives
            self._caught_up = self._caught_up - {label}
            if reconnect is None or not _resumable(bucket, reconnect):
                raise RuntimeError(f"landed follow: the watch of {prefix!r} ended while its connection lives")
            log.warning(_RESUMING, extra={"extra_data": {"sets": self._sets, "prefix": prefix}})
            await asyncio.wait({reconnect})

    async def _gone_unseen(
        self, label: str, replayed: set[CutKey], heard: Callable[[CutKey, KvKeyUpdate], Awaitable[None]]
    ) -> None:
        """a restarted watch caught up: each claim seen held before and not replayed went while it was down."""
        if label != _CLAIMS:
            return
        for cut in sorted(set(self._seen) - replayed, key=_order):
            if self._seen[cut] is not None:
                key = self._claims.lease.stored_key(cut_lease_key(cut, self._claims.key_prefix))
                await heard(cut, KvKeyUpdate(key=key, value=None, revision=0))

    def _skips_unseen(self) -> None:
        """the claims watch caught up (its first replay, and again after every restart or reconnect catch-up): each
        skip whose claim it does not show held is settled, its claim key read first (one keyed read). WHY: a skip
        pushed before :meth:`run` was running was recorded and never started (there was no task to start it on), and
        when its holder also let go before the replay, the replay never shows the key and no end is pushed: without
        this the skip waited forever and no ``reclaim`` came. The key is read, not taken as ended, because a holding
        made after the watch started may still be on its way behind the catch-up; a cut found held waits for its end
        to be pushed. Bounded by the cuts skipped, and caused by a watch's start, never by a page load."""
        for cut in sorted(self._skipped, key=_order):
            if self._seen.get(cut) is None:
                self._start(cut, check=True)

    async def _on_note(self, cut: CutKey, update: KvKeyUpdate) -> None:
        """a note: compared in memory with the highest heard, then with what the consumer holds; the consumer told
        only of a note above it. A fault in this cut's callbacks fails this cut, loudly, and the follow goes on."""
        if update.value is None:
            # a note gone (a NATS restart wiped the bucket): nothing landed; the next claim that finds the cut current
            # puts it back
            return
        version = _version_of(update.value)
        if version is None:
            log.error(
                "landed follow: a landed note holds no version; ignored",
                extra={"extra_data": {"set": cut.set_name, "cut": cut.cut, "key": update.key}},
            )
            return
        if version <= self._heard.get(cut, -1):
            return
        try:
            held = await self._held(cut)
            if held is None or held < version:
                await self._landed(cut, version)
                _FOLLOWED.labels(event="landed").inc()
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- one cut's callback must not stop the follow of the others
            _FOLLOWED.labels(event="failed").inc()
            contain(
                exc,
                log=log,
                what="landed follow: the consumer's landed callback failed for this cut; the follow goes on",
                extra={"set": cut.set_name, "cut": cut.cut, "version": version},
            )
            return
        self._heard = with_entry(self._heard, cut, version)

    async def _on_claim(self, cut: CutKey, update: KvKeyUpdate) -> None:
        """a claim message: a renewal (the same holding) or a new holder is only recorded; a removal of another
        replica's holding of a cut this replica skipped settles the cut."""
        before = self._seen.get(cut)
        if update.value is not None:
            holding = LeaseHolding.of(update.value)
            self._seen = with_entry(self._seen, cut, update.value if holding is None else holding)
            return
        self._seen = with_entry(self._seen, cut, None)
        if before is None or cut not in self._skipped:
            return
        if isinstance(before, LeaseHolding) and before.holder == self._own:
            return
        self._start(cut, check=False)

    def _claimed(self, outcome: CutOutcome) -> None:
        """every claim's outcome, as it ends (``CutClaims.on_outcome``): a skip is remembered with what it wanted, and
        when the follow has not seen the holding that was skipped, its claim key is read once: it may already have
        ended. Any other outcome means this replica held the cut, so it is not skipped. A skip pushed before
        :meth:`run` is running is only recorded here, and settled at the claims watch's catch-up
        (:meth:`_skips_unseen`). A cut of a set not followed is ignored."""
        cut = outcome.cut
        if not self.follows(cut.set_name):
            return
        if outcome.outcome is not Outcome.HELD_ELSEWHERE or outcome.wanted is None:
            self._skipped = without_entry(self._skipped, cut)
            return
        self._skipped = with_entry(self._skipped, cut, outcome.wanted)
        if self._seen.get(cut) is None:
            # the follow has not seen the holding that was skipped (its message is still on the way, or it ended
            # before this claim's answer arrived): its key is read once
            self._start(cut, check=True)

    def _start(self, cut: CutKey, *, check: bool) -> None:
        """settle the cut (after reading its claim key, with ``check``), unless that is running: then a checked one
        runs once that one ends, since the claim it found held may end meanwhile."""
        if not self._running:
            return
        if cut in self._busy:
            self._recheck = self._recheck | {cut}
            return
        self._busy = self._busy | {cut}
        task = asyncio.create_task(self._settle(cut, check), name=f"landed-follow:{cut.set_name}/{cut.cut}")
        self._tasks = self._tasks | {task}
        task.add_done_callback(self._settled)

    def _settled(self, task: asyncio.Task[None]) -> None:
        """forget a settling task once it is done.

        :param task: the task
        :ptype task: asyncio.Task[None]
        :return: nothing
        :rtype: None
        """
        self._tasks = self._tasks - {task}

    async def _settle(self, cut: CutKey, check: bool) -> None:
        """a skipped cut whose claim ended (or may have): handed back to the consumer (``reclaim``) unless the holder
        landed what the skip wanted. With ``check`` (the end was not heard, only possible), its key is read first (one
        keyed read): a cut still held waits for the end to be pushed. A fault fails this cut, loudly; the consumer's
        next pass, a data change's, claims it again."""
        try:
            if check and not await self._free(cut):
                return
            wanted = self._skipped.get(cut)
            if wanted is None:
                return
            landed = await self._landed_as_wanted(cut, wanted)
            if self._skipped.get(cut) is not wanted:
                # the consumer's own pass claimed the cut meanwhile (held it, or skipped it again): its outcome rules
                return
            self._skipped = without_entry(self._skipped, cut)
            if landed:
                # the holder landed it: the note's own push runs ``landed``, nothing is handed back
                return
            self._reclaim(cut)
            _FOLLOWED.labels(event="handed_back").inc()
            log.info(
                "landed follow: a skipped cut's claim ended short of what this replica wanted; handed back",
                extra={"extra_data": {"set": cut.set_name, "cut": cut.cut}},
            )
        except asyncio.CancelledError:
            raise
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- one cut's fault must not stop the follow of the others
            _FOLLOWED.labels(event="failed").inc()
            contain(
                exc,
                log=log,
                what="landed follow: settling a skipped cut's ended claim failed; the next pass claims it again",
                extra={"set": cut.set_name, "cut": cut.cut},
            )
        finally:
            self._busy = self._busy - {cut}
            if cut in self._recheck:
                self._recheck = self._recheck - {cut}
                if cut in self._skipped:
                    self._start(cut, check=True)

    async def _landed_as_wanted(self, cut: CutKey, wanted: CutPosition) -> bool:
        """whether the holder landed what the skip wanted: the cut's listing reaches ``wanted`` (one read of its
        ``live.json``) and its note names that listed version (the note heard, else one read by key; a holder that
        listed and died before it announced leaves the note behind, so the cut is handed back and the next claim
        repairs it)."""
        standing, version = await self._claims.listed(cut)
        if version is None or not reaches(standing, wanted):
            return False
        if self._heard.get(cut, -1) >= version:
            return True
        note = await self._notes.read(cut)
        return note is not None and note >= version

    async def _free(self, cut: CutKey) -> bool:
        """whether the cut's claim key holds nothing now: one read by key."""
        bucket = await self._claims.lease.bucket()
        key = self._claims.lease.stored_key(cut_lease_key(cut, self._claims.key_prefix))
        return await bucket.get_entry(key=key) is None


#: the claims watch's label (``LandedFollow._caught_up``)
_CLAIMS: Final = "claims"


def _notes_label(at: int) -> str:
    """the label of the notes watch in the ``at``-th bucket the notes are kept in (0: the pod-state bucket, or the one
    bucket; 1: the leases bucket while pods move over)."""
    return f"notes-{at}"


#: what the follow logs when a watch stopped with the connection lost
_RESUMING: Final = "landed follow: a watch stopped with the connection lost; it resumes when the client reconnects"


def _resumable(bucket: KvPrefixWatching, reconnect: asyncio.Future[None]) -> bool:
    """whether a watch that stopped is mended by a reconnect: one came during its life (``reconnect`` done, so it is
    started again at once), or the connection is down and one will come. Connected, or closed for good, nothing will:
    no timer of this module's waits that out. The follow waits with ``asyncio.wait``, which never cancels the shared
    future, even when the follow's own task is."""
    return reconnect.done() or bucket.connection_lost


def _cut_of(key: str, prefix: str, segments: tuple[str, ...]) -> CutKey | None:
    """the cut a key under ``prefix`` names, read back from the key (``<prefix>.<set segments>.<cut>``,
    :func:`~threetears.core.collections.cut_claims.cut_lease_key`, :func:`_landed_key`): the last token is the cut,
    the tokens between the follow's prefix and it continue the set's name after ``segments`` (the follow's leading
    segments). None for a key not under ``prefix``, with an empty token, or naming no set."""
    if not key.startswith(prefix):
        return None
    *inner, cut = key[len(prefix) :].split(".")
    set_segments = (*segments, *inner)
    if not cut or not set_segments or not all(set_segments):
        return None
    return CutKey("/".join(set_segments), cut)


def _order(cut: CutKey) -> tuple[str, str]:
    """a cut's place in a sorted walk (by set, then cut), so a catch-up settles cuts in the same order every time."""
    return cut.set_name, cut.cut
