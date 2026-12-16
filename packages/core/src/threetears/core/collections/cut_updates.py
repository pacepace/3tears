"""One cut's next file, written from what moved: the stage that turns the moved keys and the moved rows into the
file a reader fetches, under the cut's claim. The fourth stage of "file sets that follow a copy" (after
:mod:`~threetears.core.collections.moved_keys`, :mod:`~threetears.core.collections.moved_rows` and
:mod:`~threetears.core.collections.cut_claims`), moved here from the reports product (its ``pod.update_files``) with
everything product-specific made a parameter: the cut rule's values (each source's ``MovedSource.cuts``), the claims'
lease prefix (``key_prefix=``), and each cut's :class:`~threetears.core.collections.file_sets.FileSetSpec`, which the
caller makes from its own definition.

Every stage from the pipeline's delta file to the reader's file does work sized to the change and reads no L3. For
one claimed cut and one pass this:

1. reads where the cut stands from its listing (``cut_claims``: ``live.json`` alone), never from memory;
2. reads what moved since then (``moved_keys``: the durable delta list by the cut's list position, each file's keys);
3. reads those keys' rows from the copy (``moved_rows``: its keyed read, one job for the cut's tables, the keys lent
   from the moved keys' result);
4. hands the rows to the writer where the jobs left them (``FileSetWriter.write_version`` with
   ``file_sets.SegmentRows``: the writer's worker maps the results' own files, nothing copied again), with
   ``cleared=`` the key prefixes the range's commits cleared for the cut, ``start=`` the listing's positions and
   ``reached=`` the positions the moved keys reached (``MovedTable.recorded``), so the file says which source
   positions it covers and the next pass, on any process, starts from it.

**A prefix clear is written.** A commit that cleared every row under a key prefix names the prefix in its delta file;
the version says the prefix itself (``write_version(cleared=)``), which a reader applies before the version's deletes
and upserts. Each prefix goes to the cuts ``moved_keys`` files it under (``moved_keys.clears_of_cut``). A prefix that
cannot be said exactly in the file-set table's key (``moved_rows.RowsReason.PREFIX_UNSAYABLE``) makes its table one that cannot
advance, below.

*Several commits in one version, exactly.* A version applies all its clears before all its rows. Both orders of
``[rows under P, clear P]`` are exact because the rows are never the files' but the copy's at the position reached,
looked up by key: a key a later clear removed is absent from the copy (written as a delete), a key a later commit
wrote back is in the copy (an upsert, after the clear). Every row the reader held under ``P`` is cleared, and every row
the copy holds under it now was written after the last clear of ``P`` in the range, so its key is among the moved keys.

**What it writes nothing for, and says so** (:class:`Wrote`). Each leaves the listing as it stood:

- *nothing moved for the cut* (:attr:`Wrote.NOTHING_MOVED`): no empty file, no version;
- *a table that cannot be advanced by its keys* (:attr:`Wrote.CANNOT_ADVANCE`, each table named in
  :class:`CannotAdvance`): its keys are unknown, the copy refused the keyed read, or a prefix it cleared cannot be said
  in the file-set key. **Nothing of the other tables is written either**: a delta carries only the tables it changes,
  so a version that left the table out would tell every reader that table is unchanged. **Nothing stands behind this
  result**: nothing republishes, rebuilds or replaces the table or the cut (the owner, 2026-12-02: a smaller rebuild
  is still a rebuild). Each pass counts it (``CutUpdateCosts.cannot_advance``);
- *a table that waits*: a range stopped short of the copy is not a failure; the keys before the stop are written and
  the cut reaches the stop (``CutUpdateCosts.waiting``);
- *no file yet* (:attr:`Wrote.NO_FILE`): the cut's first file is a full, the cold start's.

**Claimed, several at once** (:func:`update_cuts`): each cut under its lease (``cut_claims.CutClaims``). A second
caller for the same cut gets ``Outcome.HELD_ELSEWHERE`` having read nothing and written nothing; at most
``concurrency`` held by this process at once. Nothing is held between passes. The claims are the caller's long-lived
``CutClaims`` (``claims=``: its landed notes announced, its skips pushed to its ``landed_cuts.LandedFollow``) or, given
a lease, built for the pass alone. A pass answers its claim the version it wrote with its positions
(``cut_claims.ListedAt``, :func:`_advanced_to`), so a delta another replica listed first at that same version, at or
past this copy, is the cut taken over (``Outcome.CURRENT``), and one listed behind it a failed advance.

**What it costs, counted** (``cut_update_costs``): one tally per cut written: delta files and key rows read, list
blocks, parts mapped, values compared and rows taken, files, bytes and rows written, the L3 requests sent while it ran
(0), and every worker job's CPU and added memory by stage.

**One read per set** (:func:`update_set`, the owner's decision of 2026-12-03). A pass over a whole set keeps one
position for the set, meaning "every cut is at least this far", in a NATS key changed only by compare-and-set
(:func:`set_position_key`). It reads the set's position by key (one KV read), reads the new changes' keys ONCE for the
set from there (one ``moved_keys`` read, its costs :attr:`SetUpdate.read_costs`), names the cuts those keys and
cleared prefixes are filed under through the sources' ``CutRule`` (a delete of no scope every scope cut, a prefix of no
scope every cut but the shared one, and so any change to a source every cut reads, ``MovedSource.every_cut``), and
claims and writes those cuts alone, each under its lease as above. A cut the
changes did not name is not claimed, its listing not read: nothing of the range is its, so it holds nothing back.

*Each named cut's version is the caller's* (``update_set(choices=)``): the :class:`VersionChoice` a caller gives
:func:`write_cut_update` for one cut (its number, its time, a reset written whole, its computed tables), asked per cut
under its claim with the cut's live record (read once there, and the version numbered from it), so a caller can pass a whole set with what it passed cut by cut. A cut answered :attr:`Wrote.RESET`
holds the set's position: its full is the caller's, written after the pass.

*Each cut's own listed position stays the truth.* A named cut whose listing stands at or before the set's position
takes its keys from the set's one read (nothing between named it, or the set's position would not have passed it),
and its version starts from its own listing. A cut already past the set's position on some table (it advanced while
another cut held the set back) skips what it already has: it reads its own range from where it stands, per table
(:attr:`CutWrite.own_read`, counted). A cut at or past the copy's position is current and does nothing.

*The set's position advances by compare-and-set* to the lowest position every named cut reached, per table: a cut
another process holds, one whose work failed with no record (below) or was lost, one that cannot advance by its keys
and one with no file hold it at the position the pass read; a table whose keys are unknown stays where it was; a table whose range stopped
short reaches its stop. A position is never lowered: when the compare-and-set finds another process's position, the
two are merged by the higher position per table (each is a true "at least" on its own), and written again.

**The set position's two rules** (the owner, 2026-12-08: the shared bookmark's data-loss hole; design "The set
position's two rules" in reports' ``design-frontend-full-and-delta-loads.md``). Without them a slow replica's full
lands below the set's position and that cut's next pass, served from the set's read, skips the changes between.

- *Rule 1: the position is created only once every cut of the set has a file* (:func:`settle_set`, which the caller
  runs once a set after its fulls). The key read first (one KV read); absent, one ``live.json`` a given cut. A cut with
  no file creates nothing (:attr:`SetSettled.unfiled`, counted ``file_set_position_unsettled_total``). Otherwise, per
  table, the lowest listing, **never past the settling replica's own copy** (``at.wanted``: a replica whose copy does not
  hold a new state yet cannot place the position past that state's full), placed in the durable list once, and written
  create-only.
- *Rule 2: a full older than the set's position, or than the cut's own listing, is refused* (:func:`check_full`, run
  under the full's claim before any row of it is read): :class:`FullBelowSetError`, nothing written; the replica tries
  again with a newer pin on its next move. "Older" is per table and, given the epoch log, only past a record of the
  table's own: a floor that is only a quiet mark past the table's newest record is the same rows, never a refusal.
- *A lost key.* :func:`update_set` finding the key absent settles it from the cuts' listings, counted
  (``file_set_position_rederived_total``, :attr:`SetUpdate.rederived`); while a cut has no file it runs provisionally
  (:attr:`SetUpdate.unfiled`), its start the lowest listing of the cuts with a file, and stores nothing. Under each
  named cut's claim a pass reads the key once more; absent, or below the pass's start, the cut reads its own range from
  its listing. A pass never creates the key, nor merges its value over one found below its start (the key was lost and
  made again from the listings).
- *A position that outlived its files* (2026-12-11: a data reset empties the delta-files volume, the cleared set's
  files and the changed-key lists with them, and the lists begin again from place 1; the set's key, in NATS, is not
  touched, so it named places of a list gone and every later pass of the set failed on it). Rule 1 makes a position
  only once every cut has a file, and nothing but the volume's emptying takes a cut's file away, so a position held
  while no cut of the set has a file outlived what it describes. The caller says so (:func:`settle_set`
  ``files_gone``: it found no cut of the set with a file when its move began, and no settle since made one): the key
  is then settled as rule 1 settles an absent one, its failed names unread (a cut failed since has its record), and
  the position made replaces it at the key's revision, counted (``file_set_position_replaced_total``) and logged.
  A table whose key's token is past the one made keeps that token (another process replaced it first and its passes
  moved it on: a token is never lowered), and every table's token is placed again in its list as the list is now
  (2026-12-12: a key kept whole kept a place of the list the reset removed, and its set failed at every move); a key
  that already holds exactly that is not written. A set whose cuts kept their files never says it, so a listing naming
  a list begun again under it still fails its pass loudly (``DeltaListMismatchError``). Reads: only on a settle the
  caller marks so, one failed record and one ``live.json`` a cut, as for an absent key, and up to 3 list jobs a table
  to place it (``delta_list_position``, by name); none on any other move.
- *A table the set gained* (2026-12-10: a report gained a source table and its set never had a position again). A
  cut whose listing records no position for a table of the pass (``at.wanted``) neither makes the position nor is
  read from: rule 1 counts it apart from a cut with no file (:attr:`SetSettled.unpositioned`,
  :attr:`SetUpdate.unpositioned`, ``file_set_position_unpositioned_total``, its own log line), a pass finding the key
  absent reads nothing while one stands so, and a named one is answered :attr:`Wrote.REDEFINED`, nothing read. The
  caller writes each such cut whole (its full reaching every table); the settle after those fulls makes the position
  from the listings as ever. Decided from the ``live.json`` read already, by table names.

**A cut written under another definition** (2026-12-10, the owner's ruling: rebuilt whole, never patched). The writer
refuses a version whose cut's live files were written under another definition than the spec's
(``file_set_files.FileSetRedefinedError``, nothing saved; ``file_set_files``' "A file's definition, recorded"), and
the pass answers :attr:`Wrote.REDEFINED` with the positions the keys reached, as a reset written whole is; the caller
writes the cut's full at a version above the live one, and the old files stay served until it lands. Caused once per
change of definition, by the writer of the next version; no reader compares anything.

**A failed cut's record** (the owner, 2026-12-09; :mod:`~threetears.core.collections.failed_cuts`). A cut whose build failed no longer holds its
set's position: the set moves on, the cut stays failed, and it is built again, whole, only when its own data moves
(or the code does). This replaces, for failed cuts alone, "a cut whose work failed holds the set's position" above; a
cut held elsewhere, lost, that cannot advance by its keys, or with no file and no record still holds it as today.
Without a durable record this cannot be met: listings alone cannot tell a failed cut from a slow one, so a lost
position re-derives back to the failed cut's listing, rule 1 never creates a position while a failed first full
leaves its cut with no file, and a replica that did not see the failure proves the cut unchanged (reports'
``_set_walked``) or serves it a delta from the set's read (:func:`_own_start`) while it stands below the position.

- *The key.* In the caller's positions bucket, beside the set's position (the same memory R3 bucket, no TTL), one
  key a failed cut: ``<prefix>.<set segments>.<cut>`` under its own prefix (``FAILED_CUT_PREFIX``, the lease's
  ``stored_key`` as the position's), so the set's position key never shares a name with it. Its value, a few dozen
  bytes of JSON: the cut, the caller's version it failed at (``VersionChoice.version``, the data's), the caller's
  code identity (a string the caller gives: a new deploy tries again, as the 2026-12-09 ruling says), the copy
  position the build was pinned at, when (informational: never read for a decision), and the failure's type name.
- *Written* under the cut's claim, before the claim is let go and before the pass's compare-and-set of the set's
  position, by whoever ran the failed build: :func:`update_set` when the cut's own work in the pass raised (its
  choice, its computed tables, its keyed read, its write: a failed delta as much as a failed full); the caller,
  through one 3tears call (``record_failed``), when a full it writes after the pass (:attr:`Wrote.NO_FILE`,
  :attr:`Wrote.RESET`) fails. Create-only; found, it is replaced by compare-and-set at its revision only when it
  names an older version or another code, so two replicas failing the same cut at the same version leave one record
  (the first, its ``when`` kept) and count it once.
- *Not written* for: the writer refusing a version (``VersionOvertakenError`` alone: another replica wrote this
  version or a later one; the cut is at or past it, nothing failed; any other ``ValueError`` from the write is the
  cut's own failed write, recorded); a claim lost or held elsewhere (not this replica's build); a
  failure reading or checking the listing before the work starts (``Outcome.FAILED`` from the claim, not the build:
  infrastructure, the cut's state unknown, so it holds the position as today); :class:`FullBelowSetError` (rule 2:
  the pin is old, the next move tries again with a newer one); ``CancelledError``. 3tears tells these apart by
  where the exception came from (the claim's read, the writer's refusal, the cut's work), never by its text.
- *Cleared* (``clear_failed``) by the replica whose whole build of the cut succeeds: after its full is listed, under
  the same claim, delete at the revision read, once the listing reaches the record's pin on every table. A pass whose
  delta for a recorded cut lands clears it the same way. A later success on another replica (a full written by a
  replica that never read the record) is found by the next pass that reads the record: the cut's listing reaches the
  record's pin, so the record is stale and that pass deletes it. WHY the record's pin and not the set's position: a
  cut whose full failed after the pass held the position at its listing, so "at the set's position" would read a
  record written a moment ago as stale.
- *The failed names* (:data:`_FAILED_FIELD`): the set's position value names the cuts the set moved past while they
  had a record, names only (the details stay in the record's key), written by the same compare-and-set that moves the
  position past such a cut: the name and the move are one write, and a pass that loses the compare-and-set leaves no
  name. A name is dropped at a position write once that cut's listing reaches the position the pass read (its full
  landed); read from the named cut's pass, else from its ``live.json`` by name (no KV read: the value is read by the
  pass already). A value written before the names existed reads as naming none. Bounded by the set's cuts (about
  1.3 KB with every cut of a night-size set named, against NATS's 1 MiB value limit).
- *Every failed cut named, one read a set* (2026-12-10). WHY: a consumer proving the cuts a change did not name
  (reports' ``_set_walked_named``) read each one's record, one KV get a cut: after a reset and its refill, 100 of 102
  candidates of a one-state move, and on cobalt dev 886 unchanged cuts and most of a 41 s move. :func:`failed_names`
  answers instead from the set's value alone, one get a set, and says whether the answer is whole
  (:class:`NamesKnown`). It is whole when the value carries the mark (:data:`_NAMED_FIELD`): every cut of the set
  with a failed record is then named (a name may outlive its record, never the reverse). What keeps it whole:
  a failed record is written only after its cut's name (:func:`record_cut_failed`, the pass's own record): the name
  by compare-and-set on the set's value, or, the key absent, a value of names alone created for it (no position:
  every read of the position takes it as absent, and the settle that makes the position keeps the names). A name is
  dropped only when its cut's listing reaches the pass's start and the cut has no record still standing (one get by
  the record's key, a name dropped). The settle writes the names of the cuts it leaves out for a record, and marks
  the value: it read every cut's record after the key, and writes at the key's revision. A pass keeps the mark only
  when the value it read had it and, on a lost compare-and-set, the value found has it too. Older code never writes
  the mark, so a value it wrote reads as not whole, never as whole and wrong. Unmarked, the caller marks it once
  (:func:`name_failed_cuts`: one get a cut of the set, the record's key, then the compare-and-set); never on a read.
  The plain :func:`~threetears.core.collections.failed_cuts.record_failed` names nothing: a caller recording a cut's
  failure outside a pass calls :func:`record_cut_failed`. One gap stays, named: during a rolling upgrade a replica on
  code older than the mark can write a record without its name into a value a newer replica marked. A caller must not
  trust the mark while replicas older than it still write.
- *Rule 1* (:func:`_settle`, :func:`settle_set`): a cut with no file and a record, or named in the position's value,
  does not block the position; the lowest listing is taken over the other cuts. *A lost position* is re-derived the same way, so it is never
  made again from the failed cut's old listing (no range read from before the failure).
- *:func:`_held_at`*: a named cut with a record (read under its claim, or written in this pass) stands where the
  read reached, not at the pass's start; every other hold is as today. The record is written before the
  compare-and-set, so the position never passes a cut that has no record.
- *Hole 1, a delta from the set's read* (:func:`update_set`, beside :func:`_own_start`): a named cut with a record
  or named in the position's value, whose listing stands below the set's position on some table, is never served
  from the set's read; it is answered :attr:`Wrote.BEHIND`, nothing read or written, and the caller writes its full
  (as for :attr:`Wrote.RESET`). Decided by the record or the name, not the listing alone: every cut the changes did
  not name stands below the set's position as the set moves on, so a listing below it says nothing by itself (the
  design first said "the listing alone"; the code showed that wrong, 2026-12-09). A record lost while the position
  stays (only a hand: NATS loses the two together) leaves the name, so the cut is still built whole; with no record
  it holds the set's position as a cut with no record does. **Runbook: deleting a cut's record by hand is safe: the
  cut is built whole at its next pass.**
- *The caller's proof* (reports' ``_set_walked``, hole 2): an unnamed candidate whose version moved is proved
  unchanged only when it has no record. With one, it is not proved: at the same version and code it stays failed
  (said held), at another it is built whole.
- *A lost record* (a NATS restart: the bucket is memory, R3) is lost with the set's position, which lives in the same
  bucket, so the position is re-derived from every listing, the failed cut's included: the safe side. The cut holds
  the position as today; nothing is proved unchanged past it and no delta is served from a read it stands below. The
  cost is today's: each pass reads from the failed cut's old listing and names it again, until its next build. That
  build either succeeds (nothing to record) or fails and writes the record again, and the set moves on: it heals
  itself at the next failure or success, with nothing timed.
- *Reads, every one by key.* :func:`update_set`: one KV get a named cut held by this process, under its claim (its
  record's key), and none for a cut not named; a pass that names no cut reads nothing more than today; a pass with no
  failed cut reads one key a named cut, finding none. The failed names come with the position's own read; dropping
  one reads that cut's ``live.json`` when this pass did not name it. Rule 1 and a lost position's re-derivation: one get a cut of
  the set, the ``live.json`` read only for a cut with no record. The caller's proof: one get an unnamed candidate whose version moved. Writes:
  one create a failure, one delete a recovery. Nothing listed or scanned.
- *Bounds.* At most one key a cut of the set; no timer, poll or TTL; nothing grows with viewers or rows.
- *What an operator sees.* ``file_set_cut_failed_recorded_total`` (a record created or replaced) and
  ``file_set_cut_failed_cleared_total`` (deleted on success), no labels, so the cuts failed now are the difference
  summed over replicas (it skews across process restarts: each counts from zero; no gauge, which would need a listing
  of the keys); one error log line a record written (set, cut, version, code, why) and one info line a record
  cleared. A cut failed all night shows as a difference that does not return to zero.

**The keys' prefixes** (2026-12-09). Every key this module reads or writes in the caller's positions bucket leads with
a prefix the caller gives: ``position_prefix`` (the set's position, :data:`SET_POSITION_PREFIX` in the caller's
lease-stored form, ``KVLease.stored_key``) and ``failed_prefix`` (a cut's failed record, ``FAILED_CUT_PREFIX`` the same
way). Both are required keyword arguments, with no default. WHY: the bucket is shared, and a pod's grant on it covers
only its own owner scope (``<scope>.>``, ``subject_permissions.kv_owner_keys``); the caller owns its scope, so only it
can say the key its grant reaches. A default of the bare constant was a key outside every pod's grant: on a real pod
(2026-12-09) every failed-record read under it was refused, each costing the KV call's whole deadline, while every test
passed it because no test bucket checked a grant. Required, a caller that forgets one fails at type-check and at the
call, never on a live pod. The claims' and landed notes' keys need no such argument: they go through the lease, which
leads them with its scope itself.

Nothing here knows who reads a page: work is caused by a data change, never by a page load.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import pyarrow as pa
import pyarrow.compute as pc

from threetears.core.arrow_keys import PREFIX_WIDTH
from threetears.core.collections.cut_claims import (
    CUT_LEASE_PREFIX,
    CutClaims,
    CutFailure,
    CutKey,
    CutOutcome,
    CutPosition,
    CutStanding,
    FailedBy,
    ListedAt,
    Outcome,
    Recorded,
    reaches,
    standing_of,
)
from threetears.core.collections.cut_update_costs import CutUpdateCosts, Making, making
from threetears.core.collections.delta_list import (
    QuietSpans,
    RecordedPosition,
    delta_list_position,
    position_text,
    quiet_past,
)
from threetears.core.collections.epoch_change import EpochChangeReader, EpochLogNewest
from threetears.core.collections.failed_cuts import (
    FailedCut,
    clear_failed,
    read_failed,
    record_failed,
)
from threetears.core.collections.file_set_files import FileSetRedefinedError, VersionOvertakenError, listing_unfit
from threetears.core.collections.file_sets import FileSetSpec, FileSetVersion, FileSetWriter, SegmentRows
from threetears.core.collections.generation import split_generation_token
from threetears.core.collections.moved_keys import (
    CUT_COLUMN,
    EVERY_CUT,
    EVERY_SCOPE_CUT,
    CutRule,
    FileAsk,
    JobPool,
    KeysVerdict,
    MovedKeys,
    MovedSource,
    RangeWalks,
    UnknownReason,
    lifted_by_data_marks,
    moved_keys,
)
from threetears.core.collections.moved_rows import (
    CannotAdvanceReason,
    CopyAt,
    MovedRows,
    RowsReason,
    RowsVerdict,
    moved_rows,
)
from threetears.core.collections.volume_fulls import every_full_data_mark, full_data_marks
from threetears.core.coordination import KVLease
from threetears.core.frozen_state import EMPTY, frozen
from threetears.core.process_workers import ProcessWorkers
from threetears.nats.kv import KvBucketLike
from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter

__all__ = [
    "SET_POSITION_PREFIX",
    "CannotAdvance",
    "CannotAdvanceKind",
    "ComputedTables",
    "CutUpdate",
    "CutWrite",
    "FailedNames",
    "FullBelowSetError",
    "NamesKnown",
    "SetSettled",
    "SetUpdate",
    "UpdatePass",
    "VersionChoice",
    "VersionChoices",
    "Wrote",
    "check_full",
    "failed_names",
    "name_failed_cuts",
    "record_cut_failed",
    "set_position_key",
    "settle_set",
    "update_cut",
    "update_cuts",
    "update_set",
    "write_cut_update",
]

log = get_logger(__name__)

#: each cut's pass, by what it wrote (:class:`Wrote`, by name): ``cannot_advance`` is the typed "cannot" with nothing
#: behind it, the cut standing where its listing stands
_PASSES = counter(
    "file_set_cut_passes_total",
    description="passes of a claimed file-set cut, by what they wrote (written, nothing_moved, cannot_advance: a "
    "table cannot advance by its keys, nothing written; no_file: the cut needs its first full; behind: the cut stands "
    "below the set's position, the caller writes it whole; redefined: the cut's files were written under another "
    "definition, the caller writes it whole)",
    label_names=("wrote",),
)

#: an update that read nothing: its counts are all zero
_NOTHING_READ: Final = MovedKeys(tables=EMPTY, segment=None)
#: a pass's costs before they are counted (and a cut with no file's, which reads nothing)
_NO_COSTS: Final = CutUpdateCosts.of(_NOTHING_READ, [], [], 0)


class Wrote(StrEnum):
    """what one cut's pass wrote."""

    #: the cut's next version, its delta (and any bundle or full the writer's tiering filled)
    WRITTEN = "written"
    #: nothing moved for the cut in the commits read: no file, no version. Also a cut offered the very number its
    #: listing names already by a caller whose copy holds no commit past it (``VersionChoice.no_commit_past``):
    #: nothing written, and the set held where the pass read it (:attr:`CutWrite.reached` None)
    NOTHING_MOVED = "nothing moved"
    #: a table cannot be advanced by its keys (:class:`CannotAdvance`): nothing written, no table's part either, and
    #: nothing written in its place
    CANNOT_ADVANCE = "a table cannot advance by its keys"
    #: the cut has no file: its first is a full, the cold start's
    NO_FILE = "the cut has no file"
    #: a commit in the range reset a table (its file clears the empty prefix) and the caller asked to write a reset
    #: whole (``write_cut_update(whole_on_reset=True)``): nothing written here, no row read; the caller writes the cut's
    #: full from the copy, reaching :attr:`CutWrite.reached`
    RESET = "a table was reset: the caller writes the cut whole"
    #: the cut's listing stands below the set's position on some table (a failed cut the set moved past): its keys are
    #: never taken from the set's read, which would skip the changes between; nothing written here, no row read; the
    #: caller writes the cut's full, as for :attr:`RESET` (``check_full`` lets a full at its pin land)
    BEHIND = "the cut stands below the set's position: the caller writes the cut whole"
    #: the cut's files were written under another definition than the spec given (the writer's
    #: ``FileSetRedefinedError``: a table declared with other columns, or one its full does not hold), or its listing
    #: records no position for a table of the pass (a table the set gained after it was written): nothing written here,
    #: no delta left unlisted; the caller writes the cut's full, at a version above the live one, over the files it has,
    #: which stay served until then (stale, never missing). Unlike :attr:`RESET` nothing of the old files is wrong to
    #: show; they lack what the new definition adds. Held like :attr:`RESET` (the set's position waits for its full)
    REDEFINED = "the cut's files were written under another definition: the caller writes the cut whole"


class CannotAdvanceKind(StrEnum):
    """which stage found that a table cannot be advanced by its keys."""

    #: its moved keys are unknown (``KeysVerdict.UNKNOWN``: ``MovedTable.reason``), found before the copy is read
    KEYS_UNKNOWN = "keys unknown"
    #: the copy refused the keyed read (``RowsVerdict.CANNOT_ADVANCE`` with its keys known: ``PartNotInKeyOrderError``,
    #: ``MisshapenTableError``); the next pass reads the same keys again
    COPY_REFUSED = "the copy refused the keyed read"
    #: a key prefix the change cleared cannot be said exactly in the file-set table's key (``RowsReason.PREFIX_UNSAYABLE``),
    #: found before the copy is read
    PREFIX_UNSAYABLE = "a cleared prefix the file-set key cannot say"


@dataclass(frozen=True, slots=True)
class CannotAdvance:
    """one table of one cut that this pass cannot advance by its keys, and why: a typed result with nothing behind it.
    Nothing republishes, rebuilds or replaces the table or the cut; the cut stands where its listing stands, and the
    pass counts it (``CutUpdateCosts.cannot_advance``).

    :ivar cut: the cut
    :ivar table: the table
    :ivar kind: which stage found it, from :attr:`reason`
    :ivar why: the reason as text for the log, as the stage that found it says it (``MovedTable.why``, and in
        brackets the list's read that decided it, ``MovedTable.detail``, when there is one; or the keyed read's
        refusal); never read for the reason
    :ivar upto: the copy's position for the table (``MovedTable.upto``), for the log line
    :ivar reason: the reason, typed where the stage decided it (``moved_rows.CannotAdvanceReason``: ``MovedTable.reason``
        or ``CutTableRows.reason``): what ``CutUpdateCosts.cannot_advance`` counts by
    :ivar token: the epoch whose record made the keys unknown (``MovedTable.decided_by``, 3tears
        ``DeltaRangeKeys.token``), said in the pass's log line; None when the range itself decided it, or the copy
        refused. Why (reports dev round 1, 2026-12-09): 565 cuts logged "keys unknown" with no record named, and the
        record (a load's) had to be found by hand
    """

    cut: CutKey
    table: str
    kind: CannotAdvanceKind
    why: str
    upto: str
    reason: CannotAdvanceReason
    token: str | None = None


@dataclass(frozen=True, slots=True)
class CutWrite:
    """one cut's pass, as it ended.

    :ivar cut: the cut
    :ivar wrote: what it wrote
    :ivar costs: what it cost (zero reads for :attr:`Wrote.NO_FILE`; on a set's pass, :func:`update_set`, the shared
        read of the changes' keys is the set's, :attr:`SetUpdate.read_costs`, never a cut's)
    :ivar version: the version's record, for :attr:`Wrote.WRITTEN`; None otherwise
    :ivar start: the positions the file starts from (the listing's), for :attr:`Wrote.WRITTEN`
    :ivar reached: the positions it reaches, for :attr:`Wrote.WRITTEN`: what the next pass starts from; for
        :attr:`Wrote.NOTHING_MOVED`, the positions the keys read reached (where the cut stands in content, its listing
        unmoved: what a set's pass, :func:`update_set`, advances the set's position by), or None when the caller's
        number is the one its listing names already (the set held); None otherwise
    :ivar cannot_advance: each table that cannot be advanced by its keys, for :attr:`Wrote.CANNOT_ADVANCE`
    :ivar own_read: on a set's pass, the cut read its own range (it stood past the set's position) instead of the
        set's one read; False otherwise
    """

    cut: CutKey
    wrote: Wrote
    costs: CutUpdateCosts
    version: FileSetVersion | None = None
    start: CutPosition | None = None
    reached: CutPosition | None = None
    cannot_advance: tuple[CannotAdvance, ...] = ()
    own_read: bool = False


@dataclass(frozen=True, slots=True)
class CutUpdate:
    """one cut's claim and, when this process held it and was behind, its pass.

    :ivar outcome: the claim's outcome (``cut_claims.Outcome``: ``ADVANCED`` when a file was listed, ``UNCHANGED``
        when the pass wrote nothing, ``HELD_ELSEWHERE`` with nothing read, ``CURRENT``, ``LOST``, ``FAILED``, its
        exception on ``CutOutcome.error``)
    :ivar write: the pass; None when none ran (held elsewhere, current) or it failed
    :ivar failed: on a set's pass, the cut's failed record as the pass left it (read under its claim, or written for
        its work failing in the pass; ``failed_cuts.FailedCut``): the caller compares its version and code before
        writing the cut whole; None when it has none, or it was not read (held elsewhere, current)
    """

    outcome: CutOutcome
    write: CutWrite | None
    failed: FailedCut | None = None

    @property
    def error(self) -> Exception | None:
        """why the cut's claim failed (``CutOutcome.error``): the exception its pass raised (the writer refusing a
        version at or below the listing's, a caller's choice or computed tables failing, a read failing) or
        ``cut_claims.AdvanceNotListedError``; None unless the outcome is ``FAILED``. Which outcomes hold a set's
        position is unchanged by it (:func:`_held_at` reads the outcome alone).

        :return: the exception, or None
        :rtype: Exception | None
        """
        return self.outcome.error


@dataclass(frozen=True, slots=True)
class UpdatePass:
    """what one pass reads from: the process's own, nothing of any reader's.

    :ivar pool: the worker pool (``ComputeWorkers.pool``): the reading stages' jobs
    :ivar reader: the epoch change log (read for the tail the durable list has not reached)
    :ivar delta_root: the delta files' root (``delta_files_root``), which holds the durable lists
    :ivar list_workers: the process workers the lists' blocks are read in
    :ivar asks: what asks the pipeline's writer for a delta file that could not be read
    :ivar sources: the set's source tables, each with the set's ``CutRule`` (``MovedSource.cuts``: one rule for the
        set). A source's locator is the copy's (``CopyAt.rules[table].locator``), whatever the source says, so a clear
        by locator value is filed under its scope's cut when the range's keys say it
    :ivar copy: the copy at the position the pass brings the cuts to, its version leased by the caller for the pass
    :ivar wanted: that position, per source table (the copy's tokens)
    :ivar data_time: the time of the copy's data at it, aware: each version's ``data_time``
    :ivar every: each cut takes every key of every table (a set cut whole: its one cut); False for a set cut by scope
    :ivar walks: the caller's pass's range walks, shared by every set's read in it (``moved_keys.RangeWalks``: a range
        walked once a pass, whatever the number of sets reading it); None walks each read's ranges for it alone
    """

    pool: JobPool
    reader: EpochChangeReader
    delta_root: Path
    list_workers: ProcessWorkers
    asks: FileAsk
    sources: tuple[MovedSource, ...]
    copy: CopyAt
    wanted: CutPosition
    data_time: datetime
    every: bool = False
    walks: RangeWalks | None = None


def _sources(at: UpdatePass) -> list[MovedSource]:
    """the pass's sources, each with the copy's locator for its table (a clear by locator value filed under its
    scope's cut when the range's keys say it, ``moved_keys._located_cuts``)."""
    sources: list[MovedSource] = []
    for source in at.sources:
        rule = at.copy.rules.get(source.table)
        sources.append(replace(source, locator=None if rule is None else rule.locator))
    return sources


def _unknown(cut: CutKey, moved: MovedKeys) -> tuple[CannotAdvance, ...]:
    """each table whose moved keys are unknown: decided before the copy is read, so such a pass reads no row."""
    return tuple(
        CannotAdvance(
            cut=cut,
            table=table.source.table,
            kind=CannotAdvanceKind.KEYS_UNKNOWN,
            why=_said(table.why or table.reason, table.detail),
            upto=table.upto,
            reason=table.reason,
            token=table.decided_by,
        )
        for table in moved.tables.values()
        if table.reason is not None
    )


def _said(why: str, detail: str | None) -> str:
    """a table's reason as text for the log, with the list's read that decided it when there is one
    (``MovedTable.detail``). Why (dev round 2, 2026-12-10): 612 cuts logged ``list_behind_log`` alone, and which walk of
    the log decided it, from where to where, had to be dug out by hand."""
    return why if detail is None else f"{why} ({detail})"


def _refused(cut: CutKey, rows: MovedRows) -> tuple[CannotAdvance, ...]:
    """each table the copy refused to read by key, or whose cleared prefix its file-set key cannot say."""
    stuck: list[CannotAdvance] = []
    for table in rows.tables.values():
        if table.verdict is RowsVerdict.CANNOT_ADVANCE and table.reason is not None:
            unsayable = table.reason is RowsReason.PREFIX_UNSAYABLE
            stuck.append(
                CannotAdvance(
                    cut=cut,
                    table=table.table,
                    kind=CannotAdvanceKind.PREFIX_UNSAYABLE if unsayable else CannotAdvanceKind.COPY_REFUSED,
                    why=table.why or table.reason,
                    upto=table.moved.upto,
                    reason=table.reason,
                )
            )
    return tuple(stuck)


def _changes(
    rows: MovedRows,
) -> tuple[dict[str, SegmentRows], dict[str, SegmentRows], dict[str, tuple[SegmentRows | pa.Table, ...]]]:
    """each table's upserts, deletes and cleared prefixes, where the reading jobs left them: lent to the writer, never
    copied (the empty prefix, which has no row, a table of no column)."""
    upserts = {name: table.upserts for name, table in rows.tables.items() if table.upserts is not None}
    deletes = {name: table.deletes for name, table in rows.tables.items() if table.deletes is not None}
    cleared = {name: table.cleared for name, table in rows.tables.items() if table.cleared}
    return upserts, deletes, cleared


def _sizes(record: FileSetVersion) -> tuple[int, int]:
    """the files a version wrote and their bytes: each file's plain bytes and its stored gzip's."""
    files = 0
    written = 0
    for entry in record.written:
        files += 1
        written += int(entry["bytes"]) + int(entry.get("gzip_bytes", 0))
    return files, written


async def _write(
    at: UpdatePass,
    writer: FileSetWriter,
    spec: FileSetSpec,
    standing: Recorded,
    moved: MovedKeys,
    rows: MovedRows,
    choice: VersionChoice,
    computed: ComputedTables | None = None,
    live: Mapping[str, Any] | None = None,
) -> tuple[FileSetVersion, CutPosition]:
    """the cut's next version: its rows lent to the writer, its positions the listing's and the moved keys'; its number
    and time the caller's when it gives them (:class:`VersionChoice`); the caller's computed tables with them
    (:attr:`VersionChoice.computed`). ``live`` is the cut's live record as the pass already read it under the claim
    (a set's pass that asked the caller's choice with it, :func:`_live_of`); None reads it here, once.

    :raises LookupError: when the cut's listing went between the claim's read and this one
    """
    if live is None:
        live = await _live_of(writer, spec.set_name, spec.cut)
    reached = {name: table.recorded for name, table in moved.tables.items()}
    # the listing's own position for every table the file reaches: the range each table's keys were read from (on a
    # set's pass, a cut standing before the set's position starts from its own: nothing between named it)
    start = {name: standing.reached[name] for name in reached}
    upserts, deletes, cleared = _changes(rows)
    number = int(live["version"]) + 1 if choice.version is None else choice.version
    data_time = at.data_time if choice.data_time is None else await choice.data_time(upserts)
    written = spec
    if computed is not None:
        # the caller's computed tables ride in the same version as the source rows: each group it recomputed is its
        # prefix cleared and its whole new rows written (a reader applies the clears before the rows)
        upserts = {**upserts, **computed.rows}
        cleared = {**cleared, **{name: tuple(prefixes) for name, prefixes in computed.cleared.items()}}
        written = spec if computed.spec is None else computed.spec
    try:
        record = await writer.write_version(
            written,
            number,
            upserts,
            deletes,
            data_time=data_time,
            start=start,
            reached=reached,
            # only when some table clears: a version without one crosses to the writer as it always did
            cleared=cleared or None,
            data_version=choice.data_version,
        )
    except VersionOvertakenError as exc:
        # the writer refused the version (another writer listed it or a later one): not the cut's own build failing,
        # so a set's pass records no failed cut for it (``cut_claims.FailedBy.WRITER_REFUSAL``); the claim answers the
        # error itself. Any other ``ValueError`` from the write (a change to a table the set does not declare, say) is
        # the cut's own write failing: it is raised as it is, the claim's ``FailedBy.CUT_WORK``, a failed cut recorded
        # as any build failure is (the owner, 2026-12-09: told by its type, never by ``ValueError``)
        raise CutFailure(FailedBy.WRITER_REFUSAL, exc) from exc
    return record, reached


def _number_listed(cut: CutKey, live: Mapping[str, Any], number: int, standing: Recorded, moved: MovedKeys) -> bool:
    """whether the caller's number for the cut's next version (:attr:`VersionChoice.version`) is the very number its
    listing names already, said in the log when it is; asked only of a caller that vouches its copy holds no commit
    past that number (:attr:`VersionChoice.no_commit_past`). Memory only: ``live`` is the record read under the claim.

    WHY nothing is written then (cobalt dev, a reports pod roll of 2026-12-12 13:29Z-13:37Z, no reset, no new data
    since 13:24Z: 116 ERROR lines ``CutClaims._held_to``, each with a second one from the caller): the caller's number
    is its copy's newest data version, so a listing at that number holds every commit the caller's copy holds. The
    restarted pods' writer moved the log past the cuts' listings with no commit (lsf_projections recovered
    from its leftover delta files, 76,905 keys over 51 states, and the quiet tables' fulls moved to the log's head):
    every manifest and both new copies stayed at 7736, the number the cuts already listed (County Comparison's 51
    among them, listed at 720687 and 720778, read to 721013). Each pass offered 7736 again; the writer answers a listed
    number with the record it lists (``file_set_files._already``), nothing saved, and the claim, reading the listing
    again, failed the cut (``AdvanceNotListedError``), at every pass, until a commit moved the copy's number. Now the
    pass writes nothing and holds the set where it read (the safe side, as that failure held it): the cut's next
    version, at the next commit's number, is read from its own listing and carries every record since, so no move is
    lost. A number below the listing's is the writer's refusal as ever (``VersionOvertakenError``)."""
    listed = int(live["version"]) == number
    if listed:
        log.info(
            "file-set cut: the version's number is the one its listing names already (nothing committed past what its "
            "files hold); nothing is written at it",
            extra={
                "extra_data": {
                    "set": cut.set_name,
                    "cut": cut.cut,
                    "version": number,
                    "listed": dict(standing.reached),
                    "read_to": {name: table.recorded for name, table in moved.tables.items()},
                }
            },
        )
    return listed


def _unread(moved: MovedKeys) -> MovedKeys:
    """the set's one read as a cut's pass counts it: every table's verdict, waits and filed clears, and none of the
    read's own counts (the files, key rows and list blocks are the set's, counted once on
    :attr:`SetUpdate.read_costs`). A row a source table, no key row touched."""
    tables = {
        name: replace(table, files_read=0, key_rows_read=0, list_blocks_read=0) for name, table in moved.tables.items()
    }
    return MovedKeys(tables=frozen(tables), segment=None)


async def _pass(
    at: UpdatePass,
    writer: FileSetWriter,
    spec: FileSetSpec,
    cut: CutKey,
    standing: Recorded,
    made: Making,
    shared: MovedKeys | None = None,
    start: CutPosition | None = None,
    choice: VersionChoice | None = None,
    live: Mapping[str, Any] | None = None,
    rekeyed: Rekeyed | None = None,
) -> CutWrite:
    """the cut's pass (:func:`_read_and_write`), unless its listing records no position for a table the pass reads
    to (``at.wanted``): a table the set gained after the cut was written; or its files record another definition than
    ``spec`` (other columns or another key, :func:`_listed_unfit`). Then nothing is read or written and the answer is
    :attr:`Wrote.REDEFINED`: the cut is written whole, its full reaching every table. Decided from the standing the
    claim read already (its ``live.json``), a compare of table names and digests; before it, the range read keyed
    every table by the listing's position and failed on the one it lacks (``KeyError``), every pass, never healing,
    and a cut whose key changed had its keys read against the copy's files keyed the old way and was refused
    (``moved_keys.DeltaKeyMismatchError``) before its write could say it was redefined."""
    lacking = sorted(set(at.wanted) - set(standing.reached))
    if lacking:
        answer = CutWrite(cut, Wrote.REDEFINED, _NO_COSTS, own_read=start is not None)
        log.info(
            "file-set cut: its listing records no position for a table of the pass; written whole",
            extra={"extra_data": {"set": cut.set_name, "cut": cut.cut, "tables": lacking}},
        )
    elif _listed_unfit(cut, standing, spec):
        answer = CutWrite(cut, Wrote.REDEFINED, _NO_COSTS, own_read=start is not None)
    else:
        answer = await _read_and_write(at, writer, spec, cut, standing, made, shared, start, choice, live, rekeyed)
    return answer


def _listed_unfit(cut: CutKey, standing: Recorded, spec: FileSetSpec) -> bool:
    """whether the cut's listing records another definition than ``spec`` (``file_set_files.listing_unfit``: a table
    held with other columns or another key, or one its full lacks), logged with why when it does. The owner's ruling,
    2026-12-11 06:06Z: a key change is a definition change, rebuilt whole; so the cut reads no key, which a range of
    the copy's files keyed the old way would refuse. Memory only: the listing the claim read."""
    unfit = listing_unfit(standing.defined, spec.tables)
    if unfit:
        log.info(
            "file-set cut: its files were written under another definition; written whole, no key read",
            extra={"extra_data": {"set": cut.set_name, "cut": cut.cut, "unfit": list(unfit)}},
        )
    return bool(unfit)


async def _read_and_write(
    at: UpdatePass,
    writer: FileSetWriter,
    spec: FileSetSpec,
    cut: CutKey,
    standing: Recorded,
    made: Making,
    shared: MovedKeys | None,
    start: CutPosition | None,
    choice: VersionChoice | None,
    live: Mapping[str, Any] | None,
    rekeyed: Rekeyed | None = None,
) -> CutWrite:
    """the reads and the write, inside one tally (``making``), so the L3 requests of all of them are counted. With
    ``shared`` (a set's one read, :func:`update_set`) the cut's keys are taken from it and it is not closed here;
    otherwise the cut's own range is read from ``start`` (the listing's, by default) and closed with the pass. ``choice``
    is the cut's own (:class:`VersionChoice`), the same on either path; None for the defaults. ``live`` is the cut's
    live record when the caller already read it under the claim (the write takes its number from it, no read again);
    None reads it at the write.

    **A reset's keys** (``moved_keys(whole_on_reset=)``). The cut's own read is asked with its choice's
    :attr:`VersionChoice.whole_on_reset`: a table whose range clears the whole table is then read for its files' words
    alone, no key, since the cut is answered :attr:`Wrote.RESET`, or a table that cannot advance, and neither reads a
    key. A set's one read left such a table's keys unread (:attr:`MovedKeys.keys_unread`) is taken from ``rekeyed``
    instead by a cut writing the reset as a delta (``whole_on_reset`` False): the set's range read again with every
    key, once for the set, its job counted on the first cut that asked."""
    owned = shared is None
    chosen = VersionChoice() if choice is None else choice
    moved = shared
    counted: MovedKeys | None = None
    if moved is None:
        moved = await moved_keys(
            made.pool,
            at.reader,
            _sources(at),
            standing.reached if start is None else start,
            at.wanted,
            at.delta_root,
            list_workers=at.list_workers,
            asks=at.asks,
            walks=at.walks,
            whole_on_reset=chosen.whole_on_reset,
        )
        counted = moved
    elif moved.keys_unread and not chosen.whole_on_reset:
        if rekeyed is None:
            raise ValueError("a set's read left a reset's keys unread, and nothing reads them again")
        moved, first = await rekeyed.keys(made.pool)
        counted = moved if first else None
    if counted is None:
        counted = _unread(moved)
    rows: MovedRows | None = None
    # the caller's number is the one the cut's listing names already (:func:`_number_listed`): nothing written
    listed = False
    try:
        answer = CutWrite(cut, Wrote.CANNOT_ADVANCE, _NO_COSTS, cannot_advance=_unknown(cut, moved))
        vouched = chosen.version is not None and chosen.no_commit_past
        if not answer.cannot_advance and vouched and not (chosen.whole_on_reset and _resets(moved)):
            # read once here under the claim when the caller did not hand it, and handed on to the write
            live = await _live_of(writer, spec.set_name, spec.cut) if live is None else live
            listed = chosen.version is not None and _number_listed(cut, live, chosen.version, standing, moved)
        if listed and chosen.computed is not None:
            # the caller's computed tables would make any named cut a version: nothing of the copy is read for one
            # that cannot be written
            answer = CutWrite(cut, Wrote.NOTHING_MOVED, _NO_COSTS)
        elif not answer.cannot_advance and chosen.whole_on_reset and _resets(moved):
            # decided before the copy is read: the reset's rows written back are the whole table of the cut, which
            # the caller's full reads once; a keyed read of them here would be that read twice
            answer = CutWrite(
                cut,
                Wrote.RESET,
                made.costs(counted, []),
                reached={name: table.recorded for name, table in moved.tables.items()},
                own_read=start is not None,
            )
        elif not answer.cannot_advance:
            rows = await moved_rows(made.pool, moved, _source_spec(spec, moved, chosen), at.copy, every=at.every)
            answer = _decided(cut, rows)
        # a listed number writes nothing; it holds the set where the pass read it (reached None), as a failed advance
        # did, never moving it past a listing the read went beyond
        held = listed and (answer.wrote is Wrote.WRITTEN or chosen.computed is not None)
        if held:
            answer = CutWrite(cut, Wrote.NOTHING_MOVED, _NO_COSTS)
        computed: ComputedTables | None = None
        if chosen.computed is not None and not held and answer.wrote in (Wrote.WRITTEN, Wrote.NOTHING_MOVED):
            # asked once the source rows are known and nothing stops the version: a caller's failure raises, and
            # nothing is written for the cut
            computed = await chosen.computed(moved)
            if computed.rows or computed.cleared:
                answer = replace(answer, wrote=Wrote.WRITTEN)
        if answer.wrote is Wrote.WRITTEN and rows is not None:
            try:
                record, reached = await _write(at, writer, spec, standing, moved, rows, chosen, computed, live)
            except FileSetRedefinedError as exc:
                # the writer refused before saving anything: the live files are of another definition. Written whole
                # by the caller, as a reset is, reaching where the keys read reached; nothing to record as failed
                answer = CutWrite(
                    cut,
                    Wrote.REDEFINED,
                    made.costs(counted, [rows]),
                    reached={name: table.recorded for name, table in moved.tables.items()},
                    own_read=start is not None,
                )
                log.info(
                    "file-set cut: its files were written under another definition; written whole",
                    extra={"extra_data": {"set": cut.set_name, "cut": cut.cut, "unfit": list(exc.unfit)}},
                )
            else:
                files, written = _sizes(record)
                costs = made.costs(
                    counted,
                    [rows],
                    files_written=files,
                    bytes_written=written,
                    rows_written=rows.emitted,
                    prefixes_written=rows.prefixes_cleared,
                    write_costs=record.costs,
                )
                answer = CutWrite(
                    cut,
                    Wrote.WRITTEN,
                    costs,
                    version=record,
                    start=record.positions.start,
                    reached=reached,
                    own_read=start is not None,
                )
                if chosen.wrote is not None:
                    # under the claim, before its landed note (:attr:`VersionChoice.wrote`)
                    await chosen.wrote(record)
        elif answer.wrote is not Wrote.RESET:
            nothing_moved = answer.wrote is Wrote.NOTHING_MOVED and not held
            answer = CutWrite(
                cut,
                answer.wrote,
                made.costs(counted, [] if rows is None else [rows]),
                reached={name: table.recorded for name, table in moved.tables.items()} if nothing_moved else None,
                cannot_advance=answer.cannot_advance,
                own_read=start is not None,
            )
    finally:
        # the reading jobs' results closed once the writer has its answer (``SegmentRows``: kept open until then); a
        # set's one read is the set's to close, once every cut has read from it.
        # WHY awaited (cobalt dev, two reports pods, 30 minutes of a replayed night): closed synchronously here, the
        # tables' frees ran on the loop thread, their turns sleeps on the loop itself: with update_set's close, 228 of
        # the 283 loop stalls, 23.7 of 27.4 stalled seconds (longest 0.27 s). ``aclose`` frees on a thread, handing the
        # loop its turns. The moved keys' result is let go even when the rows' let-go fails
        try:
            if rows is not None:
                await rows.aclose()
        finally:
            if owned and moved.segment is not None and not moved.kept:
                await moved.segment.aclose()
    return answer


@dataclass(frozen=True, slots=True)
class VersionChoice:
    """what a caller of :func:`write_cut_update` decides of the version written, beyond its rows; on a set's pass, one
    a cut (``update_set(choices=)``).

    WHY (reports, 2026-12-07, the owner's rulings on the browser's fulls): a caller whose version numbers are its data's
    own (a cut's version is the epoch of the data it holds, which its finish check and its readers compare) cannot
    take the listing's next number; one whose version's time is its rows' newest data time cannot give one time for a
    whole pass; and one whose readers cannot apply a reset's clear (the empty prefix) as a delta writes a reset as the
    cut's full, once, on the move that carries it.

    :ivar version: the version's number; None for the listing's next (the default). The writer refuses a number at or
        below the listing's (``VersionOvertakenError``, the pass's ``FailedBy.WRITER_REFUSAL``; the listing's own
        number is answered its listed record, and the claim fails the cut), unless :attr:`no_commit_past` says the
        caller's copy holds nothing past it. A change to a source
        every cut reads (``MovedSource.every_cut``) names cuts none of whose own scopes moved: a caller numbering a
        cut by its own scopes' epochs must count that source's in too, or such a cut is offered the number it lists
    :ivar data_time: the version's time from its upserts as the writer is lent them (``table -> SegmentRows``), asked
        once the rows are read and before the write; None for the pass's :attr:`UpdatePass.data_time`
    :ivar whole_on_reset: a range that reset a table (its file clears the empty prefix) writes nothing and answers
        :attr:`Wrote.RESET` with the positions the keys reached, the copy not read; False writes the clear and the rows
        as a delta (the default)
    """

    version: int | None = None
    data_time: Callable[[Mapping[str, SegmentRows]], Awaitable[datetime]] | None = None
    whole_on_reset: bool = False
    computed: Callable[[MovedKeys], Awaitable[ComputedTables]] | None = None
    """the caller's computed tables of the version (:class:`ComputedTables`), asked with the pass's moved keys once the
    source rows are read, when nothing stops the version (no table that cannot advance, no reset written whole). Its
    tables are the spec's tables that are not among the pass's sources: the copy is never read for them. A caller's
    error raises out of the pass, nothing written. None for none (the default)"""
    no_commit_past: bool = False
    """the caller vouches that its copy holds no commit past :attr:`version` (its newest data version is that number
    or below): offered the very number the cut's listing names already, the pass then writes nothing, answers
    :attr:`Wrote.NOTHING_MOVED` and holds the set where it read (:func:`_number_listed`). False (the default): that
    number is the writer's answer as ever, the claim failing the cut, loudly, so a caller that numbers a cut by its own
    scopes' epochs alone while another source moved it is never passed over in silence.

    WHY the caller's word and not the number alone (cobalt dev, a reports pod roll of 2026-12-12 13:29Z): only the
    caller knows its number is its copy's newest data version; the same listed number offered with a commit past it is a
    caller's misnumbering, which must stay loud (``test_a_change_to_a_source_every_cut_reads_...``)."""
    wrote: Callable[[FileSetVersion], Awaitable[None]] | None = None
    """told the version's record (:class:`FileSetVersion`) as the writer answered it, once it is written and before
    the pass returns: on a set's pass under the cut's claim, so before the claim announces the cut's landed note
    (``CutClaims(landed=)``). Its error raises out of the pass, the version already written. None for none (the
    default).

    WHY (reports, 2026-12-11, plan 3 chunk 16): a replica follows its own set's landed notes, and a note for a version
    its index does not name yet makes it read the cut's ``live.json`` by name. On a set's pass the caller heard what a
    cut wrote only once :func:`update_set` returned, after every cut's note was announced: each of its own writes was
    read back once, one ``live.json`` a written cut. Told here, its index names the version before the note, and none
    is read back."""
    data_version: int | None = None
    """the caller's version of the data the version's rows are read at, listed with its files, its record and the
    live chain (``FileSetWriter.write_version(data_version=)``, ``FileSetPositions.data_version``); None lists none (the
    default).

    WHY apart from :attr:`version` (owner-approved, cobalt dev 2026-12-16): a caller's number may name no data (a hand
    rebuild's fresh number) and a listing's positions can move with no data change, so a check holding a cut's files to
    a copy judged three hand-rebuilt reports (155 cuts, numbered 30186-30188 from a copy at data version 30151) as
    files ahead of it for good. The data version names the data the files hold."""


#: a set's pass's choice for each cut it writes (``update_set(choices=)``): asked with the cut and its live record as
#: the pass read it under the cut's claim (``FileSetWriter.live(with_times=True)``: ``{version, data_time, files,
#: times}``, never None: a cut with no file is never asked), answering the cut's :class:`VersionChoice`.
#:
#: WHY two arguments, not a frozen argument object (reports, 2026-12-08, "Gaps for the reports switch" in
#: ``design-frontend-full-and-delta-loads.md``): a consumer works out the version's data time and whether the cut's
#: first view may be carried from the cut's live record, and would otherwise read ``live.json`` again per named cut.
#: The record is the one thing the choice needs beyond the cut, and the pair reads as the claims' own advance does
#: (``cut_claims.Advance``: the cut, then what was read of it); an object around two fields would only be unpacked.
VersionChoices = Callable[[CutKey, Mapping[str, Any]], Awaitable[VersionChoice]]


async def _live_of(writer: FileSetWriter, set_name: str, cut: str) -> Mapping[str, Any]:
    """the cut's live record, its time index with it (the same ``live.json`` read: what a choice works a data time and
    a first view's carry from), read once under the claim.

    :raises LookupError: when the cut's listing went while the cut was claimed
    """
    live = await writer.live(set_name, cut, with_times=True)
    if live is None:
        raise LookupError(f"file set {set_name}/{cut}: its listing went while the cut was claimed")
    return live


@dataclass(frozen=True, slots=True)
class ComputedTables:
    """what a caller computed from a pass's moved keys, written in the same version as the source rows: each group it
    recomputed replaced whole, its prefix cleared and its whole new rows written (a group left with no row is a clear
    with no row).

    WHY (reports, 2026-12-07, the owner's ruling 1 on the browser's fulls, "computed panels ship as group
    replacements"): a table computed from the sources (a panel's rows per race) has no key the pipeline's changed-key
    lists name, so the caller finds the groups the moved keys touch, recomputes those alone, and ships each whole. In
    the source rows' version, so a reader never sees one without the other, and the cut's recorded position covers
    both: a restarted caller recomputes only the groups changed since.

    :ivar rows: table -> the recomputed groups' rows (``pyarrow.Table`` or :class:`SegmentRows`, lent by the caller and
        released by it once the pass returns)
    :ivar cleared: table -> the recomputed groups' prefixes (``write_version(cleared=)``'s form: the key's first
        columns, one prefix a row)
    :ivar spec: the cut's files as written, when the computed tables' columns are known only once computed; None for
        the spec the pass was given
    """

    rows: Mapping[str, pa.Table | SegmentRows] = EMPTY
    cleared: Mapping[str, Sequence[pa.Table | SegmentRows]] = EMPTY
    spec: FileSetSpec | None = None


def _source_spec(spec: FileSetSpec, moved: MovedKeys, choice: VersionChoice) -> FileSetSpec:
    """the spec's tables the copy is read for: with a caller's computed tables, the pass's sources alone."""
    if choice.computed is None:
        return spec
    return replace(spec, tables={name: table for name, table in spec.tables.items() if name in moved.tables})


def _resets(moved: MovedKeys) -> bool:
    """whether a table's range clears the empty prefix (a reset: every row of the table, so of every cut). The prefixes
    are a few a commit, typed (``arrow_keys.prefix_table_schema``): a compare over their width column."""
    for table in moved.tables.values():
        prefixes = table.prefixes
        if prefixes is not None and prefixes.num_rows and bool(pc.any(pc.equal(prefixes[PREFIX_WIDTH], 0)).as_py()):
            return True
    return False


def _decided(cut: CutKey, rows: MovedRows) -> CutWrite:
    """what the cut's rows let this pass write: a version, or nothing and why (the order is the first that holds: a
    table that cannot advance, nothing moved). A prefix cleared for the cut is a change even with no row under it
    written back: the version says it."""
    stuck = _refused(cut, rows)
    wrote = Wrote.WRITTEN
    if stuck:
        wrote = Wrote.CANNOT_ADVANCE
    elif not rows.emitted and not rows.prefixes_cleared:
        wrote = Wrote.NOTHING_MOVED
    return CutWrite(cut, wrote, _NO_COSTS, cannot_advance=stuck)


def _logged(answer: CutWrite) -> CutWrite:
    """a pass that wrote nothing, said in the log with why; every pass counted by what it wrote (each table that cannot
    advance is counted where that is decided: ``moved_keys_unknown_total``, ``moved_rows_cannot_advance_total``)."""
    _PASSES.labels(wrote=answer.wrote.name.lower()).inc()
    if answer.wrote is not Wrote.WRITTEN:
        log.info(
            "file-set cut: nothing written this pass",
            extra={
                "extra_data": {
                    "set": answer.cut.set_name,
                    "cut": answer.cut.cut,
                    "why": answer.wrote.value,
                    "tables": [stuck.table for stuck in answer.cannot_advance],
                    "cannot_advance": [
                        f"{stuck.table} ({stuck.kind.value}): {stuck.why}"
                        f"{'' if stuck.token is None else f' at record {stuck.token}'}; held back from {stuck.upto}"
                        for stuck in answer.cannot_advance
                    ],
                    "waiting": dict(answer.costs.waiting),
                }
            },
        )
    return answer


async def write_cut_update(
    at: UpdatePass,
    writer: FileSetWriter,
    spec: FileSetSpec,
    standing: CutStanding,
    *,
    choice: VersionChoice | None = None,
) -> CutWrite:
    """one claimed cut's next file, for one pass: what moved since its listing, the copy's rows of it, written as its
    next version; or nothing, and why (:class:`Wrote`). Run under the cut's claim (:func:`update_cuts`), or by a caller
    whose writes of one version are refused but the first (the writer's version names are created once).

    :param at: what the pass reads from
    :ptype at: UpdatePass
    :param writer: the file-set writer over the volume
    :ptype writer: FileSetWriter
    :param spec: the cut's files, as the caller's definition makes them
    :ptype spec: FileSetSpec
    :param standing: where the cut's listing stands, read under the claim
    :ptype standing: CutStanding
    :param choice: the version's number, time and reset rule (:class:`VersionChoice`); None for the defaults
    :ptype choice: VersionChoice | None
    :return: what it wrote and cost
    :rtype: CutWrite
    :raises GenerationUnavailableError: when the epoch log cannot be read
    :raises DeltaListMismatchError: when a durable list disagrees with the cut's position
    :raises SharedArrowFullError: when the store has no room for the keys or the rows
    :raises BrokenProcessPool: when a worker died
    :raises LookupError: when the cut's listing went while it was claimed
    """
    try:
        return await _claimed_update(at, writer, spec, standing, choice)
    except CutFailure as failure:
        # a caller with no claims gets the writer's refusal as raised, as it always did
        raise failure.error from None


async def _claimed_update(
    at: UpdatePass, writer: FileSetWriter, spec: FileSetSpec, standing: CutStanding, choice: VersionChoice | None
) -> CutWrite:
    """:func:`write_cut_update` under a claim: a writer's refusal raised as ``CutFailure``, its source typed for the
    claim (``cut_claims.FailedBy.WRITER_REFUSAL``)."""
    cut = CutKey(spec.set_name, spec.cut)
    answer = CutWrite(cut, Wrote.NO_FILE, _NO_COSTS)
    if isinstance(standing, Recorded):
        async with making(at.pool) as made:
            answer = await _pass(at, writer, spec, cut, standing, made, choice=choice)
    return _logged(answer)


def _advanced_to(written: CutWrite) -> ListedAt | None:
    """what a cut's pass answers its claim: the positions its version reached with the version's number
    (``cut_claims.ListedAt``), or None when it listed nothing.

    WHY the number and not the bare position: two replicas can write one cut's next delta at one version (a claim
    taken over mid-version, the first writer's work not yet cancelled). The second's write finds the first's record
    of that version and is answered it as it stands (``FileSetVersion.already_existed``), listed at the first's copy
    positions. A bare position cannot tell that listing from a failed advance, so the claim answered FAILED though the
    cut's file exists and is current; with the version named, the claim takes the cut over when the listing is of that
    version at or past both this copy and the position asked, and fails it otherwise, as for a full (``cut_claims``,
    "Another replica's listing of the same version")."""
    answer: ListedAt | None = None
    if written.wrote is Wrote.WRITTEN and written.reached is not None and written.version is not None:
        answer = ListedAt(reached=written.reached, version=written.version.version)
    return answer


def _claims_of(
    lease: KVLease | None, claims: CutClaims | None, writer: FileSetWriter, key_prefix: str | None
) -> CutClaims:
    """the claims a pass runs its cuts under: the caller's long-lived ones (``claims=``), or, given a lease, claims
    built for this pass alone over ``writer`` (as every pass built them before ``claims=``), through the same code.

    WHY the caller's (reports, 2026-12-08, "Gaps for the reports switch" in ``design-frontend-full-and-delta-loads.md``):
    claims built a pass have no ``landed=``, so the pass announces no landed note and its skips are pushed to no
    follow (``landed_cuts.LandedFollow`` hears skips through the claims it was built over, ``CutClaims.on_outcome``).
    A replica following its sets must run every pass through the one ``CutClaims`` its follow holds.

    :raises ValueError: when both a lease and claims are given, neither is, or a key prefix is given with claims (the
        claims carry their own, ``CutClaims.key_prefix``)
    """
    if claims is None:
        if lease is None:
            raise ValueError("a pass claims its cuts under a lease or the caller's claims (claims=): give one")
        return CutClaims(lease, listing=writer, key_prefix=CUT_LEASE_PREFIX if key_prefix is None else key_prefix)
    if lease is not None:
        raise ValueError(
            "a pass claims its cuts under a lease or the caller's claims, not both: the claims hold their own lease "
            "(pass None for the lease)"
        )
    if key_prefix is not None:
        raise ValueError("the caller's claims carry their own key prefix (CutClaims(key_prefix=)): give none with them")
    return claims


async def update_cuts(
    lease: KVLease | None,
    writer: FileSetWriter,
    at: UpdatePass,
    cuts: Sequence[FileSetSpec],
    *,
    concurrency: int,
    key_prefix: str | None = None,
    claims: CutClaims | None = None,
) -> tuple[CutUpdate, ...]:
    """one pass over cuts: each claimed (``cut_claims.CutClaims``, a lease a cut), its next file written by
    :func:`write_cut_update` when this process holds it and its listing is behind ``at.wanted``; at most
    ``concurrency`` held at once. A cut another process holds is skipped with nothing read.

    :param lease: the process's lease over its leases bucket, the claims built over it for this pass; None with
        ``claims``
    :ptype lease: KVLease | None
    :param writer: the file-set writer over the volume (where each cut stands is read through it, unless ``claims``
        are given: then through theirs, which must be over the same volume)
    :ptype writer: FileSetWriter
    :param at: what the pass reads from
    :ptype at: UpdatePass
    :param cuts: each cut's files, in the order to try them
    :ptype cuts: Sequence[FileSetSpec]
    :param concurrency: the most cuts this process works on at once
    :ptype concurrency: int
    :param key_prefix: the claims' lease keys' leading token (``CutClaims(key_prefix=)``), the caller's, so a cut's
        claim is never another lease's key in a shared leases bucket; None for :data:`CUT_LEASE_PREFIX`. Only with
        ``lease``
    :ptype key_prefix: str | None
    :param claims: the caller's long-lived claims (``CutClaims(lease, listing=, landed=)``), so the pass announces each
        landed cut and pushes each skip to the follow over them (:func:`_claims_of`); None builds claims over ``lease``
    :ptype claims: CutClaims | None
    :return: each cut's claim and pass, in the order given
    :rtype: tuple[CutUpdate, ...]
    :raises ValueError: when ``concurrency`` is below one, or not exactly one of ``lease`` and ``claims`` is given (a
        key prefix with ``claims`` too)
    """
    held = _claims_of(lease, claims, writer, key_prefix)
    specs = {CutKey(spec.set_name, spec.cut): spec for spec in cuts}
    # this pass's answers, by cut: dropped with the pass (nothing is held between passes)
    done: dict[CutKey, CutWrite] = {}

    async def advance(cut: CutKey, standing: CutStanding) -> ListedAt | None:
        written = await _claimed_update(at, writer, specs[cut], standing, None)
        done[cut] = written
        return _advanced_to(written)

    outcomes = await held.advance_behind([(cut, at.wanted) for cut in specs], concurrency=concurrency, advance=advance)
    return tuple(CutUpdate(outcome, done.get(outcome.cut)) for outcome in outcomes)


async def update_cut(
    lease: KVLease | None,
    writer: FileSetWriter,
    at: UpdatePass,
    spec: FileSetSpec,
    *,
    key_prefix: str | None = None,
    claims: CutClaims | None = None,
) -> CutUpdate:
    """one cut's claim and pass (:func:`update_cuts` of one).

    :param lease: the process's lease over its leases bucket; None with ``claims``
    :ptype lease: KVLease | None
    :param writer: the file-set writer over the volume
    :ptype writer: FileSetWriter
    :param at: what the pass reads from
    :ptype at: UpdatePass
    :param spec: the cut's files
    :ptype spec: FileSetSpec
    :param key_prefix: the claims' lease keys' leading token; None for :data:`CUT_LEASE_PREFIX`. Only with ``lease``
    :ptype key_prefix: str | None
    :param claims: the caller's long-lived claims; None builds claims over ``lease``
    :ptype claims: CutClaims | None
    :return: its claim and pass
    :rtype: CutUpdate
    :raises ValueError: when not exactly one of ``lease`` and ``claims`` is given (a key prefix with ``claims`` too)
    """
    (one,) = await update_cuts(lease, writer, at, [spec], concurrency=1, key_prefix=key_prefix, claims=claims)
    return one


# -- one read per set --------------------------------------------------------------------------------------------------

#: the set positions' keys' leading token (:func:`set_position_key`), so a set's position is never another key of the
#: bucket it is kept in. Never used bare: every function here takes the caller's lease-stored form of it, no default
#: ("The keys' prefixes" in the module docstring)
SET_POSITION_PREFIX: Final = "file-set-position"

#: how many times a pass writes the set's position again after a compare-and-set lost to another process's: each loss
#: is another process's newer position, merged in, so a second try nearly always lands; past this many the position
#: stays as the other processes left it (each a true "at least") and the next pass, a data change's, moves it
_POSITION_TRIES: Final = 8

#: the field of the set's position value naming the cuts the set moved past while they had a failed record
#: (``failed_cuts``): written by the same compare-and-set that moves the position past such a cut, so the name and the
#: move are one write. Not a table's name: a table is an identifier, never ``#``-led. A value without it, written before
#: the names existed, names none
_FAILED_FIELD: Final = "#failed"
#: the field of the set's position value marking its failed names whole: every cut of the set with a failed record is
#: named (``Every failed cut named, one read a set`` in the module docstring). Written only by code that keeps that
#: true; a value without it (older code's, or one this code could not vouch for) reads as not whole
_NAMED_FIELD: Final = "#named"
#: the KV value limit the position's value is held far under: NATS's default ``max_payload`` (1 MiB). Worst case, every
#: cut of a night-size set named (51 states, the national cut and the unscoped one) beside a dozen tables' positions:
#: about 1.3 KB, near 800 times under it (``test_a_position_naming_every_cut_of_a_night_size_set_...``). Bounded by the
#: set's cuts and tables, never by rows
_POSITION_VALUE_LIMIT: Final = 1024 * 1024

#: set positions found absent from their key and re-derived from the cuts' own listings (one ``live.json`` a cut)
_REDERIVED = counter(
    "file_set_position_rederived_total",
    description="file sets whose position (every cut at least this far) was absent from its NATS key and was "
    "re-derived from the cuts' own listings, one live.json read a cut, no data read",
)

#: settles (:func:`settle_set`, or a pass finding the key absent) that created no position, whatever the reason (the
#: log line says which: a cut has no file yet, no cut's listing was read, or no listing records a position for every
#: source table)
_UNSETTLED = counter(
    "file_set_position_unsettled_total",
    description="file-set settles that created no set position: a cut of the set has no file yet (rule 1: the "
    "position is created only once every cut has a file), no cut's listing was read, or no listing records a "
    "position for every source table (counted again in file_set_position_unpositioned_total)",
)

#: settles that created no position because a cut's listing records no position for a table of the set (a table
#: the set gained after the cut was written): the cut is written whole first. Its own count, apart from
#: ``file_set_position_unsettled_total``, so an operator tells "a cut has no file yet" from "the set's tables changed"
_UNPOSITIONED = counter(
    "file_set_position_unpositioned_total",
    description="file-set settles that created no set position because a cut's listing records no position for a "
    "table of the set (a table the set gained after the cut was written); the caller writes such cuts whole",
)

#: set positions that outlived the files they describe, replaced from the cuts' first files (:func:`settle_set` with
#: ``files_gone``: "A position that outlived its files" in the module docstring)
_REPLACED = counter(
    "file_set_position_replaced_total",
    description="file-set positions found in their NATS key after every cut of the set had lost its files (a volume "
    "reset), replaced by the position the cuts' first files reach once each has one",
)

#: fulls refused under their claim as older than the set's position or the cut's own listing (:func:`check_full`)
_REFUSED_FULLS = counter(
    "file_set_full_below_set_total",
    description="file-set cuts' fulls refused before any row was read: older than the set's position or than the cut's "
    "own listing (rule 2); the replica tries again with a newer pin",
)


def set_position_key(set_name: str, *, prefix: str) -> str:
    """the NATS key holding a set's position: ``<prefix>.<set segments>`` (the set's ``/`` as the key's ``.``).

    :param set_name: the file set's name (``/``-separated plain segments)
    :ptype set_name: str
    :param prefix: the key's leading token: the caller's lease-stored form of :data:`SET_POSITION_PREFIX`
        (``KVLease.stored_key``), required because the caller's grant on a shared bucket covers only its own scope
        ("The keys' prefixes" in the module docstring)
    :ptype prefix: str
    :return: the key
    :rtype: str
    """
    return ".".join((prefix, *set_name.split("/")))


@dataclass(frozen=True, slots=True)
class SetUpdate:
    """one pass over a whole set (:func:`update_set`), as it ended.

    :ivar set_name: the set
    :ivar start: the set's position the pass read from (its key's, or re-derived); None when no cut of the set has a
        file (nothing to read from: each cut's first file is a full)
    :ivar rederived: the set's key was absent and :attr:`start` was re-derived from the cuts' own listings
    :ivar listings_read: the cuts' listings read to re-derive it (one ``live.json`` a cut; 0 when the key held it)
    :ivar named: the cuts the changes' keys and cleared prefixes are filed under, in the order given: the cuts claimed
    :ivar updates: each named cut's claim and pass, in :attr:`named`' order
    :ivar reached: the set's position after the pass, as the pass left its key (its own, merged with another
        process's, or another process's); None with :attr:`start`, on a provisional pass (:attr:`unfiled`), and when
        the key was lost while the pass ran (a pass never creates it)
    :ivar advanced: this pass moved the set's key
    :ivar read_costs: the set's one read of the changes' keys (``moved_keys``: list blocks, delta files and key rows);
        no read when the set was already at the copy's position
    :ivar unfiled: the key was absent and these cuts have no file, in the order given: the pass ran provisionally from
        the lowest listing of the cuts with a file and stored nothing (rule 1); empty otherwise
    :ivar keys_unknown: each table whose changed keys the set's read could not give, by name, with why
        (``MovedTable.reason``): no cut is named for it, and the set's position stays where it was for it. The same
        tables :attr:`read_costs` counts by reason (``CutUpdateCosts.cannot_advance``), named so a caller can say
        which table failed. Bounded by the set's tables, never by rows; empty when the read gave every table's keys
        or none was read
    :ivar unpositioned: the key was absent and these cuts' listings record no position for some table of the pass (a
        table the set gained after they were written), in the order given: no position can be made or read from
        until each is written whole (its full reaching every table), so the pass reads nothing (:attr:`start` None)
        and the caller writes these cuts whole; a settle after their fulls makes the position (rule 1). Empty
        otherwise
    """

    set_name: str
    start: CutPosition | None
    rederived: bool
    listings_read: int
    named: tuple[str, ...]
    updates: tuple[CutUpdate, ...]
    reached: CutPosition | None
    advanced: bool
    read_costs: CutUpdateCosts
    unfiled: tuple[str, ...] = ()
    keys_unknown: Mapping[str, UnknownReason] = EMPTY
    unpositioned: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SetSettled:
    """a set's settle (:func:`settle_set`), as it ended.

    :ivar set_name: the set
    :ivar position: the set's position as its key holds it after the call; None when there is none (a cut has no file)
    :ivar created: this call created it
    :ivar unfiled: the given cuts with no file, in the order given: nothing created (rule 1)
    :ivar listings_read: the cuts' listings read (one ``live.json`` a cut); 0 when the key held the position
    :ivar placed: the tables whose position this call placed in their durable delta list to create it
    :ivar unpositioned: the given cuts whose listing records no position for some table of the pass (a table the set
        gained after they were written), in the order given: nothing created until each is written whole
    """

    set_name: str
    position: CutPosition | None
    created: bool
    unfiled: tuple[str, ...]
    listings_read: int
    placed: int
    unpositioned: tuple[str, ...] = ()


class NamesKnown(StrEnum):
    """whether a set's failed names (:class:`FailedNames`) are whole."""

    #: the value is marked: every cut of the set with a failed record is named (a name may outlive its record)
    WHOLE = "whole"
    #: the set has no value at its key (never settled, or lost with its records): nothing is known
    NO_POSITION = "no position"
    #: the value is not marked (written by older code, or by a write that could not vouch for every record): a cut
    #: not named may still have a record
    NOT_MARKED = "not marked"


@dataclass(frozen=True, slots=True)
class FailedNames:
    """a set's failed cuts' names, from one read of its position's key (:func:`failed_names`).

    :ivar set_name: the set
    :ivar names: the cuts the value names as failed; when :attr:`known` is not :attr:`NamesKnown.WHOLE`, only some
    :ivar known: whether the names are whole
    :ivar revision: the key's revision read; None when absent
    """

    set_name: str
    names: frozenset[str]
    known: NamesKnown
    revision: int | None

    @property
    def whole(self) -> bool:
        """whether a cut not in :attr:`names` has no failed record (:attr:`NamesKnown.WHOLE`)."""
        return self.known is NamesKnown.WHOLE


class FullBelowSetError(RuntimeError):
    """a cut's full refused before any of its rows is read (:func:`check_full`): on some table the set's position, or
    the cut's own listing, is past the position the full would reach. Written, the cut's next pass would be served from
    the set's read and skip the changes between. Nothing is written; the replica tries again with a newer pin.

    WHY not a ``ValueError``: "another replica wrote this version or a later one" is the writer's
    :class:`~threetears.core.collections.file_set_files.VersionOvertakenError` (a ``ValueError``), which a consumer
    catches alone (reports' ``_land``); a consumer that still catches any ``ValueError`` as that answer would misread
    this one, which is a different answer.

    :ivar cut: the cut
    :ivar reached: the positions the full would reach (the replica's pin)
    :ivar floor: per table refused, the position past the full's (the higher of the set's and the listing's)
    """

    def __init__(self, cut: CutKey, reached: CutPosition, floor: CutPosition) -> None:
        self.cut = cut
        self.reached: CutPosition = frozen(dict(reached))
        self.floor: CutPosition = frozen(dict(floor))
        super().__init__(
            f"file set {cut.set_name}/{cut.cut}: a full reaching {dict(reached)} is older than {dict(floor)} "
            "(the set's position or the cut's listing); not written, try again with a newer pin"
        )

    def __reduce__(self) -> tuple[Any, ...]:
        """how the error pickles: rebuilt from its cut and its two positions as plain mappings (its held ones are
        read-only views, which do not pickle), so it crosses a process as itself.

        :return: the reduction
        :rtype: tuple
        """
        return type(self), (self.cut, dict(self.reached), dict(self.floor))


def _order(position: str, incarnation: str) -> tuple[bool, int, bool]:
    """a position's place among a table's positions (:meth:`RecordedPosition.rank`): one of another incarnation than
    the copy's first (it stands before the log was replaced), then by count, then one recording its list place after
    one without (the same token, read faster)."""
    return RecordedPosition.parse(position).rank(incarnation)


def _incarnation(wanted: CutPosition, table: str) -> str:
    return RecordedPosition.parse(wanted[table]).incarnation


def _lowest(positions: Sequence[CutPosition], tables: Sequence[str], wanted: CutPosition) -> CutPosition:
    """per table, the lowest of the positions that name it (:func:`_order`); a table none names is left out."""
    lowest: dict[str, str] = {}
    for table in tables:
        named = [position[table] for position in positions if table in position]
        if named:
            lowest[table] = min(named, key=lambda each: _order(each, _incarnation(wanted, table)))
    return lowest


def _highest(one: CutPosition, other: CutPosition, wanted: CutPosition) -> dict[str, str]:
    """per table of ``one``, the higher of the two (:func:`_order`): two true "at least"s make a truer one."""
    return {
        table: max(position, other.get(table, position), key=lambda each: _order(each, _incarnation(wanted, table)))
        for table, position in one.items()
    }


def _past(listed: str, position: str) -> bool:
    """whether a cut's listed position is strictly past the set's (:meth:`RecordedPosition.is_past`)."""
    return RecordedPosition.parse(listed).is_past(RecordedPosition.parse(position))


def _own_start(listed: CutPosition, position: CutPosition) -> CutPosition | None:
    """where a named cut reads from: None when the set's one read serves it (its listing at or before the set's
    position on every table: nothing between named it); otherwise, per table, its own listing where it is past the
    set's and the set's elsewhere, so it skips what it already has."""
    start = {table: listed[table] if _past(listed[table], at) else at for table, at in position.items()}
    return None if start == dict(position) else start


async def _cut_start(
    positions: KvBucketLike,
    key: str,
    tables: Sequence[str],
    listed: CutPosition,
    position: CutPosition,
    provisional: bool,
) -> CutPosition | None:
    """where a named cut reads from, decided under its claim: None for the set's one read, else its own start.

    On a provisional pass (the key absent, a cut with no file) the set's read serves only a cut listed exactly at its
    start; any other reads its own range from its listing (past it, or below it: a full that landed during the pass).
    Otherwise the key is read once more (clause iii(1)): absent, or below the pass's start (lost, and perhaps made
    again from the listings, while a lagging full landed with nothing to compare), the cut reads its own range from its
    listing; else :func:`_own_start`."""
    if provisional:
        return None if _same(listed, position) else listed
    found, _, _names = await _read_position(positions, key, tables)
    if found is None or _below(found, position):
        return listed
    return _own_start(listed, position)


def _encoded(position: CutPosition, failed: frozenset[str] = frozenset(), *, named: bool = False) -> bytes:
    """the set's position value: each table's position, the failed names (:data:`_FAILED_FIELD`) when there are any,
    and the mark (:data:`_NAMED_FIELD`) when ``named``."""
    value: dict[str, Any] = dict(sorted(position.items()))
    if failed:
        value[_FAILED_FIELD] = sorted(failed)
    if named:
        value[_NAMED_FIELD] = True
    return json.dumps(value, separators=(",", ":")).encode()


async def _read_held(
    positions: KvBucketLike, key: str, tables: Sequence[str]
) -> tuple[CutPosition | None, int | None, frozenset[str], bool]:
    """:func:`_read_position`, with whether the value is marked (:data:`_NAMED_FIELD`): one KV read."""
    entry = await positions.get_entry(key=key)
    if entry is None:
        return None, None, frozenset(), False
    value, revision = entry
    held = json.loads(value)
    names = frozenset(str(name) for name in held.get(_FAILED_FIELD, ()))
    named = held.get(_NAMED_FIELD) is True
    if not all(isinstance(held.get(table), str) for table in tables):
        return None, revision, names, named
    return frozen({table: held[table] for table in tables}), revision, names, named


async def _read_position(
    positions: KvBucketLike, key: str, tables: Sequence[str]
) -> tuple[CutPosition | None, int | None, frozenset[str]]:
    """the set's position by its key (one KV read), the entry's revision and the failed names it holds; the position
    None when the key is absent or names no position for a table of the pass (a source table added to the set, or a
    value of names alone, :func:`_name_first`), the revision None when absent, the names empty when absent or written
    before they existed."""
    position, revision, names, _named = await _read_held(positions, key, tables)
    return position, revision, names


def _with_names(value: bytes, names: frozenset[str], *, named: bool) -> bytes:
    """a value read from the set's key, its failed names and mark replaced, every table's position kept as written."""
    held = json.loads(value)
    tables = {table: at for table, at in held.items() if not str(table).startswith("#")}
    return _encoded(tables, names, named=named)


async def _name_first(positions: KvBucketLike, key: str, cut: str) -> bool:
    """the cut named in its set's value before its failed record is written, so the value never lacks the name of a
    cut with a record (``Every failed cut named, one read a set`` in the module docstring): by compare-and-set at the
    revision read, the mark and every table's position kept; the key absent, a value of names alone created for it
    (create-only: no position, so every read of the position takes the key as absent, and the settle that makes it
    keeps the names). Whether the name stands: False when every try lost, and then no record may be written.

    WHY a name already there is written again (the same value, a new revision): a pass that read the value before
    this write and found no record for the cut may be about to drop its name (:func:`_pruned`); the new revision makes
    that pass's compare-and-set lose, and a pass that lost keeps every name it finds. One KV read and one write a try.
    """
    for _ in range(_POSITION_TRIES):
        entry = await positions.get_entry(key=key)
        if entry is None:
            landed = await positions.create(key=key, value=_encoded({}, frozenset({cut})))
        else:
            value, revision = entry
            held = json.loads(value)
            names = frozenset(str(name) for name in held.get(_FAILED_FIELD, ()))
            named = held.get(_NAMED_FIELD) is True
            landed = await positions.update(
                key=key, value=_with_names(value, names | {cut}, named=named), revision=revision
            )
        if landed is not None:
            return True
    log.warning(
        "file set: a failed cut's name lost every compare-and-set on its set's value; no record is written",
        extra={"extra_data": {"key": key, "cut": cut, "tries": _POSITION_TRIES}},
    )
    return False


async def record_cut_failed(
    positions: KvBucketLike,
    cut: CutKey,
    *,
    version: int | None,
    code: str,
    pinned: CutPosition,
    error: BaseException | str,
    position_prefix: str,
    failed_prefix: str,
) -> FailedCut | None:
    """record that a cut's own build failed, its name first written in its set's value: what a caller runs for a
    full it writes after the set's pass (:attr:`Wrote.NO_FILE`, :attr:`Wrote.RESET`, :attr:`Wrote.BEHIND`,
    :attr:`Wrote.REDEFINED`) that failed, under the cut's claim, before the claim is let go. The set's pass records
    its own the same way.

    WHY not ``failed_cuts.record_failed`` alone: a record whose cut the set's value does not name makes
    :func:`failed_names` wrong for that cut, and a consumer proves it unchanged with its failed change missing.

    Reads and writes, by key: the set's value (one read, one compare-and-set; a name already there is the read
    alone), then the record (``record_failed``: one read, one create).

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param cut: the cut
    :ptype cut: CutKey
    :param version: the caller's version the build was for; None when it had none yet
    :ptype version: int | None
    :param code: the caller's code identity
    :ptype code: str
    :param pinned: the copy position the build was pinned at
    :ptype pinned: CutPosition
    :param error: the failure (its type name is kept), or that name
    :ptype error: BaseException | str
    :param position_prefix: the set position's key's leading token (:func:`set_position_key`): the caller's
        lease-stored form of :data:`SET_POSITION_PREFIX`
    :ptype position_prefix: str
    :param failed_prefix: the record key's leading token: the caller's lease-stored form of ``FAILED_CUT_PREFIX``
    :ptype failed_prefix: str
    :return: the record as its key holds it after the call; None when the name could not be written (every
        compare-and-set lost, logged): nothing is recorded then, and the cut holds the set's position as a cut with no
        record does
    :rtype: FailedCut | None
    :raises Exception: what the KV reads and writes raise
    """
    named = await _name_first(positions, set_position_key(cut.set_name, prefix=position_prefix), cut.cut)
    if not named:
        return None
    return await record_failed(
        positions, cut, version=version, code=code, pinned=pinned, error=error, prefix=failed_prefix
    )


async def failed_names(positions: KvBucketLike, set_name: str, *, position_prefix: str) -> FailedNames:
    """a set's failed cuts' names, from one KV read of its position's key, and whether they are whole.

    Whole (:attr:`NamesKnown.WHOLE`, the value marked): a cut of the set not named has no failed record, so a caller
    proving the cuts a change did not name reads a record only for a named one (one get a name), never one a cut. A
    name may outlive its record (cleared, or lost by hand): its record read then finds none. Not whole
    (:attr:`NamesKnown.NOT_MARKED`: written by older code, or by a write that could not vouch for every record; or
    :attr:`NamesKnown.NO_POSITION`): a cut not named may still have one. The caller then marks it
    (:func:`name_failed_cuts`) or proves nothing; this read never guesses and never reads a cut's record.

    Key: ``<position_prefix>.<set segments>`` (:func:`set_position_key`); one read, whatever the set's size.

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param set_name: the set
    :ptype set_name: str
    :param position_prefix: the set position's key's leading token: the caller's lease-stored form of
        :data:`SET_POSITION_PREFIX`
    :ptype position_prefix: str
    :return: the names and whether they are whole
    :rtype: FailedNames
    :raises Exception: what the KV read raises
    """
    _position, revision, names, named = await _read_held(
        positions, set_position_key(set_name, prefix=position_prefix), ()
    )
    if revision is None:
        known = NamesKnown.NO_POSITION
    elif named:
        known = NamesKnown.WHOLE
    else:
        known = NamesKnown.NOT_MARKED
    return FailedNames(set_name, names, known, revision)


async def name_failed_cuts(
    positions: KvBucketLike,
    set_name: str,
    cuts: Sequence[str],
    *,
    position_prefix: str,
    failed_prefix: str,
) -> FailedNames:
    """mark a set's value whole (:func:`failed_names`): once a set whose value is not marked, after an upgrade from
    code older than the mark, or after a replica on that code wrote it.

    The key read first (one KV read): marked, or absent (the settle that makes it marks it), that is the answer and
    nothing else is read. Otherwise one get a given cut not named already, by its record's key, then the names and the
    mark written by compare-and-set at the revision first read. WHY that is exact: every record is written after its
    name (:func:`record_cut_failed`), and a name written after the first read moves the revision, so the
    compare-and-set loses rather than mark a value missing it. A lost one answers :attr:`NamesKnown.NOT_MARKED` with
    the names found; the next call tries again. Never run on a read: its cost is one get a cut of the set, once.

    **The caller's contract.** ``cuts`` is every cut of the set (the list given :func:`update_set`).

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param set_name: the set
    :ptype set_name: str
    :param cuts: every cut of the set
    :ptype cuts: Sequence[str]
    :param position_prefix: the set position's key's leading token: the caller's lease-stored form of
        :data:`SET_POSITION_PREFIX`
    :ptype position_prefix: str
    :param failed_prefix: the record keys' leading token: the caller's lease-stored form of ``FAILED_CUT_PREFIX``
    :ptype failed_prefix: str
    :return: the names as the key holds them after the call, and whether they are whole
    :rtype: FailedNames
    :raises Exception: what the KV reads and writes raise
    """
    key = set_position_key(set_name, prefix=position_prefix)
    entry = await positions.get_entry(key=key)
    if entry is None:
        return FailedNames(set_name, frozenset(), NamesKnown.NO_POSITION, None)
    value, revision = entry
    held = json.loads(value)
    names = frozenset(str(name) for name in held.get(_FAILED_FIELD, ()))
    if held.get(_NAMED_FIELD) is True:
        return FailedNames(set_name, names, NamesKnown.WHOLE, revision)
    found = set(names)
    for cut in cuts:
        if cut not in names and await read_failed(positions, CutKey(set_name, cut), prefix=failed_prefix) is not None:
            found.add(cut)
    whole = frozenset(found)
    landed = await positions.update(key=key, value=_with_names(value, whole, named=True), revision=revision)
    if landed is None:
        return FailedNames(set_name, names, NamesKnown.NOT_MARKED, revision)
    return FailedNames(set_name, whole, NamesKnown.WHOLE, landed)


def _below(found: CutPosition, start: CutPosition) -> bool:
    """whether ``found`` stands before ``start`` on some table of ``start`` (:meth:`RecordedPosition.is_past`)."""
    return any(table in found and _past(position, found[table]) for table, position in start.items())


def _same(listed: CutPosition, position: CutPosition) -> bool:
    """whether a cut's listing stands exactly at ``position`` on every table of it (neither past the other)."""
    return not any(_past(listed[table], at) or _past(at, listed[table]) for table, at in position.items())


@dataclass(frozen=True, slots=True)
class _Settle:
    """rule 1's settle as :func:`settle_set` and a pass finding the key absent both use it.

    :ivar position: the set's position as its key holds it after the settle; None when none was created
    :ivar revision: the key's revision with it; None when the key is absent
    :ivar created: this settle created it
    :ivar unfiled: the cuts with no file (nothing created)
    :ivar filed: per table, the lowest listing of the cuts with a file (a provisional pass's start); None when no cut
        has a file, or none names a table of the pass
    :ivar made: the value this settle made (the lowest, capped, placed); None when it made none
    :ivar listings_read: the cuts' listings read
    :ivar placed: the tables placed to make it
    :ivar unpositioned: the cuts whose listing records no position for a table of the pass (nothing created)
    """

    position: CutPosition | None
    revision: int | None
    created: bool
    unfiled: tuple[str, ...]
    filed: CutPosition | None
    made: CutPosition | None
    listings_read: int
    placed: int
    unpositioned: tuple[str, ...] = ()


async def _placed(at: UpdatePass, position: CutPosition) -> tuple[CutPosition, int]:
    """each table's position that is a bare token placed in the table's durable delta list once
    (``delta_list_position``: by name, up to 3 jobs a table), so every pass read from it runs no placing job; a token
    the list cannot place yet is kept bare (the first pass places it, as a bare one always was). How many were placed.

    A token before its table's list (``before_list``) whose data the writer's data mark vouches unchanged since it is
    lifted to where the mark vouches, never past this replica's copy position (``at.wanted``), and placed there
    (``moved_keys.lifted_by_data_marks``). WHY (cobalt dev 2026-12-16, after the reset of enr_election_night/
    2026_12_22): three quiet geography tables' tokens stood at :945032/:945033 below their lists the reset began again,
    and each ``files_gone`` settle made that same place again from the cuts' own files, so every later pass answered
    them ``before_list`` for good; lifted, the next pass reads them from the list as it is. One the mark cannot vouch
    for stays bare, as before (the pass then answers it ``before_list``, loud). The manifest is read only when a token
    is before its list: once a settle."""
    placed: dict[str, str] = {}
    before: dict[str, tuple[str, str]] = {}  # function-local: the tokens before their list, with the copy's
    count = 0
    for table, text in position.items():
        recorded = RecordedPosition.parse(text)
        if recorded.place is None:
            found = await delta_list_position(at.reader, at.delta_root, table, recorded.token, workers=at.list_workers)
            if found.position is not None:
                text = position_text(found.position)
                count += 1
            elif found.reason == "before_list":
                before[table] = (recorded.token, RecordedPosition.parse(at.wanted[table]).token)
        placed[table] = text
    lifted = await lifted_by_data_marks(at.delta_root, at.list_workers, before) if before else {}
    for table, token in lifted.items():
        found = await delta_list_position(at.reader, at.delta_root, table, token, workers=at.list_workers)
        placed[table] = token
        if found.position is not None:
            placed[table] = position_text(found.position)
            count += 1
    return frozen(placed), count


async def _replaced(
    at: UpdatePass, set_name: str, made: CutPosition, position: CutPosition | None
) -> tuple[CutPosition, int]:
    """a ``files_gone`` settle's value: per table the higher token of the one made and the key's (a position's token
    is never lowered), every token placed again in the table's list as it is now (:func:`_placed`), never a place kept
    from the key or a listing. How many were placed. Each table whose token was kept from the key, or whose place
    changed, said once (INFO, the set, the table, the place it had and the one it has).

    WHY (dev 2026-12-12): a reset emptied the volume and began every list again from place 1, and a set's pass wrote
    back a place of the old list (699672@4, where the new list holds 699675 at place 3). Before this, a key past the
    one made on any table was kept whole, its wrong places with it, and every later pass failed on it (255 cuts, five
    sets, at every move). A kept token is a true "at least"; its place is the list's to say, so it is found again by the
    token (``delta_list_position``, by name: up to 3 list jobs a table, only on a settle the caller marked, never a
    pass). A listing's place is placed again too: a cut written from a pass that read the old place carries it. A token
    the list cannot place stays bare (the first pass places it, as a bare one always was), never a guessed place."""
    chosen = {
        table: position[table] if position is not None and table in position and _past(position[table], text) else text
        for table, text in made.items()
    }
    bare = frozen({table: RecordedPosition.parse(text).token for table, text in chosen.items()})
    placed, count = await _placed(at, bare)
    held = dict(position) if position is not None else {}
    # each table whose token was kept from the key, or whose key's place is not the one the list gives now
    said = {
        table: {"was": held.get(table), "now": text, "kept": chosen[table] != made[table]}
        for table, text in placed.items()
        if chosen[table] != made[table] or held.get(table) not in (None, text)
    }
    if said:
        log.info(
            "file set: a settle after the files were gone placed the set's tokens again in the lists as they are",
            extra={"extra_data": {"set": set_name, "tables": said}},
        )
    return placed, count


def _unsettled(
    set_name: str, key: str, unfiled: list[str], unpositioned: list[str], read: int, unplaced: list[str]
) -> None:
    """a settle that created no position, counted (``file_set_position_unsettled_total``) and said with its true
    reason, first that holds: a cut of the set has no file yet; no cut's listing was read (every cut left out by a
    failed record, or none given); no listing records a position for every source table (a table the set gained after
    its cuts were written; those cuts, ``unpositioned``, are written whole by the caller, and counted again in
    ``file_set_position_unpositioned_total``). ``unplaced`` names the tables no listing read records."""
    detail = {
        "set": set_name,
        "key": key,
        "unfiled": unfiled,
        "unpositioned": unpositioned,
        "listings_read": read,
        "unplaced_tables": unplaced,
    }
    _UNSETTLED.inc()
    if unpositioned:
        _UNPOSITIONED.inc()
    if unfiled:
        why = "a cut of the set has no file yet"
    elif not read:
        why = "no cut's listing was read"
    else:
        why = "no listing records a position for every source table"
    log.warning(f"file set: no set position created; {why}", extra={"extra_data": detail})


async def _settle(
    positions: KvBucketLike,
    key: str,
    writer: FileSetWriter,
    at: UpdatePass,
    set_name: str,
    cuts: Sequence[str],
    held: tuple[CutPosition | None, int | None, frozenset[str]],
    *,
    place: bool,
    failed_prefix: str,
    files_gone: bool = False,
) -> _Settle:
    """rule 1: the set's position created only once every given cut has a file. ``held`` is the key as already read
    (:func:`_read_position`); when it holds the position, nothing else is read, unless ``files_gone`` (the caller found
    no cut of the set with a file: the position outlived the files and lists it describes, "A position that outlived
    its files" in the module docstring). Then it is settled as if absent, the value's failed names unread (a cut failed
    since has its record), and the position made replaces it at its revision: per table the higher token of the made
    and the key's (another process's, made since from the same first files and moved on, keeps its token), every token
    placed again in its list (:func:`_replaced`); not written when the key holds exactly that. Otherwise one
    ``live.json`` a cut; with
    a cut that has no file nothing is created (counted, logged); else, per table, the lowest listing, capped at the
    settling replica's own copy position (``at.wanted``, clause i), placed when ``place``, and written create-only (at
    the key's revision when it holds a value naming too few tables). A lost create returns the position found.

    WHY no claim: create-only is the compare-and-set, and no listing ever goes below what was read (rule 2 with its
    clause ii; deltas only advance), so the lowest read stays a true "at least".

    A cut with a failed record (``failed_cuts``, one KV read a cut, by key) is left out, its listing not read: it
    neither blocks the position (a failed first full) nor pulls it back to its old listing (a failed cut the set moved
    past), so a lost position is never re-derived to a range from before the failure."""
    position, revision, held_names = held
    if position is not None and not files_gone:
        return _Settle(position, revision, False, (), None, None, 0, 0)
    # WHY the names unread when the files are gone: they name cuts the set moved past under the lists the reset removed;
    # a cut whose first full failed since has its record (written before its name), read below as any cut's
    named = frozenset() if files_gone else held_names
    tables = tuple(at.wanted)
    listed: list[CutPosition] = []
    unfiled: list[str] = []
    # WHY apart from the cuts with a full listing (the 2026-12-10 dev log: a report gained a source table, no cut's
    # listing named it, and the set's position was never made again; its pass said "a cut has no file yet", which no
    # cut lacked): such a cut cannot say where it stands for that table, so the lowest over the others would claim
    # "every cut at least this far" for it while it holds none of the table's rows
    unpositioned: list[str] = []
    partial: list[CutPosition] = []
    # the cuts left out for a record or a name: named in the value this settle writes, so it says every failed cut
    # (``Every failed cut named, one read a set``: before 2026-12-10 the settle wrote no names, and a cut whose first
    # full failed stood with a record no value named)
    left_out: set[str] = set(named)
    read = 0
    for cut in cuts:
        # a cut the set's value names as moved past while failed is left out as a recorded one is, its record unread
        if cut in named or await read_failed(positions, CutKey(set_name, cut), prefix=failed_prefix) is not None:
            left_out.add(cut)
            continue
        read += 1
        standing = standing_of(await writer.live_positions(set_name, cut))
        if not isinstance(standing, Recorded):
            unfiled.append(cut)
        elif set(tables) <= set(standing.reached):
            listed.append(standing.reached)
        else:
            unpositioned.append(cut)
            partial.append(standing.reached)
    lowest = _lowest(listed, tables, at.wanted)
    filed = frozen(lowest) if listed and len(lowest) == len(tables) else None
    if unfiled or unpositioned or filed is None:
        named_any = _lowest([*listed, *partial], tables, at.wanted)
        unplaced = [table for table in tables if table not in named_any]
        _unsettled(set_name, key, unfiled, unpositioned, read, unplaced)
        return _Settle(None, revision, False, tuple(unfiled), filed, None, read, 0, tuple(unpositioned))
    made = frozen(_lowest([filed, at.wanted], tables, at.wanted))
    placed = 0
    if files_gone:
        made, placed = await _replaced(at, set_name, made, position)
    elif place:
        made, placed = await _placed(at, made)
    # marked: every given cut is named in the value read or had its record read after it, and the write is at the
    # revision read (create-only when absent), so a name written meanwhile makes it lose rather than go unmarked
    value = _encoded(made, frozenset(left_out), named=True)
    written: int | None
    if position is not None and dict(made) == dict(position):
        # the key already holds what this settle makes (another process's, made since and placed in the lists as they
        # are): nothing written
        written = None
    elif revision is None:
        written = await positions.create(key=key, value=value)
    else:
        written = await positions.update(key=key, value=value, revision=revision)
    if written is not None and position is not None:
        _REPLACED.inc()
        log.warning(
            "file set: the set's position outlived its files; replaced by the position its cuts' first files reach",
            extra={"extra_data": {"set": set_name, "key": key, "was": dict(position), "now": dict(made)}},
        )
    if written is None:
        # another process wrote the key first: its position is as true, and its revision the one to advance from
        found, revision, _names = await _read_position(positions, key, tables)
        return _Settle(found, revision, False, (), filed, made, read, placed)
    return _Settle(made, written, True, (), filed, made, read, placed)


async def settle_set(
    positions: KvBucketLike,
    writer: FileSetWriter,
    at: UpdatePass,
    cuts: Sequence[FileSetSpec],
    *,
    position_prefix: str,
    failed_prefix: str,
    files_gone: bool = False,
) -> SetSettled:
    """rule 1 of the set position (the owner, 2026-12-08): create the set's position only once every cut of the set has
    a file. The caller runs it once a set at the end of every move that wrote a full; :func:`update_set` does the same
    when it finds the key absent.

    The key read first, by key (one KV read): when it holds the position, that is returned and nothing else is read.
    Absent: one ``live.json`` a given cut (``FileSetWriter.live_positions``). A cut with no file creates nothing
    (:attr:`SetSettled.unfiled`, counted ``file_set_position_unsettled_total``, logged). Every cut with a file: per
    table, the lowest listing, never past this replica's own copy position (``at.wanted``: a replica whose copy does not
    hold a new state yet would otherwise place the position past that state's full, checked when no position existed),
    each bare token placed in its table's durable delta list once (so no pass read from it runs a placing job), written
    create-only. A lost create returns the position the other process wrote. No claim is taken.

    **The caller's contract.** ``cuts`` is every cut of the set, the same list it passes :func:`update_set`; a cut in
    the list at a copy position stays in it at every later position.

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param writer: the file-set writer over the volume
    :ptype writer: FileSetWriter
    :param at: this replica's pass: its copy position (``wanted``) caps the position; its log, delta root and list
        workers place it
    :ptype at: UpdatePass
    :param cuts: every cut of the set
    :ptype cuts: Sequence[FileSetSpec]
    :param position_prefix: the set position's key's leading token (:func:`set_position_key`): the caller's
        lease-stored form of :data:`SET_POSITION_PREFIX` (``KVLease.stored_key``), required because the caller's grant
        on a shared bucket covers only its own scope ("The keys' prefixes" in the module docstring)
    :ptype position_prefix: str
    :param failed_prefix: the failed records' keys' leading token (``failed_cuts.failed_cut_key``): a cut with a record
        is left out. The caller's lease-stored form of ``FAILED_CUT_PREFIX``, required for the same reason as
        ``position_prefix``
    :ptype failed_prefix: str
    :param files_gone: the caller found no cut of the set with a file when it began the work whose fulls this settle
        follows (and has found none settled since): a position the key holds then outlived the files and lists it
        describes, and is settled as if absent and replaced ("A position that outlived its files" in the module
        docstring). False on every other settle: the key's position is returned, nothing else read
    :ptype files_gone: bool
    :return: the position as the key holds it, whether this call created (or replaced) it, and which cuts have no file
    :rtype: SetSettled
    :raises ValueError: when the cuts are not of one set
    :raises GenerationUnavailableError: when the epoch log cannot be read to place a position
    :raises DeltaListMismatchError: when a durable list's blocks are not in order
    """
    set_name = _set_name(cuts)
    key = set_position_key(set_name, prefix=position_prefix)
    held = await _read_position(positions, key, tuple(at.wanted))
    settled = await _settle(
        positions,
        key,
        writer,
        at,
        set_name,
        [spec.cut for spec in cuts],
        held,
        place=True,
        failed_prefix=failed_prefix,
        files_gone=files_gone,
    )
    return SetSettled(
        set_name,
        settled.position,
        settled.created,
        settled.unfiled,
        settled.listings_read,
        settled.placed,
        settled.unpositioned,
    )


async def check_full(
    positions: KvBucketLike,
    spec: FileSetSpec,
    standing: CutStanding,
    reached: CutPosition,
    *,
    position_prefix: str,
    reader: EpochLogNewest | None = None,
    list_root: Path | None = None,
    list_workers: ProcessWorkers | None = None,
    spans: QuietSpans | None = None,
) -> None:
    """rule 2 of the set position (the owner, 2026-12-08): refuse a cut's full older than the set's position or than
    the cut's own listing (clause ii). Run under the full's claim, before any of its rows is read.

    One KV read of the set's key. Per table of ``reached``, the full is older when the set's position, or the cut's
    listing (``standing``, as the claim read it), is strictly past it (:meth:`RecordedPosition.is_past`: the token's
    count within one incarnation; the list place never counts). With the key absent only the listing is compared.

    **A floor that is only a quiet mark** (cobalt dev round 3, 2026-12-10: 251 fulls refused on one replica at a start,
    no row differing). A copy marks a quiet table at a record of another table (the writer's quiet advance moves its
    marks with no record of the table's own), so two replicas can hold the same rows of a table at different tokens.
    Given ``reader``, a table whose floor is past the pin counts only when the log may hold a record of the table's own
    past the pin (:func:`~threetears.core.collections.delta_list.quiet_past`, the rule the list's walk uses for a quiet
    table marked past the reach): when its newest record is at or before the pin, the pin reaches the same rows as the
    floor and the table does not refuse the full. A newest record past the floor (the table written again after the
    floor's mark) is judged by the same rule's one walk of the table's own records from the pin to that newest, given
    a ``reader`` that walks: no record of the table between the pin and the floor, and nothing the walk cannot vouch
    for (a broken chain, a reset), and the table does not refuse. Judged as the data marks are: only a record that is
    not quiet-time cleanup's own delete between the pin and the floor is a write (a newest record there is walked to
    the same way, cleanup's walked past), and given ``list_root`` and ``list_workers`` the durable delta list is read
    first, from the pin's place, the log only past the list's end. Before the list, the log's newest data record of the
    table, read by key, vouches the span when the log still holds the pin and that record is at or before it. A span
    neither answers is walked only within ``delta_list._WALKED_SPAN`` log sequences of the pin, never whole; and, given
    ``list_root`` and ``list_workers``, a table still refused is let through when the writer's data mark in the current
    full (``FullTable.data_mark``) covers the span: its floor at or past the set's, its data mark at or before the pin.
    A write between the pin and the floor, a walk that cannot vouch, or a span nothing covers refuses as before. Without
    ``reader`` every table counts, as before.

    **A floor lifted to a quiet head** (cobalt dev 2026-12-16: demographic_analysis and race_detail's set positions at
    a quiet-moved full's token :1050283, every pin at the copy's data mark :945032, only cleanup's records between and
    the log aged past the pin; 306 refused cuts, demographic_analysis 186 and race_detail 120, every minute). The next
    cut's check vouches for such a span and writes, which heals a position already lifted.

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param spec: the cut's files
    :ptype spec: FileSetSpec
    :param standing: where the cut's listing stands, as its claim read it (``cut_claims.standing_of``)
    :ptype standing: CutStanding
    :param reached: the positions the full would reach (the replica's pin)
    :ptype reached: CutPosition
    :param position_prefix: the set position's key's leading token (:func:`set_position_key`): the caller's
        lease-stored form of :data:`SET_POSITION_PREFIX` (``KVLease.stored_key``), required because the caller's grant
        on a shared bucket covers only its own scope ("The keys' prefixes" in the module docstring)
    :ptype position_prefix: str
    :param reader: the epoch log, to tell a floor that is only a quiet mark from one past a record of the table's own;
        None counts every floor past the pin
    :ptype reader: EpochLogNewest | None
    :param list_root: the delta files' root, which holds the durable lists, read where the log has aged past a pin;
        None reads no list (such a table refuses, as before)
    :ptype list_root: Path | None
    :param list_workers: the process workers the lists' blocks are read in (off the event loop); None reads no list
    :ptype list_workers: ProcessWorkers | None
    :param spans: the caller's move's answers of the quiet rule (:class:`~threetears.core.collections.delta_list.
        QuietSpans`), made once a move and handed to each of its fulls' checks: a table's span from the pin to the floor
        asked again is answered from the first check's walk (cobalt dev 2026-12-16: every claimed cut of a move walked
        the same ~100k records from :945032 to :1050406 on its own); None walks for this check alone
    :ptype spans: QuietSpans | None
    :raises FullBelowSetError: when the full is older; nothing may be written, and the replica tries again with a newer
        pin on its next move
    :raises GenerationUnavailableError: when ``reader`` is given and the log cannot be read
    """
    entry = await positions.get_entry(key=set_position_key(spec.set_name, prefix=position_prefix))
    held: Mapping[str, Any] = EMPTY if entry is None else json.loads(entry[0])
    listed: CutPosition = standing.reached if isinstance(standing, Recorded) else EMPTY
    floor: dict[str, str] = {}
    for table, position in reached.items():
        past = [
            above for above in (held.get(table), listed.get(table)) if isinstance(above, str) and _past(above, position)
        ]
        if past:
            floor[table] = max(past, key=lambda each: RecordedPosition.parse(each).count)
    if floor and reader is not None:
        # WHY: on cobalt dev 2026-12-10 one replica's copy held quiet tables at the mark it loaded (594275) while the
        # writer advanced their marks past them with no record of their own (594419); the other replica's cuts lifted
        # the sets to 594419, and 251 fulls were refused on the first though no row differed. Read only on this
        # refusing path, by key: one ``newest_epochs`` of the floor's tables (the log's state, then the last record of
        # each table's keys; one more state read only when the log holds none of one), no record of another table.
        # Rows touched: none.
        # A table written again past the floor (cobalt dev replay 2026-12-12: marks moved to the head 704263, the
        # tables written at 704269 before the read) is judged by the same rule's walk of its own records from the pin
        # to its newest, only there (quiet_past, "a later write"): the pin and the floor reach the same rows when no
        # record of the table lies between them. That walk reads only the table's own records since the pin.
        # data_only (cobalt dev 2026-12-16: positions :1050283, pins :945032, 306 refused cuts in demographic_analysis
        # 186 / race_detail 120): cleanup's own deletes between pin and floor change no row a reader sees, so they are
        # walked past, as the data marks pass them; the durable list is read first, from the pin's place (key (table,
        # incarnation): the place by halving, then the blocks forward to the floor, in list_workers, off the loop),
        # never from the list's start, the log only past the list's end (11:35Z the same day: the log's walk from the
        # pin pulled ~100k records, ~64 MiB a pod, and NATS cut both pods off as slow consumers); the log's walk only
        # where the list cannot cover the span, and only within delta_list._WALKED_SPAN sequences of the pin (the same
        # day: a span no list covered fell back to walking all 105,374 records); before the list, the table's newest
        # data record by key, and after a refusal the writer's data mark in the current full (_past_the_data_marks). A
        # data record between, or a span nothing covers, still refuses.
        # spans (cobalt dev 2026-12-16, after a cold start: 72 loop stalls in 2 minutes, up to 106 ms each): each
        # claimed cut walked the same ~100k cleanup records from the pin :945032 to the head :1050406 and judged them on
        # the loop; given the move's QuietSpans the span is walked once a move, and judged off the loop
        pins = {table: RecordedPosition.parse(reached[table]) for table in floor}
        quiet = await quiet_past(
            reader,
            {table: (pin.token, pin.count, RecordedPosition.parse(floor[table]).count) for table, pin in pins.items()},
            data_only=True,
            list_root=list_root,
            list_workers=list_workers,
            spans=spans,
        )
        floor = {table: above for table, above in floor.items() if table not in quiet}
        if floor and list_root is not None and list_workers is not None:
            floor = await _past_the_data_marks(floor, pins, list_root, list_workers, spans)
    if floor:
        cut = CutKey(spec.set_name, spec.cut)
        _REFUSED_FULLS.inc()
        log.warning(
            "file set: a cut's full is older than the set's position or its own listing; refused, nothing written",
            extra={"extra_data": {"set": spec.set_name, "cut": spec.cut, "reached": dict(reached), "floor": floor}},
        )
        raise FullBelowSetError(cut, reached, floor)


async def _past_the_data_marks(
    floor: Mapping[str, str],
    pins: Mapping[str, RecordedPosition],
    root: Path,
    workers: ProcessWorkers,
    spans: QuietSpans | None = None,
) -> dict[str, str]:
    """of the tables the quiet rule refused, those the writer's data mark in the current full does not vouch for:
    a table is let through when its floor there is of the pin's incarnation, at or past the set's floor, and its data
    mark (``FullTable.data_mark``, the table's newest data record at or before that floor) at or before the pin, so no
    data record lies between the pin and the set's floor.

    WHY (cobalt dev 2026-12-16): a span the epoch log has aged past and the durable list cannot cover (never listed,
    begun again after the pin, thinned, a gap, unreadable) is answered by no log read, and a quiet table is written no
    more, so its cuts were refused every minute for good (306 refused cuts of demographic_analysis and race_detail
    before the list was read). The writer publishes a quiet-moved full at the head with the table's data mark, the one
    copies already start from as their data mark (``GenerationMarks.adopt_full``): nothing new is trusted, and the
    refusal ends at the writer's next quiet move of the table at the latest.

    Reads, only on this refusing path, by name: the current full manifest, in a worker that hands back each table's
    floor and data mark alone (``volume_fulls.full_data_marks``). Nothing that grows with the span. Given the move's
    ``spans``, the manifest is read once a move, every table's pair (``volume_fulls.every_full_data_mark``: one a
    table of the full), and every refused check of the move answered from that read (``QuietSpans.full_data_marks``):
    a move stranded on a span nothing else answers decodes the manifest once, never once a refused cut.

    :param floor: per refused table, the set's floor
    :ptype floor: Mapping[str, str]
    :param pins: per table, the full's pin
    :ptype pins: Mapping[str, RecordedPosition]
    :param root: the delta files' root, which holds the fulls
    :ptype root: Path
    :param workers: the process workers the manifest is read in
    :ptype workers: ProcessWorkers
    :param spans: the caller's move's answers, which hold its one read of the manifest; None reads it for this check
    :ptype spans: QuietSpans | None
    :return: the tables still refused, with their floor
    :rtype: dict[str, str]
    """
    names = tuple(floor)
    if spans is None:
        marks = await workers.run(full_data_marks, str(root), names)
    else:

        async def every_mark() -> Mapping[str, tuple[str | None, str | None]]:
            # read-only: the move's askers share it
            return MappingProxyType(
                {table: (at, data) for table, at, data in await workers.run(every_full_data_mark, str(root))}
            )

        known = await spans.full_data_marks(str(root), every_mark)
        marks = tuple(known.get(table, (None, None)) for table in names)
    held: dict[str, str] = {}  # function-local
    for table, (at, data) in zip(names, marks, strict=True):
        pin, above = pins[table], RecordedPosition.parse(floor[table])
        full = None if at is None else split_generation_token(at)
        mark = None if data is None else split_generation_token(data)
        if not (
            full is not None
            and mark is not None
            and pin.incarnation == above.incarnation == full[0] == mark[0]
            and above.count <= full[1]
            and mark[1] <= pin.count
        ):
            held[table] = floor[table]
    return held


def _named(moved: MovedKeys, specs: Mapping[str, FileSetSpec], rule: CutRule, every: bool) -> tuple[str, ...]:
    """the set's cuts the read's keys and cleared prefixes are filed under, in the set's order: a key's own cut, every
    scope cut for a delete of no scope (``EVERY_SCOPE_CUT``), every cut but the shared one for a prefix of no scope or
    any key or prefix of a source every cut reads (``EVERY_CUT``, ``MovedSource.every_cut``); every cut for a set cut
    whole. Read off each table's cut counts and filed clears (a row a cut,
    never a key). A table whose keys are unknown names none: its position stays where it was."""
    names: set[str] = set()
    for table in moved.tables.values():
        if table.verdict is KeysVerdict.UNKNOWN:
            continue
        filed: list[str] = []
        for groups in (table.cut_counts, table.clears):
            if groups is not None and groups.num_rows:
                filed += [str(cut) for cut in groups.column(CUT_COLUMN).unique().to_pylist()]
        for cut in filed:
            if every:
                names.update(specs)
            elif cut == EVERY_SCOPE_CUT:
                names.update(name for name in specs if name not in (rule.unscoped, rule.shared))
            elif cut == EVERY_CUT:
                names.update(name for name in specs if name != rule.shared)
            elif cut in specs:
                names.add(cut)
    return tuple(name for name in specs if name in names)


def _keys_unknown(moved: MovedKeys) -> Mapping[str, UnknownReason]:
    """each table whose moved keys are unknown, by name, with its typed reason (``MovedTable.reason``): read off the
    read's own tables, one entry a table."""
    return frozen(
        sorted((table.source.table, table.reason) for table in moved.tables.values() if table.reason is not None)
    )


def _rule(at: UpdatePass) -> CutRule:
    """the set's one cut rule (every source's ``MovedSource.cuts``).

    :raises ValueError: when the sources file their keys by different rules
    """
    rules = {source.cuts for source in at.sources}
    if len(rules) != 1:
        raise ValueError(f"a set's sources file their keys by one cut rule, not {len(rules)}")
    return next(iter(rules))


def _set_name(cuts: Sequence[FileSetSpec]) -> str:
    """the one set the cuts are of.

    :raises ValueError: when they are of none or of several
    """
    names = {spec.set_name for spec in cuts}
    if len(names) != 1:
        raise ValueError(f"a set's pass is over the cuts of one set, not {len(names)}")
    return next(iter(names))


def _held_at(
    position: CutPosition,
    moved: MovedKeys,
    updates: Sequence[CutUpdate],
    wanted: CutPosition,
    recorded: frozenset[str] = frozenset(),
) -> CutPosition:
    """the set's position after the pass: per table, the lowest of what the read reached (where the table stays put
    when its keys are unknown) and where each named cut stands in content. A cut advanced stands at its version's
    reach, one with nothing moved at its read's, a current one holds nothing back; a cut held elsewhere, lost, failed,
    that cannot advance, that has no file or that was answered :attr:`Wrote.RESET`, :attr:`Wrote.BEHIND` or
    :attr:`Wrote.REDEFINED` holds the
    table at the position the pass read. Never below it.

    A named cut with a failed record (``recorded``: read under its claim, or written there for its work failing in
    this pass) holds nothing back (the owner, 2026-12-09): it stands where the read reached, and is built whole when
    its own data moves (:attr:`Wrote.BEHIND`). Its record is written before this compare-and-set, so the position
    never passes a cut that has none."""
    stands: list[CutPosition] = [
        {
            name: position[name] if table.verdict is KeysVerdict.UNKNOWN else table.recorded
            for name, table in moved.tables.items()
            if name in position
        }
    ]
    for update in updates:
        outcome = update.outcome.outcome
        if outcome is Outcome.CURRENT or update.outcome.cut.cut in recorded:
            continue
        write = update.write
        # a reset answered for a full (``whole_on_reset``) carries the positions its keys reached, but nothing is
        # listed: the caller writes the full after the pass. Counted as moved on, the set would pass the reset while
        # the cut's listing stands before it, and the cut's next pass would take its keys from the set's read past the
        # reset (``_own_start``: nothing between named it) and never see it. Held at the position read, the next pass
        # reads the reset again for a cut still without its full, and a cut whose full landed is past and reads its own
        moved_on = (
            outcome in (Outcome.ADVANCED, Outcome.UNCHANGED)
            and write is not None
            and write.reached is not None
            and write.wrote not in (Wrote.RESET, Wrote.BEHIND, Wrote.REDEFINED)
        )
        stands.append(write.reached if moved_on and write is not None and write.reached is not None else position)
    lowest = _lowest(stands, tuple(position), wanted)
    return frozen(_highest(lowest, position, wanted))


async def _stored(
    positions: KvBucketLike,
    key: str,
    revision: int | None,
    start: CutPosition,
    reached: CutPosition,
    wanted: CutPosition,
    names: tuple[frozenset[str], frozenset[str], frozenset[str]] = (frozenset(), frozenset(), frozenset()),
    *,
    named: bool = False,
) -> tuple[CutPosition | None, bool]:
    """the set's position written by compare-and-set at the revision the pass read, with its failed names
    (``names``: as read, as this pass leaves them, and those it pruned); on a loss every name found is kept, plus its
    own: dropping a name another process wrote would leave a failed cut below the set with nothing saying so, and
    keeping one it pruned costs at most a whole write of a cut that did not need one. On a loss,
    the position is merged with the one found by the higher per table and written again, until it lands or the position found already holds it. The
    position as the key now holds it (None when absent), and whether this pass wrote it.

    The mark (:data:`_NAMED_FIELD`) is carried as found: written when the value the pass read had it (``named``), and
    after a loss as the value found has it. WHY that keeps it true: the pass drops no name whose cut still has a record
    (:func:`_pruned`) and every record of its own was named before it was written (:func:`_name_first`), so its names
    hold every name the found value needs; a value found unmarked (older code's) stays unmarked.

    Clause iii of the set position's rules: a pass never creates the key (absent, it was lost while the pass ran, and
    the pass's value is made from the lost one: the next pass settles it from the listings), and never merges over a
    position found below its start (the key was lost and made again from the listings: the lower one stands). A value
    found with no position for the pass's tables (a value of names alone, made for a failed cut's name after the key
    was lost, :func:`_name_first`) is the key lost too: left as it is, for the next pass's settle."""
    value, at = dict(reached), revision
    read, failed, _ = names
    if value == dict(start) and failed == read:
        return start, False
    for _ in range(_POSITION_TRIES):
        if at is None:
            return None, False
        landed = await positions.update(key=key, value=_encoded(value, failed, named=named), revision=at)
        if landed is not None:
            return frozen(value), True
        found, at, found_names, found_named = await _read_held(positions, key, tuple(value))
        if found is None:
            return None, False
        if _below(found, start):
            return found, False
        merged = _highest(value, found, wanted)
        # WHY nothing pruned after a loss (2026-12-10): a cut this pass found with no record may have failed since,
        # its name written again (:func:`_name_first`, which is what moved the revision); dropped here, its record
        # would stand with no name. Kept, a pruned name costs one more record read until the next pass drops it
        kept = found_names | failed
        if merged == dict(found) and kept == found_names:
            return found, False
        value, failed, named = merged, kept, found_named
    log.warning(
        "file set: the set's position lost every compare-and-set this pass; the next pass moves it",
        extra={"extra_data": {"key": key, "tries": _POSITION_TRIES}},
    )
    return start, False


async def _start_of(
    positions: KvBucketLike,
    key: str,
    writer: FileSetWriter,
    set_name: str,
    specs: Mapping[str, FileSetSpec],
    at: UpdatePass,
    *,
    failed_prefix: str,
) -> tuple[CutPosition | None, int | None, frozenset[str], bool, _Settle | None]:
    """the set's position the pass reads from and its key's revision: its key's (one KV read), or, absent, settled
    from the cuts' listings (rule 1, :func:`_settle`; another process's, when it created the key first), the settle
    returned too. With a cut that has no file nothing is created, and the start is the lowest listing of the cuts with
    a file: a provisional pass's. Beside them, the failed names read and whether the value is marked
    (:data:`_NAMED_FIELD`): a settle's own value is, one found after a lost create is taken as not.

    WHY the lost key's settle places nothing (unlike :func:`settle_set`'s): it is today's re-derivation, its start the
    listings' own text (``SetUpdate.start``), and the pass's own read places a bare token as it always did."""
    position, revision, names, named = await _read_held(positions, key, tuple(at.wanted))
    if position is not None:
        return position, revision, names, named, None
    held = (position, revision, names)
    settled = await _settle(
        positions, key, writer, at, set_name, tuple(specs), held, place=False, failed_prefix=failed_prefix
    )
    _REDERIVED.inc()
    position = settled.position if settled.position is not None else settled.made
    if settled.unfiled:
        position = settled.filed
    if settled.unpositioned:
        # no start can be said for a table the cuts' listings do not all name: nothing is read until they are
        # written whole (the caller, from :attr:`SetUpdate.unpositioned`)
        position = None
    log.warning(
        "file set: the set's position was absent from its key; re-derived from the cuts' own listings",
        extra={
            "extra_data": {
                "set": set_name,
                "key": key,
                "listings_read": settled.listings_read,
                "position": position,
                "unfiled": list(settled.unfiled),
            }
        },
    )
    return position, settled.revision, names, settled.created, settled


async def _pruned(
    positions: KvBucketLike,
    writer: FileSetWriter,
    set_name: str,
    names: frozenset[str],
    updates: Sequence[CutUpdate],
    start: CutPosition,
    failed_prefix: str,
) -> frozenset[str]:
    """the failed names the pass drops: each cut whose listing now reaches the position the pass started from (its
    full landed: rule 2 refuses a full below the set, so a listing at or past it is an ordinary cut's) and that has no
    record still standing. A named cut's listing as its pass left it; any other's read by name (one ``live.json`` a
    name; none when the value names no cut). A cut held elsewhere keeps its name, its listing unread.

    WHY the record is read before a name goes (one KV get by its key, a name about to be dropped; 2026-12-10): a cut
    whose full after the pass failed has a record whose pin is past its listing, while its listing may reach the
    set's position, held there for its reset; dropped by the listing alone, its record stood with no name, and
    :func:`failed_names` said it had none."""
    by_cut = {update.outcome.cut.cut: update for update in updates}
    dropped: set[str] = set()
    for name in sorted(names):
        update = by_cut.get(name)
        listed: CutPosition | None = None
        if update is None:
            standing = standing_of(await writer.live_positions(set_name, name))
            listed = standing.reached if isinstance(standing, Recorded) else None
        elif update.write is not None and update.write.wrote is Wrote.WRITTEN and update.write.reached is not None:
            listed = update.write.reached
        elif isinstance(update.outcome.standing, Recorded):
            listed = update.outcome.standing.reached
        if listed is not None and reaches(Recorded(reached=listed), start):
            found = await read_failed(positions, CutKey(set_name, name), prefix=failed_prefix)
            if found is None or found.passed_by(listed):
                dropped.add(name)
    return frozenset(dropped)


def _reach(moved: MovedKeys) -> CutPosition:
    """the positions the set's read reached, per table (``MovedTable.recorded``)."""
    return frozen({name: table.recorded for name, table in moved.tables.items()})


async def _claim_read[T](read: Awaitable[T]) -> T:
    """a read under a named cut's claim before its work (its failed record, the set's position, its live record): a
    failure is the claim's read (``cut_claims.FailedBy.CLAIM_READ``), never the cut's own build, so no record."""
    try:
        return await read
    except (
        Exception
    ) as exc:  # prawduct:allow prawduct/broad-except -- re-raised typed with its source; the claim answers FAILED
        raise CutFailure(FailedBy.CLAIM_READ, exc) from exc


async def _failed_of(positions: KvBucketLike, cut: CutKey, standing: CutStanding, prefix: str) -> FailedCut | None:
    """a named cut's failed record, read under its claim (one KV read, by key); a record whose pin the cut's listing
    already reaches is stale (a success that did not read it) and is deleted here."""
    found = await read_failed(positions, cut, prefix=prefix)
    if found is not None and isinstance(standing, Recorded) and found.passed_by(standing.reached):
        await _cleared(positions, cut, standing.reached, prefix)
        return None
    return found


async def _recorded(
    positions: KvBucketLike,
    cut: CutKey,
    version: int | None,
    code: str,
    pinned: CutPosition,
    error: Exception,
    prefix: str,
    key: str,
) -> FailedCut | None:
    """the cut's failed record written, its name first in the set's value at ``key`` (:func:`_name_first`); None
    when either write failed or the name could not be written (logged): the cut then holds the set's position as
    before, the safe side."""
    try:
        if not await _name_first(positions, key, cut.cut):
            return None
        return await record_failed(
            positions, cut, version=version, code=code, pinned=pinned, error=error, prefix=prefix
        )
    except Exception as exc:  # prawduct:allow prawduct/broad-except -- with no record the cut holds the set's position, as before the record existed
        contain(
            exc,
            log=log,
            what="file set: a failed cut's record was not written; the cut holds the set's position",
            extra={"set": cut.set_name, "cut": cut.cut},
        )
        return None


async def _cleared(positions: KvBucketLike, cut: CutKey, upto: CutPosition, prefix: str) -> bool:
    """the cut's failed record deleted once its listing reaches the record's pin; a failure to delete is logged and
    the record stays (the next pass that reads it finds it stale)."""
    try:
        return await clear_failed(positions, cut, upto=upto, prefix=prefix)
    except Exception as exc:  # prawduct:allow prawduct/broad-except -- the cut's files are listed; a stale record is deleted by the next pass that reads it
        contain(
            exc,
            log=log,
            what="file set: a failed cut's record was not cleared; the next pass reading it finds it stale",
            extra={"set": cut.set_name, "cut": cut.cut},
        )
        return False


class Rekeyed:
    """a set's range read again with every key (``moved_keys(whole_on_reset=False)``), once for the set, for a cut
    writing a reset as a delta when the set's one read left a reset table's keys unread
    (:attr:`MovedKeys.keys_unread`). The first cut asking reads it, in its own tally; every later cut takes the same
    read. Its segment is the set's to close (:meth:`aclose`), once every cut has read from it; given the pass's walks
    (``UpdatePass.walks``) the read is one of theirs, a range another set's read walked with every key lent, not walked
    again, and a result holding a walk the walks' to close (:attr:`MovedKeys.kept`).

    WHY lazily, not decided before the read: each cut's choice is asked under its claim, after the set's read named the
    cut; a set whose cuts all write a reset whole (the reports' browser files) never reads a reset's keys, and a cut
    writing it as a delta still gets every key of the range, as one read of the set gave before.
    """

    def __init__(self, read: Callable[[JobPool], Awaitable[MovedKeys]]) -> None:
        self._read = read
        self._lock = asyncio.Lock()
        self._moved: MovedKeys | None = None

    async def keys(self, pool: JobPool) -> tuple[MovedKeys, bool]:
        """the range's every key, read on ``pool`` by the first cut asking.

        :param pool: the asking cut's measured pool (its tally counts the read's job when it is the first)
        :ptype pool: JobPool
        :return: the read, and whether this call made it
        :rtype: tuple[MovedKeys, bool]
        """
        async with self._lock:
            first = self._moved is None
            if self._moved is None:
                self._moved = await self._read(pool)
            moved = self._moved
        return moved, first

    async def aclose(self) -> None:
        """the read's segment let go, off the loop (as the set's own read is); nothing when it was never read, or
        when the pass's walks keep it (:attr:`MovedKeys.kept`: they close it after every set).

        :return: nothing
        :rtype: None
        """
        if self._moved is not None and self._moved.segment is not None and not self._moved.kept:
            await self._moved.segment.aclose()


async def update_set(
    positions: KvBucketLike,
    lease: KVLease | None,
    writer: FileSetWriter,
    at: UpdatePass,
    cuts: Sequence[FileSetSpec],
    *,
    concurrency: int,
    key_prefix: str | None = None,
    position_prefix: str,
    choices: VersionChoices | None = None,
    claims: CutClaims | None = None,
    code: str = "",
    failed_prefix: str,
) -> SetUpdate:
    """one pass over a whole set: the set's position read by key, the new changes' keys read ONCE from it, the cuts
    they name claimed and written (each under its lease, at most ``concurrency`` at once, each from its own listing),
    and the set's position advanced by compare-and-set to the lowest every named cut reached.

    The key's bucket is the caller's, declared as the repo's buckets are: memory storage, replicated (R3), no TTL.
    Nothing else is kept: the cuts' listings stay the truth, and a lost key is re-derived from them (:func:`settle_set`'s
    rule 1: while a cut has no file nothing is created and the pass runs provisionally, :attr:`SetUpdate.unfiled`).
    Under each named cut's claim the key is read once more: absent, or below the pass's start, the cut reads its own
    range from its listing. The pass never creates the key, nor merges over a position found below its start.

    **Each cut's version, the caller's** (``choices``). WHY (reports, 2026-12-08, the 13 list jobs a cut diagnosed in
    ``design-frontend-full-and-delta-loads.md``): a caller of :func:`write_cut_update` gives each cut its own
    :class:`VersionChoice` (its version number, its time from its own rows, a reset written whole, its computed
    tables); one pass over the set must take the same per cut, or the caller cannot move from one read a cut to one
    read a set. ``choices`` is asked once for each named cut this process holds and that has a file, under its claim
    and before its pass (a cut not named, held elsewhere, current or with no file is never asked: an unnamed cut costs
    the caller nothing either), with the cut's live record read once under the claim (:data:`VersionChoices`: what the
    caller works the version's time and a first view's carry from); the same record numbers the version written, so
    the cut's ``live.json`` is read once for both. Its answer is the cut's ``choice`` exactly as
    :func:`write_cut_update` takes it.
    On the set's one read, :attr:`VersionChoice.computed` is asked with the set's moved keys (every named cut's, by
    the cut column), or the cut's own when it read its own range (:attr:`CutWrite.own_read`). An error from
    ``choices`` fails that cut alone (``Outcome.FAILED``, nothing written) and holds the set's position, as any failed
    cut does. A cut answered :attr:`Wrote.RESET` (``whole_on_reset``) holds the set's position too: the caller writes
    its full after the pass, and until its listing records it the cut must still read the reset's range.

    **The caller's claims** (``claims``). A replica that follows its sets (``landed_cuts.LandedFollow``) passes the one
    long-lived ``CutClaims`` its follow holds, built with its landed notes (``CutClaims(lease, listing=,
    landed=LandedCuts(lease))``): each cut written is announced landed under its lease, and each cut held elsewhere is
    pushed to the follow as a skip as its claim ends. Given a lease instead, the pass builds claims of its own (no
    notes, no follow told), as it always did. Which of the two never changes what the pass reads, writes or holds.

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param lease: the process's lease over its leases bucket (the cuts' claims, built for this pass); None with
        ``claims``
    :ptype lease: KVLease | None
    :param writer: the file-set writer over the volume (with ``claims``, over the same volume as theirs)
    :ptype writer: FileSetWriter
    :param at: what the pass reads from
    :ptype at: UpdatePass
    :param cuts: every cut of the set, in the order to try them
    :ptype cuts: Sequence[FileSetSpec]
    :param concurrency: the most cuts this process works on at once
    :ptype concurrency: int
    :param key_prefix: the claims' lease keys' leading token; None for :data:`CUT_LEASE_PREFIX`. Only with ``lease``
    :ptype key_prefix: str | None
    :param position_prefix: the set position's key's leading token (:func:`set_position_key`): the caller's
        lease-stored form of :data:`SET_POSITION_PREFIX` (``KVLease.stored_key``), required because the caller's grant
        on a shared bucket covers only its own scope ("The keys' prefixes" in the module docstring)
    :ptype position_prefix: str
    :param choices: each named cut's version choice (its number, time, reset rule and computed tables), asked with the
        cut and its live record under its claim (:data:`VersionChoices`); None for the defaults
        (:class:`VersionChoice`), every cut alike, and the record read at the write as before
    :ptype choices: VersionChoices | None
    :param claims: the caller's long-lived claims, announcing to its landed notes and pushing skips to its follow;
        None builds claims over ``lease``
    :ptype claims: CutClaims | None
    :param code: the caller's code identity, kept in a failed cut's record (``failed_cuts.FailedCut.code``): a build
        at another code tries the cut again
    :ptype code: str
    :param failed_prefix: the failed records' keys' leading token (``failed_cuts.failed_cut_key``): the caller's
        lease-stored form of ``FAILED_CUT_PREFIX``, required for the same reason as ``position_prefix``
    :ptype failed_prefix: str
    :return: what the pass read, named, wrote and left the set's position at
    :rtype: SetUpdate
    :raises ValueError: when the cuts are not of one set, the sources not of one cut rule, ``concurrency`` below one,
        or not exactly one of ``lease`` and ``claims`` given (a key prefix with ``claims`` too); each before anything
        is read
    :raises GenerationUnavailableError: when the epoch log cannot be read
    :raises DeltaListMismatchError: when a durable list disagrees with the set's position
    :raises SharedArrowFullError: when the store has no room for the keys
    :raises BrokenProcessPool: when a worker died
    """
    held = _claims_of(lease, claims, writer, key_prefix)
    set_name, rule = _set_name(cuts), _rule(at)
    specs = {spec.cut: spec for spec in cuts}
    key = set_position_key(set_name, prefix=position_prefix)
    tables = tuple(at.wanted)
    position, revision, names, marked, settled = await _start_of(
        positions, key, writer, set_name, specs, at, failed_prefix=failed_prefix
    )
    rederived = settled is not None
    listings = 0 if settled is None else settled.listings_read
    unfiled = () if settled is None else settled.unfiled
    unpositioned = () if settled is None else settled.unpositioned
    # rule 1: the key absent and a cut with no file: the pass runs from the lowest listing of the cuts with a file and
    # stores nothing
    provisional = bool(unfiled)
    nothing = SetUpdate(
        set_name,
        position,
        rederived,
        listings,
        (),
        (),
        None if provisional else position,
        False,
        _NO_COSTS,
        unfiled,
        unpositioned=unpositioned,
    )
    if position is None or reaches(Recorded(reached=position), at.wanted):
        return nothing
    # WHY a reset's keys are left unread when the caller gives choices (dev replay, 2026-12-12): after a data reset each
    # set's one read decoded 15 to 17 million key rows (about 45 s a pod a reset, each of 21 sets) and every cut was
    # answered the reset, which reads no key. Given no choice every cut writes a reset as a delta (the default), so the
    # keys are read as before; given choices, a cut writing it as a delta reads them once for the set (``rekeyed``)
    async with making(at.pool) as made:
        moved = await moved_keys(
            made.pool,
            at.reader,
            _sources(at),
            position,
            at.wanted,
            at.delta_root,
            list_workers=at.list_workers,
            asks=at.asks,
            walks=at.walks,
            whole_on_reset=choices is not None,
        )

    async def every_key(pool: JobPool) -> MovedKeys:
        return await moved_keys(
            pool,
            at.reader,
            _sources(at),
            position,
            at.wanted,
            at.delta_root,
            list_workers=at.list_workers,
            asks=at.asks,
            walks=at.walks,
        )

    rekeyed = Rekeyed(every_key)
    try:
        read_costs = made.costs(moved, [])
        named = _named(moved, specs, rule, at.every)
        done: dict[CutKey, CutWrite] = {}
        # each named cut's failed record as the pass leaves it: read under its claim, or written there for its work
        # failing (``failed_cuts``); a cut in it holds nothing back (:func:`_held_at`)
        failed: dict[CutKey, FailedCut] = {}

        async def advance(cut: CutKey, standing: CutStanding) -> ListedAt | None:
            found = await _claim_read(_failed_of(positions, cut, standing, failed_prefix))
            if found is not None:
                failed[cut] = found
            written = CutWrite(cut, Wrote.NO_FILE, _NO_COSTS)
            choice: VersionChoice | None = None
            try:
                if (
                    isinstance(standing, Recorded)
                    and (found is not None or cut.cut in names)
                    and _below(standing.reached, position)
                ):
                    # a failed cut the set moved past: its keys from the set's read would skip the changes between
                    # its listing and the set's position (its failed change among them), so it is written whole.
                    # WHY by its record or its name in the set's value, never by its listing alone: every cut the
                    # changes did not name stands below the set's position as the set moves on, so a listing below
                    # it says nothing by itself. The name, written by the compare-and-set that moved the set past
                    # the cut and read with the position (no read of its own), holds when the record is lost or
                    # deleted by hand: the cut is still written whole, never a delta from the set's read
                    written = CutWrite(cut, Wrote.BEHIND, _NO_COSTS, reached=_reach(moved))
                elif isinstance(standing, Recorded) and not set(tables) <= set(standing.reached):
                    # its listing records no position for a table of the pass (the set gained it after the cut was
                    # written): no range of it can be read from the listing, so it is written whole (:func:`_pass`)
                    written = CutWrite(cut, Wrote.REDEFINED, _NO_COSTS)
                elif isinstance(standing, Recorded) and _listed_unfit(cut, standing, specs[cut.cut]):
                    # its files record another definition (other columns or another key: the owner's ruling,
                    # 2026-12-11 06:06Z): written whole, its own range never read, no choice asked, no row read. The
                    # set's one read above is per table, from the set's position, for every cut it names; it reads
                    # no cut's listing, so it cannot leave a cut out, and a copy file keyed otherwise than the
                    # definition still refuses it whole (``DeltaKeyMismatchError``: the report's key and the copy's
                    # disagree)
                    written = CutWrite(cut, Wrote.REDEFINED, _NO_COSTS, reached=_reach(moved))
                elif isinstance(standing, Recorded):
                    start = await _claim_read(
                        _cut_start(positions, key, tables, standing.reached, position, provisional)
                    )
                    async with making(at.pool) as tally:
                        shared = moved if start is None else None
                        # the cut's own choice, asked inside its tally (whatever the caller runs to make it is the
                        # cut's cost) and only now: held, behind and with a file, so a cut this pass never writes
                        # asks nothing. Asked with the cut's live record, read here once and handed on to the
                        # write, which numbers the version from it instead of reading it again. None keeps the
                        # defaults and the read at the write (a cut that writes nothing then reads no record), the
                        # same path as a caller giving no choices
                        live = None if choices is None else await _claim_read(_live_of(writer, set_name, cut.cut))
                        choice = None if live is None or choices is None else await choices(cut, live)
                        written = await _pass(
                            at, writer, specs[cut.cut], cut, standing, tally, shared, start, choice, live, rekeyed
                        )
            except CutFailure:
                raise
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- recorded and re-raised as itself; the claim answers FAILED
                # the cut's own build failed: recorded under its claim before the claim is let go and before the
                # set's compare-and-set, so the set moves on past it (the owner, 2026-12-09)
                recorded = await _recorded(
                    positions,
                    cut,
                    None if choice is None else choice.version,
                    code,
                    at.wanted,
                    exc,
                    failed_prefix,
                    key,
                )
                if recorded is not None:
                    failed[cut] = recorded
                raise
            if written.wrote is Wrote.WRITTEN and cut in failed and written.reached is not None:
                if await _cleared(positions, cut, written.reached, failed_prefix):
                    del failed[cut]
            done[cut] = _logged(written)
            return _advanced_to(written)

        outcomes = await held.advance_behind(
            [(CutKey(set_name, cut), at.wanted) for cut in named], concurrency=concurrency, advance=advance
        )
    finally:
        # awaited, freed off the loop: the set's one read closed on the loop thread was part of the stalls measured at
        # :func:`_read_and_write`'s close
        try:
            if moved.segment is not None and not moved.kept:
                # a result holding the pass's walk is the walks' to close (``moved_keys.RangeWalks``), after every set
                await moved.segment.aclose()
        finally:
            await rekeyed.aclose()
    updates = tuple(CutUpdate(outcome, done.get(outcome.cut), failed.get(outcome.cut)) for outcome in outcomes)
    reached: CutPosition | None = None
    advanced = False
    if not provisional:
        recorded = frozenset(cut.cut for cut in failed)
        pruned = await _pruned(positions, writer, set_name, names - recorded, updates, position, failed_prefix)
        reached, advanced = await _stored(
            positions,
            key,
            revision,
            position,
            # a named cut whose record is gone is answered BEHIND and holds the position as a cut with no record
            # does: the lost record falls to the safe side (the owner, 2026-12-09)
            _held_at(position, moved, updates, at.wanted, recorded),
            at.wanted,
            (names, (names - pruned) | recorded, pruned),
            named=marked,
        )
    log.info(
        "file set: one read for the set",
        extra={
            "extra_data": {
                "set": set_name,
                "named": list(named),
                "outcomes": [update.outcome.outcome.value for update in updates],
                "advanced": advanced,
                "rederived": rederived,
                "unfiled": list(unfiled),
            }
        },
    )
    return SetUpdate(
        set_name,
        position,
        rederived,
        listings,
        named,
        updates,
        reached,
        advanced,
        read_costs,
        unfiled,
        keys_unknown=_keys_unknown(moved),
    )
