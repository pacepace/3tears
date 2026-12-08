"""a cut's landed version, announced in NATS, and the replicas that hear it: the change-broadcast half of "file sets that
follow a copy", beside the claim (:mod:`~threetears.core.collections.cut_claims`).

**Why.** One replica claims a cut and writes its next file; every other replica that skipped the cut
(``Outcome.HELD_ELSEWHERE``) holds an index naming the cut's old chain. Nothing told it the holder had landed, and
nothing told it when a holder failed or died, so it learned only at its own next move, and a quiet set never moved it
(the owner's decision of 2026-12-08: announce on the change-broadcast system, watch the claim, all of it in 3tears on its
existing key-watch, lease and claim parts, nothing in the consumer).

**The note** (:class:`LandedCuts`): one in-memory NATS key per cut, beside its claim under the same lease's grant
(:meth:`~threetears.core.coordination.KVLease.stored_key`; ``<prefix>.<set segments>.<cut>``), holding the version the cut's listing
names. It only rises: :meth:`LandedCuts.announce` raises it by compare-and-set, never lowers it, and a lost race to a
higher value is success. ``CutClaims(..., landed=)`` announces under the lease, after the listing is read again and
confirms the advance (``Outcome.ADVANCED``) and before the lease is released, so a replica that hears the claim end has
already been pushed the note; and repairs it on ``Outcome.CURRENT`` (the holder that listed the version died before it
announced, or NATS lost the note), from the listing it read under the lease. A note is a key and an int: no TTL (it
lives as long as the bucket; a lost one is put back by the next claim of the cut that finds it current).

**The follow** (:class:`LandedFollow`): one object a replica runs per set it holds, over two prefix watches in the
leases bucket (``NatsKvBucket.watch_prefix``: the set's landed notes, and the set's claims). It calls the consumer back:

- ``landed(cut, version)`` when a note is above the version the consumer says it holds (``held(cut)``): the consumer
  reads that one cut's listing and hands it to its index. 3tears reads no file for it.
- when a claim of a cut THIS replica skipped ends -- released (a purge marker), lapsed under a dead holder (the server's
  ``MaxAge`` marker; ``CutClaims`` requires expiring keys), or gone across a reconnect -- 3tears takes the cut over
  itself: it asks the consumer for the position its copy holds for the cut (``wanted(cut)``; None: no longer wanted)
  and runs the same ``CutClaims.claim`` the consumer's own pass runs (claimed: the listing read again, CURRENT or the
  consumer's ``advance``; held by another again: skipped again). The decision to take over is 3tears', not the
  consumer's. A holder that died after listing and before announcing is found CURRENT, the note repaired, and the
  ``landed`` path runs from that note.

Which cuts this replica skipped is pushed to the follow by the claims themselves (``CutClaims.on_outcome``), at the
claim's end, so a release that lands before the consumer's own pass ends is not missed; when the follow has not yet
seen the holding it skipped, it reads that one claim key (a keyed read) and takes the cut over if it is already free.

*Renewals cost nothing.* A held cut's key is renewed every third of its TTL (about 6 messages a minute a held cut,
both watches' pushes counted); a renewal keeps the entry's ``holder`` and ``acquired_at``
(:class:`~threetears.core.coordination.LeaseHolding`), so it is compared in memory and dropped. *A start costs one
comparison a key:* each watch first replays every key's latest, compared in memory; nothing is called unless a note is
above what the consumer holds. *A reconnect loses nothing:* the NATS layer's watch catches up after every reconnect
(each key's latest redelivered, a key gone in the gap reported removed). *No clock of its own:* no timer, poll, sleep
or TTL here; the only clock is the lease's TTL, enforced by NATS. A watch that fails is started again at once, as
``TableFollower`` starts its watches again, and after a start a claim seen held and not replayed is heard ended (the
NATS watch's own catch-up covers one consumer's life). ``watch_prefix`` already retries its consumer and catches up
after a reconnect, so a watch fails only on a closed connection or a server that keeps ending it: a watch started
again that fails before it hears anything ends the follow, raised from :meth:`LandedFollow.run` for the caller's
supervisor, rather than waiting on a timer of its own. Memory is keys and ints: the highest note heard per cut, the
holding seen per cut, the cuts skipped.

Nothing here knows who reads a page: work is caused by a data change, never by a page load.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from typing import TYPE_CHECKING, Final

from threetears.core.collections.cut_claims import CutClaims, CutKey, CutOutcome, CutPosition, Outcome, cut_lease_key
from threetears.core.coordination.lease import LeaseHolding
from threetears.nats.kv_watch import KvKeyUpdate, KvPrefixWatching
from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter

if TYPE_CHECKING:
    from threetears.core.coordination import KVLease

__all__ = [
    "LANDED_PREFIX",
    "Held",
    "Landed",
    "LandedCuts",
    "LandedFollow",
    "LandedNoteContendedError",
    "Wanted",
]

log = get_logger(__name__)

#: the landed notes' keys' leading token, so a note is never a lease's key in the shared leases bucket it sits in
LANDED_PREFIX: Final = "file-set-landed"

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


def _landed_key(cut: CutKey, prefix: str = LANDED_PREFIX) -> str:
    """the key naming a cut's landed note, before the lease's owner scope: ``<prefix>.<set segments>.<cut>`` (the set's
    ``/`` as the key's ``.``), the shape of the cut's claim key (``cut_claims.cut_lease_key``), so two cuts never share
    one.

    :param cut: the cut
    :ptype cut: CutKey
    :param prefix: the key's leading token (:data:`LANDED_PREFIX`)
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


class LandedNoteContendedError(RuntimeError):
    """an announcement lost every compare-and-set it tried: other writers kept moving the note. ``CutClaims`` logs it;
    the next claim of the cut repairs the note."""


class LandedCuts:
    """the cuts' landed notes, beside their claims: in the bucket of the lease the claims are held under, under the same
    owner scope, so the pod's grant on the bucket admits them and a replica watching the set watches one bucket.

    :param lease: the lease the cuts' claims are held under (``CutClaims``'s); its bucket and owner scope are the
        notes' (:meth:`~threetears.core.coordination.KVLease.stored_key`)
    :ptype lease: KVLease
    :param prefix: the notes' keys' leading token (:data:`LANDED_PREFIX`)
    :ptype prefix: str
    """

    def __init__(self, lease: KVLease, *, prefix: str = LANDED_PREFIX) -> None:
        self._lease = lease
        self._prefix = prefix

    @property
    def lease(self) -> KVLease:
        """the lease whose bucket and owner scope the notes live under.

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
        :raises LandedNoteContendedError: when every compare-and-set lost
        """
        if version < 0:
            raise ValueError(f"a landed version is never negative, got {version}")
        bucket = await self._lease.bucket()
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
        raise LandedNoteContendedError(
            f"the landed note {key!r} lost {_ANNOUNCE_TRIES} compare-and-sets in a row to other writers; the next "
            "claim of the cut repairs it"
        )


#: the version this replica holds for a cut (the one its index names), or None when it holds none
Held = Callable[[CutKey], Awaitable[int | None]]
#: a note for a cut above what this replica holds: the consumer reads that cut's listing and hands it to its index
Landed = Callable[[CutKey, int], Awaitable[None]]
#: the position this replica's copy holds for a cut it skipped, which the cut's files should reach; None when it no
#: longer wants the cut brought anywhere (nothing is claimed then)
Wanted = Callable[[CutKey], Awaitable[CutPosition | None]]

#: how many times in a row a watch may fail with nothing heard between before the follow ends: the first failure is
#: started again at once (a consumer the server ended); a second with nothing heard since is a closed connection or a
#: server that keeps refusing, which no restart here mends and no timer of this module's should wait out
_FAILURES_TO_END: Final = 2

#: what a follow did, by event: ``landed`` (the consumer told of a note above what it held), ``claimed`` (a skipped
#: cut's claim ended and the follow claimed it), ``failed`` (a cut's callback or claim raised; logged, the follow goes on)
_FOLLOWED = counter(
    "file_set_landed_follow_total",
    description="what a replica's follow of a file set did: landed (told the consumer of a note above what it held), "
    "claimed (a skipped cut's claim ended and it claimed the cut), failed (a cut's callback or claim raised)",
    label_names=("event",),
)

#: a claim key's last message as the follow saw it: the holding, the raw value of an entry no lease wrote, or None
#: once removed
_Seen = LeaseHolding | bytes | None


class LandedFollow:
    """one replica's follow of one file set: its landed notes and its cuts' claims, heard by push (the module's "The
    follow"). Run :meth:`run` as a task for as long as the replica holds the set; cancel it to stop.

    :param claims: this replica's claims (the ones its own passes run), announcing to their notes
        (``CutClaims(..., landed=LandedCuts(lease))``); a skipped cut is taken over through them
    :ptype claims: CutClaims
    :param set_name: the file set followed
    :ptype set_name: str
    :param held: the version this replica holds for a cut (:data:`Held`)
    :ptype held: Held
    :param landed: told of a note above what this replica holds (:data:`Landed`)
    :ptype landed: Landed
    :param wanted: the position this replica's copy holds for a cut it skipped (:data:`Wanted`)
    :ptype wanted: Wanted
    :raises ValueError: when ``claims`` announce no notes
    """

    def __init__(self, claims: CutClaims, set_name: str, *, held: Held, landed: Landed, wanted: Wanted) -> None:
        notes = claims.landed
        if notes is None:
            raise ValueError(
                "a landed follow hears the notes its claims announce: build the claims with "
                "CutClaims(lease, ..., landed=LandedCuts(lease))"
            )
        self._claims = claims
        self._notes = notes
        self._set = set_name
        self._held = held
        self._landed = landed
        self._wanted = wanted
        segments = set_name.split("/")
        self._claim_prefix = claims.lease.stored_key(".".join((claims.key_prefix, *segments))) + "."
        self._note_prefix = notes.lease.stored_key(".".join((notes.prefix, *segments))) + "."
        self._own = claims.lease.pod_id
        # keys and ints only: the highest note heard per cut, the last claim message seen per cut, the cuts skipped
        self._heard: dict[str, int] = {}
        self._seen: dict[str, _Seen] = {}
        self._skipped: set[str] = set()
        # the cuts with a take-over (or a check of their claim) running, and those whose claim may have ended meanwhile
        self._busy: set[str] = set()
        self._again: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._caught_up: set[str] = set()
        self._running = False
        claims.on_outcome(self._claimed)

    @property
    def caught_up(self) -> bool:
        """whether both watches have replayed every key's latest since the follow started: from then on every change
        is heard as it happens.

        :return: True once caught up
        :rtype: bool
        """
        return self._caught_up == {self._claim_prefix, self._note_prefix}

    async def run(self) -> None:
        """follow the set until cancelled: both watches, each started again at once when it fails (the module says
        how).

        :return: nothing; it ends only when cancelled, or raises
        :rtype: None
        :raises TypeError: when the leases bucket cannot watch a prefix (a bucket handle that is not 3tears' own)
        :raises KvError: when a watch started again fails before it hears anything (a closed NATS connection)
        """
        claims = await self._watching(self._claims.lease)
        notes = await self._watching(self._notes.lease)
        self._running = True
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(self._follow(notes, self._note_prefix, self._on_note))
                group.create_task(self._follow(claims, self._claim_prefix, self._on_claim))
        finally:
            self._running = False
            self._caught_up = set()
            tasks = tuple(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _watching(lease: KVLease) -> KvPrefixWatching:
        bucket = await lease.bucket()
        if not isinstance(bucket, KvPrefixWatching):
            raise TypeError(
                f"the leases bucket {lease.bucket_name!r} cannot watch a prefix ({type(bucket).__name__} has no "
                "watch_prefix): open it through threetears.nats (NatsClient.kv_bucket / ensure_kv_bucket), whose "
                "bucket handle watches one"
            )
        return bucket

    async def _follow(
        self, bucket: KvPrefixWatching, prefix: str, heard: Callable[[str, KvKeyUpdate], Awaitable[None]]
    ) -> None:
        """one watch, started again at once when it fails; a second failure with nothing heard between is raised. After
        a start, a cut seen before and not redelivered by the time the watch has caught up is heard as removed (the
        watch's own catch-up covers only one consumer's life)."""
        failures = 0
        while True:
            replayed: set[str] | None = set()
            try:
                async with aclosing(bucket.watch_prefix(prefix=prefix)) as watch:
                    async for update in watch:
                        failures = 0
                        if update is None:
                            if replayed is not None:
                                await self._gone_unseen(prefix, replayed, heard)
                                replayed = None
                            self._caught_up.add(prefix)
                            continue
                        name = _cut_of(update.key, prefix)
                        if name is None:
                            continue
                        if replayed is not None:
                            replayed.add(name)
                        await heard(name, update)
            except asyncio.CancelledError:
                raise
            # prawduct:allow prawduct/broad-except -- a watch that fails is started again once, and raised on a second
            # failure with nothing heard between
            except Exception as exc:  # noqa: BLE001
                self._caught_up.discard(prefix)
                failures += 1
                if failures >= _FAILURES_TO_END:
                    raise
                contain(
                    exc,
                    log=log,
                    what="landed follow: a watch failed; starting it again",
                    extra={"set": self._set, "prefix": prefix},
                )
                continue
            # the watch ended on its own, which a prefix watch never does while its connection lives
            self._caught_up.discard(prefix)
            failures += 1
            if failures >= _FAILURES_TO_END:
                raise RuntimeError(f"landed follow: the watch of {prefix!r} ended twice with nothing heard between")
            log.warning(
                "landed follow: a watch ended; starting it again",
                extra={"extra_data": {"set": self._set, "prefix": prefix}},
            )

    async def _gone_unseen(
        self, prefix: str, replayed: set[str], heard: Callable[[str, KvKeyUpdate], Awaitable[None]]
    ) -> None:
        """a restarted watch caught up: each claim seen held before and not replayed went while it was down."""
        if prefix != self._claim_prefix:
            return
        for name in sorted(set(self._seen) - replayed):
            if self._seen[name] is not None:
                await heard(name, KvKeyUpdate(key=f"{prefix}{name}", value=None, revision=0))

    def _cut(self, name: str) -> CutKey:
        return CutKey(self._set, name)

    async def _on_note(self, name: str, update: KvKeyUpdate) -> None:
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
                extra={"extra_data": {"set": self._set, "cut": name, "key": update.key}},
            )
            return
        if version <= self._heard.get(name, -1):
            return
        cut = self._cut(name)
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
                extra={"set": self._set, "cut": name, "version": version},
            )
            return
        self._heard[name] = version

    async def _on_claim(self, name: str, update: KvKeyUpdate) -> None:
        """a claim message: a renewal (the same holding) or a new holder is only recorded; a removal of another
        replica's holding of a cut this replica skipped starts the take-over."""
        before = self._seen.get(name)
        if update.value is not None:
            holding = LeaseHolding.of(update.value)
            self._seen[name] = update.value if holding is None else holding
            return
        self._seen[name] = None
        if before is None or name not in self._skipped:
            return
        if isinstance(before, LeaseHolding) and before.holder == self._own:
            return
        self._start(name, check=False)

    def _claimed(self, outcome: CutOutcome) -> None:
        """every claim's outcome, as it ends (``CutClaims.on_outcome``): a skip is remembered, and when the follow has
        not seen the holding that was skipped, its claim key is read once: it may already have ended. Any other outcome
        means this replica held the cut, so it is not skipped."""
        if outcome.cut.set_name != self._set:
            return
        name = outcome.cut.cut
        if outcome.outcome is not Outcome.HELD_ELSEWHERE:
            self._skipped.discard(name)
            return
        self._skipped.add(name)
        if self._seen.get(name) is None:
            # the follow has not seen the holding that was skipped (its message is still on the way, or it ended
            # before this claim's answer arrived): its key is read once
            self._start(name, check=True)

    def _start(self, name: str, *, check: bool) -> None:
        """the cut's take-over (after reading its claim key, with ``check``), unless one is running: then a checked one
        runs once that one ends, since the claim it found held may end meanwhile."""
        if not self._running:
            return
        if name in self._busy:
            self._again.add(name)
            return
        self._busy.add(name)
        task = asyncio.create_task(self._take_over(name, check), name=f"landed-follow:{self._set}/{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _take_over(self, name: str, check: bool) -> None:
        """a skipped cut whose claim ended (or may have): claimed through the same ``CutClaims`` path a pass runs, for
        the position the consumer's copy holds now. With ``check`` (the end was not heard, only possible), its key is
        read first (one keyed read): a cut still held waits for the end to be pushed. A fault fails this cut, loudly."""
        cut = self._cut(name)
        try:
            if check and not await self._free(cut):
                return
            wanted = await self._wanted(cut)
            if wanted is None:
                self._skipped.discard(name)
                return
            outcome = await self._claims.claim(cut, wanted)
            _FOLLOWED.labels(event="claimed").inc()
            log.info(
                "landed follow: a skipped cut's claim ended; claimed it",
                extra={"extra_data": {"set": self._set, "cut": name, "outcome": outcome.outcome.value}},
            )
        except asyncio.CancelledError:
            raise
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- one cut's take-over must not stop the follow of the others
            _FOLLOWED.labels(event="failed").inc()
            contain(
                exc,
                log=log,
                what="landed follow: taking over a skipped cut failed; a later pass or claim end tries it again",
                extra={"set": self._set, "cut": name},
            )
        finally:
            self._busy.discard(name)
            if name in self._again:
                self._again.discard(name)
                if name in self._skipped:
                    self._start(name, check=True)

    async def _free(self, cut: CutKey) -> bool:
        """whether the cut's claim key holds nothing now: one read by key."""
        bucket = await self._claims.lease.bucket()
        key = self._claims.lease.stored_key(cut_lease_key(cut, self._claims.key_prefix))
        return await bucket.get_entry(key=key) is None


def _cut_of(key: str, prefix: str) -> str | None:
    """the cut a key under ``prefix`` names: the one token after it, or None (a key of a longer set's name, whose
    segments continue past this set's)."""
    rest = key[len(prefix) :] if key.startswith(prefix) else ""
    return rest if rest and "." not in rest else None
