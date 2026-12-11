"""who makes a cut's next file, and where the cut stands: the claim, and several cuts at once. The third stage of
"file sets that follow a copy".

The unit of work is one cut of a file set. Any process can make a cut's files; one claims a cut and the others skip it
without doing the work.

**The claim is the 3tears lease** (:meth:`threetears.core.coordination.KVLease.hold`) on a key naming the cut
(:func:`cut_lease_key`), taken without waiting. A pod that does not get it does nothing for that cut: it reads no
position, no key, no copy, and runs no worker job. The holder, once it holds the lease, reads where the cut stands again
(another pod may have advanced it between the moment this pod saw the cut behind and the moment it took the lease),
does nothing when the listing already reaches the position its copy holds, and otherwise hands the cut and where it
stands to the ``advance`` callback given with that claim, which makes and lists the file and answers the position it
reached.
Then it reads the listing once more: the cut's listed ``reached`` must now be what the callback answered, or the
advance failed. Then it lets the lease go.

**Another replica's listing of the same version** (the owner, 2026-12-09; a dev cluster's first start). Two replicas
can each build a cut's first file at one data version: the second read "no file" under its claim, and its write found
the first's record of that version already there (the writer answers it as it stands, ``FileSetVersion.
already_existed``), listed at the first's copy positions, which differ from the second's (each copy's marks are its
own). That is not a failed advance: the cut's file exists and is current. So an advance that answers the version it
wrote (:class:`ListedAt`) and finds the listing, read again, at that same version and at or past both its answer and
the position the claim asked on every table (by token, :func:`reaches`) answers :attr:`Outcome.CURRENT`, the cut taken
over, with the listing as found: no error, nothing recorded failed, and the landed note repaired to that version as
any current claim's is. A listing of that version behind either, or of another version, is a failed advance as
before (:class:`AdvanceNotListedError`); so is any listing that differs from a bare-position answer, which names no
version.

**A cut asked to be rewritten whole** (``claim(..., rewrite=True)``, ``advance_behind(..., rewrite=)``; the owner's
ruling: a file whose page definition changed is rebuilt whole, never patched, the old file served until the new one is
whole, once a change and never a viewer). A consumer that finds a cut's files written under another definition than
its own now (columns or key: ``file_set_files.chain_unfit``, from the ``live.json`` it holds) names it; when the cut's data has not moved, its listing already reaches the position asked, and the claim would answer it
:attr:`Outcome.CURRENT` without running the work, so the old files would stand until the cut's next data move. For a
cut named so the claim runs ``advance`` even when the listing reaches ``wanted``, under the same one lease and the
same one read of the listing, and holds the answer to one rule more: the listing, read again, must name a version
above the one the claim found. A rewrite at the standing positions (the copy has not moved) is :attr:`Outcome.
ADVANCED` once the listing names the new version at them. A rewrite that leaves the listed version where it was (the
writer found that version's own full and wrote nothing, or the advance wrote nothing and answered anyway) is
:attr:`Outcome.FAILED`, :class:`AdvanceNotListedError` saying so, never an advance; and the writer itself refuses a
full at the listed version with other contents (``file_set_files.VersionListedOtherwiseError``), which fails the
claim with that error. A cut not named is claimed exactly as before: no read, no rule and no work of this added.

**A lost lease cancels the work.** The lease reports its loss (another pod took the key, or the renewals failed past
the TTL); the work is cancelled at once and the outcome says so. What the callback had not listed stays unlisted: the
3tears file-set writer lists a version only as its last step, and atomically (``file_set_files``: each file and the
version's record written under a temporary name, flushed and hard-linked to its name, which fails when the name is
taken; then ``live.json`` renamed whole over the old one). A file written but not yet named by ``live.json`` is not
listed, and the next writer of that version finds its record and lists it, or writes the version again.

**Where a cut stands** is the cut's listing on the volume, read through the 3tears writer
(:meth:`threetears.core.collections.file_sets.FileSetWriter.live_positions`: ``live.json`` alone, no data file
opened), as one of two typed answers (:data:`CutStanding`):

- :class:`NoFile`: the cut has no file at all, so it needs a full;
- :class:`Recorded`: the listing names, per source table, the writer position its newest version reaches, and the
  cut advances from there with a delta.

**What a position is, per source table** (:data:`CutPosition`): the writer's token ``{incarnation}:{N}`` and, once a
delta has reached it, the table's place in 3tears' durable delta list at that token (``delta_list.DeltaListPosition``:
the list position of the table's last record at or before the token), written as one text,
``{incarnation}:{N}@{K}`` (``delta_list.position_text``, read back by ``delta_list.RecordedPosition.parse``). Why
both: the cut's next delta is read from the list by position (``delta_list.delta_file_ranges_at``,
``ceil(R / 128) + 1`` blocks for R records, by name), whatever its age; a token alone needs a one-time search of the list for its place
(``delta_list.delta_list_position``, about ``log2(blocks)`` block reads). A full's position is the copy's token alone
(a full is made from the copy, not the list), and its next delta takes that search once. Every comparison of positions
here is by the token alone (``RecordedPosition.covers``): the list position says where the token is, never how far.

A listing without recorded positions is never written by a file set that follows a copy (every write passes
``reached=``), so one is an error (:class:`ListingWithoutPositionsError`), never a
standing to make a full from.

Nothing about a cut is held in this module's memory, so a restarted pod, or a second replica, reads the same position.

**A claim's key expires at the server.** :class:`CutClaims` refuses a lease that does not write its keys with a NATS
per-key TTL (``KVLease(expire_entries=True)``): a holder that dies stops renewing, and its key leaves NATS one TTL
later, where every replica watching the set's claims hears it go (with the bucket's limit markers on: the hub declares
``leases`` with ``subject_delete_marker_ttl``) and the cut is handed back to them (:mod:`~threetears.core.collections.
landed_cuts`). Without it the key of a dead holder stays in NATS, read as stale only by the next claim of the same cut,
and nothing watching the key is ever told. Decided here, not by each consumer, so no consumer can get it wrong (the
owner, 2026-12-08: all of this lives in 3tears on its key-watch, lease and claim parts).

**A landed cut is announced** (``CutClaims(..., landed=)``, :mod:`~threetears.core.collections.landed_cuts`): once the
listing read again confirms an advance, and still under the lease, the cut's landed note is raised to the version the
listing names (:attr:`CutOutcome.version`, from the same one read of ``live.json``); a claim that finds the cut current
repairs a note behind it. A failed announcement is logged and the advance stands.

**The advance is given per call** (``claim(..., advance=)``, ``advance_behind(..., advance=)``), never held by the
claims: a consumer's work often only runs inside its own pass (its pins, its sources, its per-pass state), so one
long-lived :class:`CutClaims` serves every pass, each with its own advance, and the follow of the set
(:mod:`~threetears.core.collections.landed_cuts`) shares it without ever running work outside a pass: it hands a cut
back to the consumer, whose next pass claims it.

**Several at once** (:meth:`CutClaims.advance_behind`): the cuts that are behind are tried in the order given, at most
``concurrency`` held at once in this pod. A cut is claimed only when a slot is free, so this pod never sits on a lease it
is not working under. A cut another pod holds is skipped, and tried again on the next pass; a holder that died loses its
lease by its TTL, and the next pass anywhere takes the cut and carries on from the listed position. No cut is starved:
every pass tries every cut it is given (a pass ends only once each has been claimed, found current, or found held), so
a cut behind is skipped only while a live pod is working on it. A failed advance is not retried within the pass: the
next pass, which a data change causes, tries it again.

Nothing here knows who reads a page: work is caused by a data change, never by a page load.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Final

from threetears.core.collections.file_sets import FileSetPositions, FileSetWriter
from threetears.core.collections.delta_list import RecordedPosition
from threetears.core.coordination import HeldLease, KVLease, LeaseUnavailable
from threetears.core.frozen_state import frozen
from threetears.interfaces.errors import PicklesWhole
from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter

if TYPE_CHECKING:
    # annotation only: landed_cuts imports this module (its follow claims through CutClaims), so the note's class is
    # named here for the signature and never imported at run time
    from threetears.core.collections.landed_cuts import LandedCuts

__all__ = [
    "CUT_LEASE_RENEW_EVERY",
    "CUT_LEASE_PREFIX",
    "CUT_LEASE_TTL",
    "Advance",
    "AdvanceNotListedError",
    "CutClaims",
    "CutFailure",
    "CutKey",
    "CutOutcome",
    "CutPosition",
    "CutStanding",
    "FailedBy",
    "ListedAt",
    "ListingWithoutPositionsError",
    "NoFile",
    "Outcome",
    "Recorded",
    "cut_lease_key",
    "reaches",
    "standing_of",
]

log = get_logger(__name__)

#: how long a dead holder keeps a cut from every other pod. A pod that dies mid-work never lets go, so the cut waits
#: this long before the next pass anywhere carries it on: the TTL is the most a cut's files fall behind for a death.
#: 30 seconds is the lease's own documented hold (``KVLease.hold``), and well past a cut's change-sized work, which is
#: one worker job per cut; renewal runs on the loop beside the work, so a long job does not lose the lease.
CUT_LEASE_TTL: Final = timedelta(seconds=30)
#: a third of the TTL: two renewals may be missed (a NATS blip) before the lease lapses under a live holder
CUT_LEASE_RENEW_EVERY: Final = timedelta(seconds=10)

#: the lease keys' leading token, so a cut's claim is never another lease's key in a shared leases bucket
CUT_LEASE_PREFIX: Final = "file-set-cut"

#: every claim of a cut, by what it came to (:class:`Outcome`): ``lost`` (the lease went mid-work, the work
#: cancelled) and ``failed`` (the work raised, or listed other than it answered) are the failures; a later pass, a data
#: change's, tries the cut again. Counted where :meth:`CutClaims.claim` answers, nothing read to count it
_CLAIMS = counter(
    "file_set_cut_claims_total",
    description="claims of a file-set cut, by outcome (advanced, current, unchanged, held_elsewhere, lost: the lease "
    "went mid-work; failed: the work raised or listed other than it answered); a later pass tries the cut again",
    label_names=("outcome",),
)

#: per source table, the writer position a cut's files reach: the token (``{incarnation}:{N}``, 3tears
#: ``epoch_change``), and after a delta its place in the table's durable delta list (``{incarnation}:{N}@{K}``,
#: ``delta_list.position_text``)
CutPosition = Mapping[str, str]


@dataclass(frozen=True, slots=True)
class CutKey:
    """one cut: the file set its files are written under (``/``-separated segments, each plain) and the cut in it
    (a scope's value, the unscoped or shared cut, or the one cut of a set cut whole).

    :ivar set_name: the file set's name
    :ivar cut: the cut, as the volume names it
    """

    set_name: str
    cut: str


@dataclass(frozen=True, slots=True)
class NoFile:
    """the cut has no file at all: it needs a full."""

    #: why the cut needs a full, for the log
    reason: ClassVar[str] = "the cut has no file"


@dataclass(frozen=True, slots=True)
class Recorded:
    """the cut's listing records where its newest version stands: it advances from ``reached`` with a delta.

    :ivar reached: per source table, the position the newest listed version reaches
    :ivar start: per source table, the position that version started from (a delta's), or None (a full's)
    """

    reached: CutPosition
    start: CutPosition | None = None


#: where a cut stands, as its listing on the volume records it
CutStanding = NoFile | Recorded


@dataclass(frozen=True, slots=True)
class ListedAt:
    """an advance's answer that names the version it wrote as well as the position it reached: what lets the claim
    tell another replica's listing of that same version from a failed advance (module docstring, "Another replica's
    listing of the same version"). An advance answering a bare position is held to it exactly, as before.

    :ivar reached: per source table, the position the advance's version reaches (its own copy's)
    :ivar version: the version the advance wrote (the caller's data version, the writer's version number)
    """

    reached: CutPosition
    version: int


class ListingWithoutPositionsError(ValueError):
    """a cut's listing names files but records no position per source table: no listing this system writes is so
    (every write passes ``reached=``), so one is a broken volume or a writer that is not this system's."""


#: make and list the cut's next file and answer the position it reached; its CPU work runs in worker processes.
#: What it passes the 3tears writer (``FileSetWriter``): for :class:`Recorded`, ``write_version(..., start=<the
#: standing's reached>, reached=<its answer>)``; for :class:`NoFile`, ``write_full(...,
#: reached=<its answer>)``. ``start`` is where the cut stood when claimed, ``reached`` where the work reached.
#: :class:`CutClaims` reads the listing after it and fails the advance when the listed ``reached`` is not its answer.
#: None: the work listed nothing this pass, and says why in its own answer (nothing moved for the cut; a table that
#: cannot be advanced by its keys): :attr:`Outcome.UNCHANGED`, the listing not read again. :class:`ListedAt`: the
#: position and the version written, so a listing of that same version by another replica, at or past this one's
#: position, is the cut taken over (:attr:`Outcome.CURRENT`), not a failed advance
Advance = Callable[[CutKey, CutStanding], Awaitable[CutPosition | ListedAt | None]]


def standing_of(positions: FileSetPositions | None) -> CutStanding:
    """where a cut stands, from the 3tears read of its listing
    (:meth:`~threetears.core.collections.file_sets.FileSetWriter.live_positions`).

    :param positions: the positions read, or None when the cut has no file
    :ptype positions: FileSetPositions | None
    :return: the standing
    :rtype: CutStanding
    :raises ListingWithoutPositionsError: when the listing records no position
    """
    if positions is None:
        return NoFile()
    if positions.reached is None:
        raise ListingWithoutPositionsError(
            "the cut's listing names files but records no position per source table; every listing this system "
            "writes records them (FileSetWriter write_full/write_version with reached=), so this volume's listing "
            "was not written by it: remove the cut's directory so the next pass writes it a full"
        )
    return Recorded(
        reached=frozen(positions.reached), start=None if positions.start is None else frozen(positions.start)
    )


class Outcome(StrEnum):
    """what one claim of a cut came to."""

    #: this pod held the cut and the callback listed its next file; for a cut asked to be rewritten whole, at a version
    #: above the one it stood at (the module's "A cut asked to be rewritten whole")
    ADVANCED = "advanced"
    #: this pod held the cut and its listing already reached the position asked: nothing done. Also a cut taken over:
    #: the advance wrote a version (:class:`ListedAt`) and found it listed by another replica, at or past this pod's
    #: position (module docstring, "Another replica's listing of the same version"); nothing of this pod's listed
    CURRENT = "current"
    #: this pod held the cut, behind, and the work listed nothing (it answered None: nothing moved for the cut, or a
    #: table cannot be advanced by its keys); the listing stands as it was
    UNCHANGED = "unchanged"
    #: another pod holds the cut: nothing read, nothing done; a later pass tries it again
    HELD_ELSEWHERE = "held_elsewhere"
    #: the lease was lost mid-work: the work was cancelled and nothing more listed
    LOST = "lost"
    #: the work failed, or listed a position other than the one it answered; logged, the lease let go, and a later
    #: pass tries the cut again. Why is :attr:`CutOutcome.error`
    FAILED = "failed"


class FailedBy(StrEnum):
    """where a failed claim's exception came from (:attr:`CutOutcome.failed_by`): typed where it is raised, never
    read off its text. WHY (the owner, 2026-12-09, a failed cut's record in ``cut_updates``): only a cut's own build
    failing is recorded as a failed cut; a refusal or an unreadable listing is not that cut's build."""

    #: reading or checking the cut's listing under the lease (before the work, or once more after it): the cut's state
    #: is unknown
    CLAIM_READ = "claim_read"
    #: the writer refused the version (another writer listed it or a later one first), or the listing, read again, does
    #: not reach what the work answered (:class:`AdvanceNotListedError`)
    WRITER_REFUSAL = "writer_refusal"
    #: the cut's own work raised: its build failed
    CUT_WORK = "cut_work"


class CutFailure(PicklesWhole, Exception):
    """an advance's failure that says where it came from (:class:`FailedBy`): raised by an advance whose failure is not
    its own work (a writer's refusal, an unreadable listing). The claim answers :attr:`Outcome.FAILED` with
    :attr:`error`, the exception as raised, never this wrapper: a caller's branch on its type is kept.

    :param failed_by: where it came from
    :ptype failed_by: FailedBy
    :param error: the exception as raised
    :ptype error: Exception
    """

    def __init__(self, failed_by: FailedBy, error: Exception) -> None:
        super().__init__(f"{failed_by.value}: {error}")
        self.failed_by = failed_by
        self.error = error


class AdvanceNotListedError(PicklesWhole, RuntimeError):
    """an advance answered a position its cut's listing, read again under the lease, does not reach (it listed other
    positions, none, or a version another writer listed first): the :attr:`CutOutcome.error` of that
    :attr:`Outcome.FAILED`, made here and never raised, so every failed claim says why.

    :param cut: the cut
    :ptype cut: CutKey
    :param answered: the position the advance answered
    :ptype answered: CutPosition
    :param listed: the position the listing reaches, or None when it records none (no file)
    :ptype listed: CutPosition | None
    :param rewritten_from: for a cut asked to be rewritten whole, the version its listing named when claimed: the
        listing, read again, names none above it (the module's "A cut asked to be rewritten whole"); None otherwise
    :ptype rewritten_from: int | None
    :param version: with ``rewritten_from``, the version the listing names when read again (None: no file)
    :ptype version: int | None
    """

    def __init__(
        self,
        cut: CutKey,
        answered: CutPosition,
        listed: CutPosition | None,
        *,
        rewritten_from: int | None = None,
        version: int | None = None,
    ) -> None:
        said = (
            f"file set {cut.set_name}/{cut.cut}: the advance answered {dict(answered)}, the listing reaches "
            f"{None if listed is None else dict(listed)}"
        )
        if rewritten_from is not None:
            said += (
                f"; asked to be rewritten whole from version {rewritten_from}, the listing names version {version}, "
                "none above it: nothing was rewritten, its files stand as they were"
            )
        super().__init__(said)
        self.cut = cut
        # held as plain dicts: a claim's positions are read-only snapshots (``frozen``, a mappingproxy), which do not
        # pickle, and this error must cross a process whole (``PicklesWhole``)
        self.answered = dict(answered)
        self.listed = None if listed is None else dict(listed)
        self.rewritten_from = rewritten_from
        self.version = version


@dataclass(frozen=True, slots=True)
class CutOutcome:
    """one claim of a cut, as it ended.

    :ivar cut: the cut
    :ivar outcome: what it came to
    :ivar standing: where the cut stood when this pod read it under the lease (None: the cut was not held, or the
        work failed before an answer)
    :ivar reached: the position the callback answered: for :attr:`Outcome.ADVANCED`, and for a failed advance whose
        listing disagreed with it
    :ivar version: the version the cut's listing names, read under the lease: after the work for
        :attr:`Outcome.ADVANCED`, as found for :attr:`Outcome.CURRENT` (the version a landed note is raised to,
        :mod:`~threetears.core.collections.landed_cuts`); None otherwise, or when the cut has no file
    :ivar wanted: for :attr:`Outcome.HELD_ELSEWHERE`, the position this pod asked the cut's files to reach (what a
        follower of the set compares the holder's landing with); None otherwise
    :ivar error: for :attr:`Outcome.FAILED`, why: the exception the work raised, as raised (its type, its text and
        any fields a caller branches on, such as a refused version's ``ValueError`` or a consumer's own error with the
        tables it names), or :class:`AdvanceNotListedError` when the listing disagreed with the answer; None otherwise.
        WHY (reports, 2026-12-08, "Gaps for the reports switch" in ``design-frontend-full-and-delta-loads.md``): a
        consumer moving from its own call a cut to one pass a set branched on the error (another replica wrote this
        version; a groups failure) and reported it, and a bare ``FAILED`` lost it. It is the logged exception itself,
        its traceback kept (the log already holds it, and stripping it would change the caller's exception under it):
        it holds the failed pass's frames for as long as the caller holds the outcome, so keep the outcome for the
        pass, not past it
    :ivar failed_by: for :attr:`Outcome.FAILED`, where :attr:`error` came from (:class:`FailedBy`); None otherwise
    """

    cut: CutKey
    outcome: Outcome
    standing: CutStanding | None = None
    reached: CutPosition | None = None
    version: int | None = None
    wanted: CutPosition | None = None
    error: Exception | None = None
    failed_by: FailedBy | None = None


def cut_lease_key(cut: CutKey, prefix: str = CUT_LEASE_PREFIX) -> str:
    """the lease key naming a cut: ``<prefix>.<set segments>.<cut>`` (the set's ``/`` as the
    key's ``.``). The cut is the last token and every set segment is plain, so two cuts never share a key.

    :param cut: the cut
    :ptype cut: CutKey
    :param prefix: the key's leading token (:data:`CUT_LEASE_PREFIX`)
    :ptype prefix: str
    :return: the key
    :rtype: str
    """
    return ".".join((prefix, *cut.set_name.split("/"), cut.cut))


def _covers(held: str | None, position: str) -> bool:
    """whether a listed position is at or past ``position`` (:meth:`RecordedPosition.covers`)."""
    return held is not None and RecordedPosition.parse(held).covers(RecordedPosition.parse(position))


def reaches(standing: CutStanding, wanted: CutPosition) -> bool:
    """whether a cut's listing is at or past ``wanted`` for every source table ``wanted`` names. A cut with no file
    reaches nothing. A table at another incarnation (the log was reset) is not reached: the callback decides what a
    reset needs.

    :param standing: where the cut stands
    :ptype standing: CutStanding
    :param wanted: the position the pod's copy holds
    :ptype wanted: CutPosition
    :return: True when there is nothing to make
    :rtype: bool
    :raises PositionTextError: when a position's text is not a position (``delta_list.RecordedPosition.parse``)
    """
    if not isinstance(standing, Recorded):
        return False
    return all(_covers(standing.reached.get(table), position) for table, position in wanted.items())


def _taken_over(
    listed: Recorded, version: int | None, reached: CutPosition, wanted: CutPosition, wrote: int | None
) -> bool:
    """whether a listing, read again after an advance, is another replica's listing of the very version the advance
    wrote (``wrote``; None for a bare-position answer, which names none) at other positions that reach both the
    advance's answer and the position the claim asked (the module's "Another replica's listing of the same
    version")."""
    return (
        wrote is not None
        and version == wrote
        and dict(listed.reached) != dict(reached)
        and reaches(listed, reached)
        and reaches(listed, wanted)
    )


class CutClaims:
    """claims cuts for this pod and advances the ones it holds. It keeps nothing about any cut: every position is read
    from the listing, every claim is the lease's.

    :param lease: the pod's lease over its leases bucket (keyed under its own scope), writing its keys with a NATS
        per-key TTL (``KVLease(..., expire_entries=True)``; the module's "A claim's key expires at the server")
    :ptype lease: KVLease
    :param listing: the 3tears file-set writer over the volume the cuts' files are listed on; where a cut stands is
        read through it (:meth:`~threetears.core.collections.file_sets.FileSetWriter.live_positions`)
    :ptype listing: FileSetWriter
    :param ttl: the lease's TTL (:data:`CUT_LEASE_TTL`)
    :ptype ttl: timedelta
    :param renew_every: the lease's renewal (:data:`CUT_LEASE_RENEW_EVERY`)
    :ptype renew_every: timedelta
    :param key_prefix: the lease keys' leading token (:data:`CUT_LEASE_PREFIX`)
    :ptype key_prefix: str
    :param landed: the cuts' landed notes (:class:`~threetears.core.collections.landed_cuts.LandedCuts`): announced
        under the lease once an advance is confirmed listed, before the lease goes, and repaired when a claim finds
        the cut current; None announces nothing
    :ptype landed: LandedCuts | None
    :raises ValueError: when ``lease`` does not write its keys with a per-key TTL
    """

    def __init__(
        self,
        lease: KVLease,
        *,
        listing: FileSetWriter,
        ttl: timedelta = CUT_LEASE_TTL,
        renew_every: timedelta = CUT_LEASE_RENEW_EVERY,
        key_prefix: str = CUT_LEASE_PREFIX,
        landed: LandedCuts | None = None,
    ) -> None:
        if not lease.expires_entries:
            raise ValueError(
                "a cut's claim needs a lease whose keys expire at the server, so a dead holder's key leaves NATS and "
                "the replicas watching the set's claims hear it go: build the lease with KVLease(..., "
                "expire_entries=True) over a bucket that allows per-key TTLs (every bucket 3tears declares does), "
                "and have the bucket's declarer turn on its limit markers (ensure_kv_bucket(subject_delete_marker_ttl=))"
            )
        self._lease = lease
        self._listing = listing
        self._ttl = ttl
        self._renew_every = renew_every
        self._key_prefix = key_prefix
        self._landed = landed
        self._outcome_hooks: tuple[Callable[[CutOutcome], None], ...] = ()

    @property
    def lease(self) -> KVLease:
        """the lease the cuts' claims are held under.

        :return: the lease
        :rtype: KVLease
        """
        return self._lease

    @property
    def key_prefix(self) -> str:
        """the claims' lease keys' leading token (:func:`cut_lease_key`).

        :return: the prefix
        :rtype: str
        """
        return self._key_prefix

    @property
    def landed(self) -> LandedCuts | None:
        """the cuts' landed notes these claims announce, or None.

        :return: the notes
        :rtype: LandedCuts | None
        """
        return self._landed

    def on_outcome(self, hook: Callable[[CutOutcome], None]) -> Callable[[], None]:
        """call ``hook`` with every claim's outcome, as the claim ends, before :meth:`claim` returns. For a follower of
        the set (``landed_cuts.LandedFollow``) that must know, at the moment, which cuts this process skipped: the
        claim's end is pushed to it, and a skip it learned of late could miss the end. It runs on the loop, so it must
        not block or raise.

        :param hook: called with each outcome
        :ptype hook: Callable[[CutOutcome], None]
        :return: a remover: called, ``hook`` is called no more (this registration only, once; again, nothing)
        :rtype: Callable[[], None]
        """
        self._outcome_hooks = (*self._outcome_hooks, hook)
        registered = [True]

        def remove() -> None:
            # this registration alone: the first entry that is this very hook, so a hook given twice stays once
            if not registered[0]:
                return
            registered[0] = False
            hooks = list(self._outcome_hooks)
            for at, held in enumerate(hooks):
                if held is hook:
                    del hooks[at]
                    break
            self._outcome_hooks = tuple(hooks)

        return remove

    async def standing(self, cut: CutKey) -> CutStanding:
        """where ``cut`` stands, read from its listing on the volume (``live.json`` alone, no data file opened).

        :param cut: the cut
        :ptype cut: CutKey
        :return: the standing
        :rtype: CutStanding
        """
        return (await self.listed(cut))[0]

    async def listed(self, cut: CutKey) -> tuple[CutStanding, int | None]:
        """where ``cut`` stands and the version its listing names, from one read of ``live.json`` (no data file
        opened, no lease taken). Positions and the version only: a follower's ``landed`` callback that hands the cut's
        chain to an index reads it with :meth:`live` instead.

        :param cut: the cut
        :ptype cut: CutKey
        :return: the standing, and the listed version (None when the cut has no file)
        :rtype: tuple[CutStanding, int | None]
        :raises ListingWithoutPositionsError: when the cut's listing records no position
        """
        positions = await self._listing.live_positions(cut.set_name, cut.cut)
        return standing_of(positions), None if positions is None else positions.version

    async def live(self, cut: CutKey, *, with_times: bool = False) -> Mapping[str, Any] | None:
        """the cut's live chain, read by name through the claims' own listing
        (:meth:`~threetears.core.collections.file_sets.FileSetWriter.live`: ``live.json``, and its time index with
        ``with_times``). For a follower's ``landed`` callback (``landed_cuts.LandedFollow``), so it hands the landed
        chain to its index through the claims it already holds, with no listing of its own.

        :param cut: the cut
        :ptype cut: CutKey
        :param with_times: add the cut's time index under ``times``, from the same read
        :ptype with_times: bool
        :return: ``{version, data_time, files}`` (and ``times``), or None before the cut's first full
        :rtype: Mapping[str, Any] | None
        """
        return await self._listing.live(cut.set_name, cut.cut, with_times=with_times)

    async def claim(self, cut: CutKey, wanted: CutPosition, *, advance: Advance, rewrite: bool = False) -> CutOutcome:
        """claim ``cut`` and, held, bring its files to ``wanted`` through ``advance``; skip it when another pod holds
        it.

        :param cut: the cut
        :ptype cut: CutKey
        :param wanted: the position this pod's copy holds, which the cut's files should reach
        :ptype wanted: CutPosition
        :param advance: makes and lists the cut's next file, run only when this pod holds the cut and its listing is
            behind ``wanted`` (:data:`Advance`), or ``rewrite``; this call's alone, so the caller's pass owns the work
        :ptype advance: Advance
        :param rewrite: the cut is to be rewritten whole: ``advance`` runs even when the listing reaches ``wanted``,
            and the listing must then name a version above the one found (the module's "A cut asked to be rewritten
            whole")
        :ptype rewrite: bool
        :return: what it came to; a skip (:attr:`Outcome.HELD_ELSEWHERE`) carries ``wanted``
        :rtype: CutOutcome
        """
        extra = {"set": cut.set_name, "cut": cut.cut}
        held: HeldLease | None = None
        try:
            held = await self._lease.hold(
                cut_lease_key(cut, self._key_prefix),
                ttl=self._ttl,
                renew_every=self._renew_every,
                name="a file-set cut's claim",
                log_extra=extra,
            )
        except LeaseUnavailable:
            # NOSILENT: another pod is making this cut's file; this pod reads and does nothing for it
            held = None
        # a skip carries what this pod wanted, so a follower of the set can tell, when the holder lets go, whether the
        # cut reached it (landed_cuts.LandedFollow) without asking the consumer
        outcome = CutOutcome(cut, Outcome.HELD_ELSEWHERE, wanted=frozen(wanted))
        if held is not None:
            async with held:
                outcome = await self._under_lease(held, cut, wanted, advance, extra, rewrite)
        _CLAIMS.labels(outcome=outcome.outcome.value).inc()
        for hook in self._outcome_hooks:
            hook(outcome)
        return outcome

    async def _under_lease(
        self,
        held: HeldLease,
        cut: CutKey,
        wanted: CutPosition,
        advance: Advance,
        extra: Mapping[str, str],
        rewrite: bool,
    ) -> CutOutcome:
        """the held work raced against the lease's loss: the work's outcome, :attr:`Outcome.LOST` when the lease went
        first (the work cancelled), :attr:`Outcome.FAILED` when the work raised."""
        work = asyncio.create_task(
            self._held_work(cut, wanted, advance, rewrite), name=f"reader-cut:{cut.set_name}/{cut.cut}"
        )
        lost = asyncio.create_task(held.until_lost())
        try:
            await asyncio.wait({work, lost}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            # this claim was cancelled (the pod stopping): its work stops with it, before the lease goes
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            raise
        finally:
            lost.cancel()
        if not work.done():
            # the lease is gone: another pod may already be making this cut's file, so the work stops here
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            log.warning("file-set cut: the claim was lost mid-work; nothing more listed", extra={"extra_data": extra})
            outcome = CutOutcome(cut, Outcome.LOST)
        else:
            try:
                outcome = work.result()
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- one cut's failure must not stop the others; the next pass tries it again
                failed_by, error = FailedBy.CUT_WORK, exc
                if isinstance(exc, CutFailure):
                    failed_by, error = exc.failed_by, exc.error
                contain(
                    error,
                    log=log,
                    what="file-set cut: making the cut's next file failed",
                    extra={**extra, "failed_by": failed_by.value},
                )
                # the exception rides on the outcome, so a caller can tell why without the log (``CutOutcome.error``),
                # and where it came from (``CutOutcome.failed_by``)
                outcome = CutOutcome(cut, Outcome.FAILED, error=error, failed_by=failed_by)
        return outcome

    async def _held_work(self, cut: CutKey, wanted: CutPosition, advance: Advance, rewrite: bool) -> CutOutcome:
        """the work under the lease: where the cut stands read again, then the callback unless the listing already
        reaches ``wanted`` (for a cut to ``rewrite``, whether it reaches or not), then the listing read once more to
        hold the callback to its answer.

        :raises ListingWithoutPositionsError: when the cut's listing records no position
        """
        standing, version = await self._read_listing(cut)
        outcome = CutOutcome(cut, Outcome.CURRENT, standing=standing, version=version)
        if rewrite:
            # the one read above is the claim's own; a rewrite adds the work and the read after it, never a read
            # before it (the module's "A cut asked to be rewritten whole")
            if reaches(standing, wanted):
                log.info(
                    "file-set cut: asked to be rewritten whole, its listing reaching the position asked",
                    extra={"extra_data": {"set": cut.set_name, "cut": cut.cut, "version": version}},
                )
            outcome = await self._advanced(cut, standing, wanted, advance, rewritten_from=version)
        elif not reaches(standing, wanted):
            outcome = await self._advanced(cut, standing, wanted, advance)
        await self._announced(outcome)
        return outcome

    async def _read_listing(self, cut: CutKey) -> tuple[CutStanding, int | None]:
        """the cut's listing read under the lease, a failure said as the claim's read (:attr:`FailedBy.CLAIM_READ`)."""
        try:
            return await self.listed(cut)
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- re-raised typed with its source; the claim answers FAILED
            raise CutFailure(FailedBy.CLAIM_READ, exc) from exc

    async def _announced(self, outcome: CutOutcome) -> None:
        """the cut's landed note raised to the version its listing names, still under the lease: on
        :attr:`Outcome.ADVANCED` the announcement, on :attr:`Outcome.CURRENT` the repair (a holder that listed the
        version and died before it announced, or a note NATS lost). A failure is logged and the outcome stands: the
        files are listed, and the next claim of the cut that finds it current repairs the note."""
        if self._landed is None or outcome.version is None:
            return
        if outcome.outcome not in (Outcome.ADVANCED, Outcome.CURRENT):
            return
        try:
            await self._landed.announce(outcome.cut, outcome.version)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the files are listed whatever the note does; the next claim that finds the cut current repairs it
            contain(
                exc,
                log=log,
                what="file-set cut: announcing the landed version failed; the next claim of the cut repairs it",
                extra={"set": outcome.cut.set_name, "cut": outcome.cut.cut, "version": outcome.version},
            )

    async def _advanced(
        self,
        cut: CutKey,
        standing: CutStanding,
        wanted: CutPosition,
        advance: Advance,
        *,
        rewritten_from: int | None = None,
    ) -> CutOutcome:
        """the callback run from ``standing``, then the listing read once more to hold it to its answer; an answer of
        None (nothing listed) is :attr:`Outcome.UNCHANGED`, the listing not read again. ``rewritten_from``: the version
        a cut asked to be rewritten whole was found at, which the listing must then be above.

        :raises ListingWithoutPositionsError: when the cut's listing then records no position
        """
        extra = {"set": cut.set_name, "cut": cut.cut}
        if isinstance(standing, NoFile):
            log.info("file-set cut: the cut needs a full", extra={"extra_data": {**extra, "reason": standing.reason}})
        try:
            answer = await advance(cut, standing)
        except CutFailure:
            raise
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- re-raised typed with its source; the claim answers FAILED
            raise CutFailure(FailedBy.CUT_WORK, exc) from exc
        outcome = CutOutcome(cut, Outcome.UNCHANGED, standing=standing)
        if isinstance(answer, ListedAt):
            outcome = await self._held_to(
                cut, standing, wanted, answer.reached, answer.version, rewritten_from=rewritten_from
            )
        elif answer is not None:
            outcome = await self._held_to(cut, standing, wanted, answer, None, rewritten_from=rewritten_from)
        return outcome

    async def _held_to(
        self,
        cut: CutKey,
        standing: CutStanding,
        wanted: CutPosition,
        reached: CutPosition,
        wrote: int | None,
        *,
        rewritten_from: int | None = None,
    ) -> CutOutcome:
        """the listing read once more: an advance is :attr:`Outcome.ADVANCED` only when it lists what it answered, and
        :attr:`Outcome.CURRENT` when another replica listed the very version it wrote (``wrote``, from a
        :class:`ListedAt` answer; None for a bare position) at or past both its answer and ``wanted`` (the module's
        "Another replica's listing of the same version"). A rewrite (``rewritten_from``, the version the cut was found
        at) is neither unless the listing names a version above it (the module's "A cut asked to be rewritten whole").

        :raises ListingWithoutPositionsError: when the cut's listing then records no position
        """
        extra = {"set": cut.set_name, "cut": cut.cut}
        listed, version = await self._read_listing(cut)
        outcome = CutOutcome(cut, Outcome.ADVANCED, standing=standing, reached=reached, version=version)
        if rewritten_from is not None and (version is None or version <= rewritten_from):
            # WHY first: a rewrite at the standing positions lists the very positions it answers whether it wrote or
            # not (the writer answers a full of the listed version, same definition, with that record, found), so only
            # the version tells a rewrite from none. Said failed, loudly, never advanced: the old files stand
            log.error(
                "file-set cut: asked to be rewritten whole, the listing names no version above the one found; "
                "nothing was rewritten",
                extra={"extra_data": {**extra, "rewritten_from": rewritten_from, "version": version}},
            )
            outcome = CutOutcome(
                cut,
                Outcome.FAILED,
                standing=standing,
                reached=reached,
                error=AdvanceNotListedError(
                    cut,
                    reached,
                    listed.reached if isinstance(listed, Recorded) else None,
                    rewritten_from=rewritten_from,
                    version=version,
                ),
                failed_by=FailedBy.WRITER_REFUSAL,
            )
        elif isinstance(listed, Recorded) and _taken_over(listed, version, reached, wanted, wrote):
            # another replica listed the very version this advance wrote, at or past this replica's own copy: the
            # cut's file exists and is current, taken over (the module's "Another replica's listing of the same
            # version"); nothing of this replica's is listed, so the outcome carries the listing as found
            log.info(
                "file-set cut: another replica listed this version first, at or past this copy; taken over",
                extra={
                    "extra_data": {
                        **extra,
                        "version": version,
                        "answered": dict(reached),
                        "listed": dict(listed.reached),
                    }
                },
            )
            outcome = CutOutcome(cut, Outcome.CURRENT, standing=listed, version=version)
        elif not isinstance(listed, Recorded) or dict(listed.reached) != dict(reached):
            # the listing does not reach what the callback answered (it listed other positions, none, or a version
            # another writer listed first): the advance failed. The lease goes with the claim; no retry here, the
            # next pass (a data change's) tries the cut again
            log.error(
                "file-set cut: the listing does not reach what the advance answered; the advance failed",
                extra={
                    "extra_data": {
                        **extra,
                        "answered": dict(reached),
                        "listed": dict(listed.reached) if isinstance(listed, Recorded) else listed.reason,
                    }
                },
            )
            outcome = CutOutcome(
                cut,
                Outcome.FAILED,
                standing=standing,
                reached=reached,
                error=AdvanceNotListedError(cut, reached, listed.reached if isinstance(listed, Recorded) else None),
                failed_by=FailedBy.WRITER_REFUSAL,
            )
        return outcome

    async def advance_behind(
        self,
        behind: Sequence[tuple[CutKey, CutPosition]],
        *,
        concurrency: int,
        advance: Advance,
        rewrite: frozenset[CutKey] = frozenset(),
    ) -> tuple[CutOutcome, ...]:
        """one pass over the cuts that are behind: each claimed as a slot frees, at most ``concurrency`` held at once.

        :param behind: each cut and the position this pod's copy holds for it, in the order to try them
        :ptype behind: Sequence[tuple[CutKey, CutPosition]]
        :param concurrency: the most cuts this pod works on at once
        :ptype concurrency: int
        :param advance: makes and lists a held cut's next file (:data:`Advance`), this pass's
        :ptype advance: Advance
        :param rewrite: the cuts of ``behind`` to rewrite whole, current or not (``claim(..., rewrite=True)``; the
            module's "A cut asked to be rewritten whole"); every other is claimed as ever
        :ptype rewrite: frozenset[CutKey]
        :return: each cut's outcome, in the order given
        :rtype: tuple[CutOutcome, ...]
        :raises ValueError: when ``concurrency`` is below one, or ``rewrite`` names a cut ``behind`` does not
        """
        if concurrency < 1:
            raise ValueError(f"a pass works on at least one cut at once, not {concurrency}")
        if rewrite:
            # a cut to rewrite that the pass is not given would be silently never rewritten: refused, naming it
            unnamed = rewrite.difference(cut for cut, _wanted in behind)
            if unnamed:
                raise ValueError(
                    "cuts asked to be rewritten whole are not among the pass's cuts: "
                    f"{sorted(f'{cut.set_name}/{cut.cut}' for cut in unnamed)}; give each with its position in behind"
                )
        slots = asyncio.Semaphore(concurrency)

        async def one(cut: CutKey, wanted: CutPosition) -> CutOutcome:
            async with slots:
                return await self.claim(cut, wanted, advance=advance, rewrite=cut in rewrite)

        return tuple(await asyncio.gather(*(one(cut, wanted) for cut, wanted in behind)))
