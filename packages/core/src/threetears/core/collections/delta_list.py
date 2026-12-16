"""a durable list of each table's epoch records that name delta files, kept as long as the files: read by position.

**Why** (``design-frontend-full-and-delta-loads.md``, "Recovery", rule 5, and "What the recovery table needs from 3tears
to be true", item B). The epoch log is the only thing that names a commit's delta file, and the log is kept 24 hours
(:data:`~threetears.core.collections.epoch_change.EPOCH_CHANGE_MAX_AGE`) while the files are kept for good. A consumer
further back than the log was answered ``aged_out``, and everything downstream answered that with a whole rebuild. An
election runs for months: a consumer three months behind must read exactly as one a minute behind. So the writer keeps,
beside the delta files, the list of every record of each table, in the log's order, for as long as the files.

**Numbered by the list, not by the log** (owner, 2026-12-02, option E). A token's count is the log stream's sequence,
shared by every table (``threetears.epoch.generation``: "A table's sequences are not consecutive"), so no block name
can be computed from a token. The list numbers its own entries: position ``K`` (1, 2, 3, ...), dense and only ever
increasing per table and incarnation, assigned by the one writer (the fold, under the write lease) as it adds entries
in log order. A consumer holds its place as a :class:`DeltaListPosition`: the token it has handled through and the
list position of the table's last record at or before it.

**Layout.** ``<root>/<table>/records/<incarnation>/<K // 128>.json``: block ``b`` holds positions ``b * 128`` to
``b * 128 + 127`` (block 0 from position 1). A full block never changes; the open block (the newest, not full) is
replaced whole (temporary name, flushed, renamed) once per fold round that adds to it. Block 0 also names where the
list starts (``starts_after``: the list holds every record of the table after that token). JSON, not Arrow: a block
is at most 128 small entries (about 230 bytes each, 30 KB a block at most), read whole and never column-picked, and
the time index of the file sets (``file_set_files``) is kept the same way; no data row and no key is ever in it.

**An entry** is one record's immutable facts: its position, its token, its delta file (or none), whether it names its
file unconfirmed, whether it is a load's intent record (names its writer's beat), whole-table, reset, keys-unknown,
quiet-time cleanup, and its commit's lowest and highest row epochs (``s_min``, ``s_max``): the bracket every row the
commit wrote is stamped in, which lets the writer read the commit's rows back from L3 by an epoch range of the table's
restore index when its file is lost, whatever its age (``delta_recreate``, plan T9). Both come from the record
(``EpochChange.s_min`` / ``EpochChange.s_max``, the committing transaction's lowest and highest stamps, named on every
record of the commit); a record from a writer built before ``s_max`` (or a write that joined no transaction) names none,
and its entry's ``s_max`` is ``null``. Nothing in an entry can change after it is written: a file confirmed later is
confirmed in the file itself (``DeltaKeyRows.confirmed``), and an intent superseded is superseded by a later entry
naming its file. Both are derived when a range is read, by the same rules the log path applies
(:func:`~threetears.core.collections.epoch_change.superseded_intents`), so an entry is written once, final.

**A gap entry.** When the writer's walk of the log finds records it never heard already gone (the writer was down past
the log's retention), the list says so exactly: one entry ``{gap_after: L, token: U}``, "the records of the table in
(L, U] are not known", and carries on after U. A reader whose range reaches into a gap is answered ``list_gap``, never
a guess. No durable thing but the log names a record's token, so nothing can fill a gap; see "crash" below.

**Reads by name.** A range read after position ``K_H`` opens block ``(K_H + 1) // 128`` and each next one while the
block it read was full, and stops at the first entry whose token is past the reader's copy position P: for R entries,
at most ``ceil(R / 128) + 1`` blocks, whatever the table's history. No directory is listed, no index file read. Only
the writer's restart and a consumer's one-time adoption of a position look for the newest block, by name (doubling,
then halving: about ``2 * log2(blocks)`` existence checks).

**A range cut short keeps what it read** (:attr:`DeltaListRange.held`). A range that stops past the reader's position
(the log's tail not holding a record yet, a gap, a tail the log let go) answers incomplete, and also the part before
the stop, complete, with where the reader stands after it. A caller passing a wait takes those keys and reads on from
there next pass: each block is opened once, never again to take the keys before the stop.

**What the reads cost** (``DeltaListAt.costs``, ``DeltaListRange.costs``). Each answer carries the
:class:`~threetears.core.process_workers.JobCost` of every worker job its call ran, one a job, in the order run,
measured in the worker, beside :attr:`DeltaListRange.blocks_read`: a consumer accounts for its list reads without
running them itself. The pool's own metrics count each job once, as for any job (``ProcessWorkers.run_costed``); the
costs here are the same measures, handed on, never a second count. A job that raises carries its cost on the error
(``process_workers.job_cost``); a call that raises, whatever raised it, carries every job's cost it ran, the finished
ones' and the raising one's, in the order its answer would have listed them (``process_workers.job_costs``): the
order run for :func:`delta_list_position`, the tables' order for :func:`delta_file_ranges_at`, which lets every
table's read end before it raises the first error in that order. A part already read (:attr:`DeltaListRange.held`) carries none: its jobs are counted
once, on the answer that read them, as its blocks are.

**Crash between a commit and its entry.** The writer saves a commit's delta file, commits, then the record is
appended to the log; the list entry is written by a later fold round, which walks the log by key from the list's last
token. A writer that dies after the commit and before the round loses nothing: the next round (its own after a
restart, or the next lease holder's) walks from the list's last token again and writes the entry, exactly. A file
saved for a commit that never landed has no record, so the list never names it. The one case no walk can mend is a
record that left the log before any walk heard it (the writer down longer than the log's retention): the record's token
was only in the log, so that span is written as a gap entry (above), typed, never approximated.

**Kept as long as the files** (:data:`~threetears.core.collections.delta_files.DeltaRetention`). Kept, nothing is ever
deleted. Deleting, the fold's own delete step (``DeltaFolds._delete_covered``) also removes, in the same step, each
full block, oldest first, whose every named file is gone, and moves ``floor.json`` past it; a range read reaching
below the floor is answered ``thinned``.

**What a pre-change range gets.** A list is started, at the writer's first round after this change, after the oldest
record the log still holds (the log's front): every record the log holds is backfilled from the log, by key, exactly.
Records older than that have no record anywhere: a delta file carries no token, so no listing of the volume could put
one in order among the tokens. A range starting before a list's ``starts_after`` is answered ``before_list``; a table
with no list yet, ``no_list`` or ``list_not_started`` (below). Each typed, none ``aged_out``.

**No list yet** (:data:`~threetears.core.collections.epoch_change.LIST_NOT_STARTED`). A list of an incarnation exists
once the writer's first round under that log has written its block 0; a full's cut made before that round holds a
token alone, and the list is not there to place it. Whether it will be is told by name, one existence check of the
table's list directory, ``<root>/<table>/records/``, and nothing removes it (thinning removes blocks, never the
directory). Present, the writer lists the table and begins this log's list at its next round: ``list_not_started``, a
wait, and the same read then gives the range. Absent, no writer has ever folded the table (it does not opt in, or its
writer predates lists): ``no_list``, final.

**Begun before the first full** (:func:`begin_delta_list_job`). The writer makes the directory, durably (the
directory's own entry flushed), before anything of the table a reader can hold a token of is published: at its start,
for every table it folds, before the start rebuilds or recovers anything; and in the rebuild's and the recovery's
worker job, before their manifest goes (the only two that put a table into a full, or a table's full onto a new log).
So a full is never on the volume ahead of its table's begun list, and an absent directory means "never listed", not
"listed later". A crash between the two leaves the directory and no full: the next start begins again (it is there)
and publishes as any start does. The directory alone, no block: a reader built before ``list_not_started`` looks only
for block 0 of its incarnation and answers ``no_list`` without it, exactly as before the directory was made, so a
begun-but-empty list reads to it as an absent one, and no upgrade order is owed.

**Across a restore** (study of unknown keys, 2026-12-02, cause 5). A log NATS lost is put back under a new incarnation,
and each table's list of it is a new list (its own directory). A reader holding ``lost:seq`` whose copy position is of
the new incarnation is carried over by the restore's own label (``EpochLogExtent.continues``, one read of the log's
state): once it names the reader's incarnation and a ``covered_from`` at or before ``seq``, the reader stands just
before the new list's first entry (``{new}:0``, position 0) and reads on as any reader does, every restored record
naming its owed keys file. While the log is still being restored from the reader's
(:class:`~threetears.core.collections.epoch_change.LogRestoring`), the range is a wait
(:data:`~threetears.core.collections.epoch_change.LOG_RESTORING`), never unknown. A mark older than ``covered_from``,
another log's restore, or a log that names no lineage is ``incarnation``, final. Nothing is written for the bridge: the
label is the log's own, read when asked, so a list written before this (or by an older writer) is read the same way.

**How far the walk reached** (build plan T10; owner's ruling 2026-12-04, option A). The list holds a table's records,
and a reader past its newest entry walks the log from that entry. For a QUIET table that entry is old: once the log's
retention (24 hours) passes it, while other tables' records move the log on, the walk is ``aged_out`` and the reader
was answered ``list_behind_log``, a whole recovered file because of age, though no record of the table was lost (the
2026-12-02 dev incident). So the writer's list round, each round the log's head moved past what it recorded, records per
table the token its walk vouches the list holds every record through, and the list position of its newest entry at or
before it: ``<root>/<table>/records/<incarnation>/reached.json``, beside the blocks, read and written by name (key:
table and incarnation; one small file, never a listing). A reader whose range runs past the list's end trusts the list
to that point and walks the log only after it. No clock decides anything: the point is a fact of the walk.

When the writer may record it (``DeltaFolds._advance_list``): the log's state is read, then the table's newest record
(``EpochLogNewest.newest_epochs``, state first, so a record at or before the state's head is seen as the newest or
before it). The list holds every record through the head when it holds the table's newest record the log holds; or,
when the log holds none of the table, when the log's front, read after that, has not passed the list's own end (no
record after it can have left the log unheard). Anything else records nothing (the writer down past the log's
retention: a record may have gone unheard), and its reader is answered as before. It is written after the round's
entries, so the entries it counts are on the volume before it.

How a reader trusts it: only when its list position is at or before the newest entry the same read saw (or the reader's
own position). The reader reads the blocks, then the point, and the writer writes them the other way round, so a point
past what the reader's blocks held most often means a round landed between its two reads (replay 1209b, Cause B): the
reader then reads the list's tail again, once, by block number from the block it ended in (the head, for a token-only
position), and trusts the point if that read reaches it. A point still naming entries this reader cannot see (a block
not visible to it yet) is not trusted, and the range is read as if there were none. A range past the point that the log
no longer holds is a real loss, answered ``list_behind_log`` as before, never stretched.

**A record the log dropped** (owner's ruling 2026-12-04). A walk of the log's tail that stops short of the reader's
position under the reader's own log, the log's front not past it (``RECORD_DROPPED``), lost a record for good: a record
is never "not yet" on that walk. It is answered as the log letting go of a record the list has not reached,
``list_behind_log``, final, as for retention; never passed on as a wait. A walk the log moved under
(``record_missing``: another incarnation, or gone mid-walk) is still passed on, and the next read judges the log as it
then is.

**A quiet table marked past the reach** (dev round 2, 2026-12-10: 612 cuts stuck at a pod's start). The log's walk
takes the position it walks to for one of the table's own records (a follower walks to the table's own generation), so
a walk that ends before it says a record was dropped. A copy marks a QUIET table at the log's head (a full's token, or
the first-sight quiet move): a record of another table. Walked to from the writer's reach before the writer's next list
round recorded a reach past it, the walk found nothing of the table, the position was not the table's, and the reader
was told ``list_behind_log``, final, though nothing moved. So a walk answered ``record_dropped`` that stopped before
the reader's position is judged once more against the table's own newest record the log holds (``_table_walk``: one
``newest_epochs`` read, the log's state then the last record of each of the table's keys; and, only when the log holds
none of the table, the log's state once more for its front). The walk is complete when it found that record, or the
record is at or before where the walk started: records leave this log only from its front (retention; discard-new
evicts nothing), or by a reset's rollup, which leaves a newer record of its key, so none of the table can be missing
past the newest one held. When the log holds none of the table, the front read after must not have passed the walk's
start, the writer's own rule for its reach (``DeltaFolds._heard``). Anything else stays as before: ``aged_out`` (the
front past the walk's start) and a newest record the walk did not find (a real drop) are ``list_behind_log``, final.

**A quiet mark, then a later write** (cobalt dev replay 2026-12-12: 208 cuts refused in one move). A newest record past
the reader's position (the table written again after the copy marked it at the head) cannot alone be told from a
record lost before the position. So the table's records are walked once more, by key, from the walk's start to that
newest record, the table's own (``_quiet_before_a_later_write``): the range is complete, with nothing of the table in
it, only when that walk is complete (each key's records link back to its start: a record lost between is named by the
next record of its key), it found no record of the table between what the first walk found and the position, it met
no reset of any database (a reset's rollup is the one way a record within the log's age leaves with nothing naming
it), and the log read after it is unmoved for the table (same incarnation, front not past the start, the same newest
record). Anything else is ``list_behind_log``, final, as before. That walk reads the table's records from the walk's
start, the first walk's among them, so it is run only when it reads at most ``_WALKED_SPAN`` records (``_walkable``);
over that the range waits (``LIST_NOT_REACHED``) for the writer's next list round, which lists the table to its
generation, past the position, and the same read then takes the span from the list with no walk (cobalt dev
2026-12-16: from an idle writer's reach :945032 to the head :1050406, 105,374 records, ~64 MiB a pod, tripped NATS'
slow-consumer limit on both pods).

**A place of a list begun again** (dev 2026-12-12). A reset empties the volume, each table's list with it, and the
writer begins the list again from place 1; a consumer's position kept elsewhere (a set's, in NATS) still names a place
of the list removed. A read checked only the entry at exactly the reader's place, so while the new list was shorter
than the place it read nothing to check, numbered the log's records on from the stale place, and the consumer wrote
that back (699672@4 where the new list holds 699675 at 3). A reader's place is the place of its token's last record,
so the read refuses (``DeltaListMismatchError``), from what it already reads and nothing more: an entry at or below the
place whose token is past the reader's; a list starting at or after the reader's token while the reader holds a place
past 0 (block 0, read when the place is below 127); and, where the list ends before the place, a recorded reach at or
past the reader's token whose place is below the reader's (the list holds every record through the reach). What none
of these can show (a place past a list with no reach yet, past block 0) is caught when the list grows to it. A
refused place whose token is before every entry the list holds is answered ``before_list`` instead (below).

**A place a reset took away** (dev replay 16, 2026-12-12). A reader past the list's end numbers the log's records on
from the list's last place; a reset that rolls those records up before the writer lists them leaves the list going on
from its last place with the reset, so the reader's place is past every place the list will give its token. Where a
read refuses a place so (an entry at or below it past the reader's token, or the writer's reach at or past the token
at a place below it), the list's own place of the token is found by name (the halving, ``_search_job``) and, when the
list's first entry past the token is a reset, the range is read from there: it begins with the reset, which is the
whole table, so the reader takes the reset's path. That place is 0 when the list began again below the token (after
the log's front) and its first entry is the reset (dev replay 17: a cleared volume, the cold start's reset at place 1).
A list begun again under the token (starting after it, or holding no entry at or before it and no reset next) is
answered ``before_list`` at the first read, never a mismatch first. Anything else still refuses.

Rolling upgrade: a list with no point (an older writer's) reads exactly as before; an older reader never opens the
point (it reads blocks by number and ``floor.json``), so the blocks it reads are byte for byte as before.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from threetears.core.collections.epoch_change import (
    LIST_NOT_REACHED,
    LIST_NOT_STARTED,
    LOG_RESTORING,
    OWED_CLEARED,
    RECORD_DROPPED,
    RESET_REASON,
    DeltaFileRange,
    DeltaFileRecord,
    EpochChange,
    EpochChangeReader,
    EpochLogExtent,
    EpochLogNewest,
    EpochLogNewestData,
    EpochWalk,
    LogRestoring,
)
from threetears.core.collections.generation import split_generation_token
from threetears.core.loop_turns import STEP_ITEMS, LoopTurns, emptied_in_turns
from threetears.core.process_workers import JobCost, ProcessWorkers, job_cost, job_costs, with_job_costs
from threetears.core.utils.atomic_write import atomic_write_sync
from threetears.interfaces.errors import PicklesWhole

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

__all__ = [
    "DeltaListAt",
    "DeltaListEntry",
    "DeltaListMismatchError",
    "DeltaListPast",
    "DeltaListPosition",
    "DeltaListRange",
    "QuietSpans",
    "RecordedPosition",
    "append_delta_list_job",
    "begin_delta_list_job",
    "delta_file_ranges_at",
    "delta_list_entries",
    "delta_list_entry_at",
    "delta_list_gap",
    "delta_list_head_job",
    "delta_list_listed",
    "delta_list_past",
    "listed_at",
    "position_text",
    "delta_list_position",
    "quiet_past",
    "thin_delta_list_job",
]

#: the entries a block holds: a block's name says where it starts and ends. 128 as the file sets' time index
#: (``file_set_files._TIMES_BLOCK``): one block is a single small read, and a range of R records reads
#: ceil(R / 128) + 1 of them
_BLOCK: Final = 128

_FORMAT: Final = 1
_RECORDS: Final = "records"
_FLOOR: Final = "floor.json"
#: how far the writer's walk reached (module docstring, "How far the walk reached"): not a number, so never a block's
#: name, and a reader built before it never opens it
_REACHED: Final = "reached.json"
_SUFFIX: Final = ".json"
_TABLE_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_NAME: Final = re.compile(r"^[A-Za-z0-9_.-]+$")

#: an entry as it crosses to and from a worker: (position, token, file, unconfirmed, intent, whole_table, reset,
#: keys_unknown, cleanup, s_min, s_max, gap_after), then ``True`` only for a keys-only file's entry (the file names keys
#: without their rows, ``EpochChange.delta_file_keys_only``). A gap entry has no file, every flag False, and
#: ``gap_after`` set. Why the mark only where it is true: every other entry keeps its twelve fields on disk and in a
#: worker's answer, as every list written before it holds them, so the list's format stays 1 and an older reader of
#: the list reads a keys-only entry as a file it takes keys from, which is all a list reader takes. An owed file's entry
#: (``EpochChange.delta_file_owed``) carries ``(keys_only, kind)``: written ``"owed": kind`` on disk, only there. Its
#: ``unconfirmed`` is true, so an older reader of the list waits on it as on any unconfirmed file until the file reads
#: confirmed: its confirmation is the file's own mark, which every reader of a range reads with the entries
_Entry = tuple[Any, ...]


class DeltaListMismatchError(ValueError):
    """a list entry is not what its position or the reader's position says it is: a block holding a position out of
    its place, or a reader's position whose token disagrees with the list's entries there. Never a guess: the reader
    stops."""


@dataclass(frozen=True, slots=True)
class DeltaListPosition:
    """where a consumer stands in one table's list: the token it has handled every record through, and the list
    position of the table's last record at or before that token (0: none yet).

    :ivar token: the epoch, ``{incarnation}:{N}``: a record's, or a quiet mark past the table's last record
    :ivar position: the list position of the table's last record at or before :attr:`token`
    """

    token: str
    position: int


@dataclass(frozen=True, slots=True)
class DeltaListRange:
    """one table's range read by position (:func:`delta_file_ranges_at`).

    :ivar span: the range as :func:`~threetears.core.collections.epoch_change.delta_file_ranges` answers it, each record
        with its list :attr:`~threetears.core.collections.epoch_change.DeltaFileRecord.position`; ``incomplete`` with a
        list reason (``no_list``, ``before_list``, ``list_gap``, ``thinned``, ``list_behind_log``, ``incarnation``,
        and the waits ``log_restoring`` and ``list_not_started``) where the list cannot give it, never ``aged_out``
    :ivar reached: where the consumer stands once it has handled :attr:`span`: ``(upto, position of the last record at or
        before upto)``; None unless the span is complete
    :ivar blocks_read: the list blocks opened (an absent one tried counts)
    :ivar held: on an incomplete :attr:`span` that stopped past the reader's position (the log's tail not holding a
        log moved under the walk, ``record_missing``; a gap; the log let go of the tail), the part before the stop, already read:
        complete, every record after the reader's position through the token before
        :attr:`~threetears.core.collections.epoch_change.DeltaFileRange.first_missing`, and where the reader stands
        once it has handled them. A caller that passes a wait takes these keys and reads on from :attr:`held`'s
        :attr:`reached` next pass, never reading the same blocks again for them (its own :attr:`blocks_read` is 0:
        they are counted once, on this answer). None when complete, or when nothing stands between the reader's
        position and the stop
    :ivar costs: what each worker job the read ran cost, measured in its worker, in the order run (module docstring,
        "What the reads cost"): one for a range the list was read for, none for one answered without a job; never
        part of the answer's equality. :attr:`held`'s is empty: counted once, here
    :ivar detail: for a range the log's walk left incomplete, the walk as text for a log line: its own reason
        (``aged_out``, ``record_dropped``, ``record_missing``), where it started, where the list ended, the writer's
        reach the read trusted, and the position walked to (:func:`_walk_detail`); None otherwise. Never read for the
        reason (that is :attr:`span`'s) and never part of the answer's equality. Why (dev round 2, 2026-12-10): 612 cuts
        logged ``list_behind_log`` and nothing said which walk, from where to where, had decided it
    """

    span: DeltaFileRange
    reached: DeltaListPosition | None
    blocks_read: int
    held: DeltaListRange | None = None
    costs: tuple[JobCost, ...] = field(default=(), compare=False)
    detail: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class DeltaListAt:
    """a token's list position, or why there is none (:func:`delta_list_position`).

    :ivar position: the position; None when :attr:`reason` says why not
    :ivar reason: ``no_list``, ``list_not_started`` (a wait: module docstring, "No list yet"), ``before_list``,
        ``list_gap``, ``thinned``, ``list_behind_log``, ``incarnation`` or a log walk's reason; None when found
    :ivar blocks_read: the list blocks opened to find it, as :attr:`DeltaListRange.blocks_read` counts them (an absent
        one tried counts): the newest block's, and each the halving opened; the existence checks that found the newest
        block by name are not block reads
    :ivar costs: what each worker job the search ran cost, measured in its worker, in the order run (module
        docstring, "What the reads cost"); never part of the answer's equality
    :ivar detail: for a token the log's walk could not count to, the walk as text for a log line
        (:attr:`DeltaListRange.detail`); None otherwise, and never part of the answer's equality
    """

    position: DeltaListPosition | None
    reason: str | None = None
    blocks_read: int = 0
    costs: tuple[JobCost, ...] = field(default=(), compare=False)
    detail: str | None = field(default=None, compare=False)


def _incarnation_dir(incarnation: str) -> str:
    """the incarnation as a directory name: itself when it is plain (letters, digits, ``_ . -``, not starting ``x-``),
    else ``x-`` and its UTF-8 as hex. One to one, so two incarnations never share a list."""
    if _SAFE_NAME.match(incarnation) and not incarnation.startswith("x-") and incarnation not in {".", ".."}:
        return incarnation
    return "x-" + incarnation.encode().hex()


def _list_dir(root: Path, table: str, incarnation: str) -> Path:
    if not _TABLE_NAME.match(table):
        raise ValueError(f"a delta list's table is a plain name, not {table!r}")
    return root / table / _RECORDS / _incarnation_dir(incarnation)


def _block_path(root: Path, table: str, incarnation: str, block: int) -> Path:
    """the path of one block of a table's list: ``<root>/<table>/records/<incarnation>/<block>.json``.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation the list is of
    :ptype incarnation: str
    :param block: the block, a position over :data:`_BLOCK`
    :ptype block: int
    :return: the path
    :rtype: Path
    :raises ValueError: when the table is not a plain name
    """
    return _list_dir(root, table, incarnation) / f"{block}{_SUFFIX}"


def _block_last(block: int) -> int:
    return block * _BLOCK + _BLOCK - 1


def _block_first(block: int) -> int:
    return max(block * _BLOCK, 1)


def _seq(token: str) -> int:
    parsed = split_generation_token(token)
    if parsed is None:
        raise ValueError(f"not a generation token: {token!r}")
    return parsed[1]


def _delta_list_entry(position: int, change: EpochChange) -> _Entry:
    """one record's entry at ``position``: its immutable facts (module docstring, "An entry").

    :param position: its list position
    :ptype position: int
    :param change: the record, as the log gives it
    :ptype change: EpochChange
    :return: the entry, plain data
    :rtype: tuple
    """
    reset = change.whole_table and (change.reason == RESET_REASON or (not change.prefixes and change.partition is None))
    return (
        position,
        change.token,
        change.delta_file,
        change.delta_file_unconfirmed,
        change.unconfirmed_writer is not None,
        change.whole_table,
        reset,
        change.keys_unknown,
        change.cleanup,
        change.s_min,
        change.s_max,
        None,
        *_tail(change.delta_file_keys_only, change.delta_file_owed),
    )


#: below this many records a walk's entries are made on the event loop, from it on on a thread taking turns with it
#: (:func:`delta_list_entries`). Why (cobalt dev, 2026-12-15): the writer's list round made one entry a record of the
#: walk since its list's end, thousands after a burst, in one turn of the loop (one of the 50-230 ms stalls). Measured
#: 2026-12-15 (macOS arm64, Python 3.14): an entry takes 0.36 us, a thread's round trip 24-26 us; 1,024 entries are
#: about 0.37 ms, under :data:`threetears.core.loop_turns._HOLD_SECONDS`
_INLINE_ENTRIES: Final = 1024


def _entries_made(first: int, changes: Sequence[EpochChange], turns: LoopTurns | None) -> tuple[_Entry, ...]:
    """:func:`_delta_list_entry` of each record, at ``first`` and on; taking ``turns`` a record at a time on a thread.

    :param first: the first record's list position
    :ptype first: int
    :param changes: the records, in the log's order
    :ptype changes: Sequence[EpochChange]
    :param turns: the thread's turns with the caller's loop; None on the loop itself
    :ptype turns: LoopTurns | None
    :return: the entries, built here and handed back whole
    :rtype: tuple[tuple, ...]
    """
    made: list[_Entry] = []  # function-local
    for position, change in enumerate(changes, first):
        if turns is not None:
            turns.take()
        made.append(_delta_list_entry(position, change))
    return tuple(made)


def _entries_in_turns(
    first: int, changes: Sequence[EpochChange], loop: asyncio.AbstractEventLoop
) -> tuple[_Entry, ...]:
    """:func:`_entries_made` on a thread, taking turns with ``loop``."""
    return _entries_made(first, changes, LoopTurns(loop))


async def delta_list_entries(first: int, changes: Sequence[EpochChange]) -> tuple[_Entry, ...]:
    """each record's entry (:func:`_delta_list_entry`), at ``first`` and on: on a thread taking turns with the running
    loop from :data:`_INLINE_ENTRIES` records on, on the loop below.

    :param first: the first record's list position
    :ptype first: int
    :param changes: the records, in the log's order (a walk's)
    :ptype changes: Sequence[EpochChange]
    :return: the entries, in order
    :rtype: tuple[tuple, ...]
    """
    if len(changes) < _INLINE_ENTRIES:
        return _entries_made(first, changes, None)
    return await asyncio.to_thread(_entries_in_turns, first, changes, asyncio.get_running_loop())


def _tail(keys_only: bool, owed: str | None) -> tuple[Any, ...]:
    """an entry's optional tail (:data:`_Entry`): nothing for most, ``(True,)`` for a keys-only file's, and
    ``(keys_only, kind)`` for an owed file's."""
    if owed is not None:
        return (keys_only, owed)
    return (True,) if keys_only else ()


def delta_list_gap(position: int, after: str, upto: str) -> _Entry:
    """a gap entry at ``position``: the table's records in ``(after, upto]`` are not known (module docstring).

    :param position: its list position
    :ptype position: int
    :param after: the last token the list holds every record through
    :ptype after: str
    :param upto: the token the list carries on after
    :ptype upto: str
    :return: the entry, plain data
    :rtype: tuple
    """
    return (position, upto, None, False, False, False, False, False, False, None, None, after)


_FIELDS: Final = (
    "k",
    "token",
    "file",
    "unconfirmed",
    "intent",
    "whole_table",
    "reset",
    "keys_unknown",
    "cleanup",
    "s_min",
    "s_max",
    "gap_after",
)


def _encoded_entry(entry: Sequence[Any]) -> dict[str, Any]:
    encoded = dict(zip(_FIELDS, entry[: len(_FIELDS)], strict=True))
    if len(entry) > len(_FIELDS) and entry[len(_FIELDS)]:
        encoded["keys_only"] = True  # written only where true (_Entry)
    if len(entry) > len(_FIELDS) + 1 and entry[len(_FIELDS) + 1] is not None:
        encoded["owed"] = entry[len(_FIELDS) + 1]  # written only on an owed file's entry (_Entry)
    return encoded


def _decoded_entry(body: Mapping[str, Any]) -> _Entry:
    return (
        int(body["k"]),
        str(body["token"]),
        body["file"],
        bool(body["unconfirmed"]),
        bool(body["intent"]),
        bool(body["whole_table"]),
        bool(body["reset"]),
        bool(body["keys_unknown"]),
        bool(body["cleanup"]),
        body["s_min"],
        body["s_max"],
        body["gap_after"],
        # only on a keys-only file's entry (_Entry); absent from every other, and from a list written before it
        *_tail(bool(body.get("keys_only")), body.get("owed")),
    )


def _read_block(path: Path, block: int) -> tuple[list[_Entry], str | None] | None:
    """a block's entries and (block 0) where the list starts; None when absent. Each entry's position is checked
    against its place. Blocking."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:  # NOSILENT: absent; the caller says what that means (the list's end, thinned, none)
        return None
    body = json.loads(raw)
    if body.get("format") != _FORMAT or int(body.get("block", -1)) != block:
        raise DeltaListMismatchError(f"{path}: not block {block} of a delta list of format {_FORMAT}")
    entries = [_decoded_entry(item) for item in body["entries"]]
    for offset, entry in enumerate(entries):
        if entry[0] != _block_first(block) + offset:
            raise DeltaListMismatchError(f"{path}: position {entry[0]} at place {_block_first(block) + offset}")
    return entries, body.get("starts_after")


def _write_block(path: Path, block: int, entries: Sequence[Sequence[Any]], starts_after: str | None) -> int:
    body: dict[str, Any] = {"format": _FORMAT, "block": block, "entries": [_encoded_entry(e) for e in entries]}
    if block == 0:
        body["starts_after"] = starts_after
    data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_sync(path, data, mode=0o644)
    return len(data)


def _floor(directory: Path) -> int:
    try:
        return int(json.loads((directory / _FLOOR).read_bytes())["floor"])
    except FileNotFoundError:  # NOSILENT: never thinned: the list starts at block 0
        return 0


def _read_reach(directory: Path, incarnation: str) -> tuple[str, int] | None:
    """how far the writer's walk reached in this list (module docstring, "How far the walk reached"): (the token the
    list holds every record through, the list position of its newest entry at or before it); None when no writer
    recorded one (an older writer, or none yet), or it names another incarnation. Read by key: one small file, by name
    (``<root>/<table>/records/<incarnation>/reached.json``). Blocking."""
    try:
        body = json.loads((directory / _REACHED).read_bytes())
    except FileNotFoundError:  # NOSILENT: no point recorded: the list is read as before
        return None
    if body.get("format") != _FORMAT:
        raise DeltaListMismatchError(f"{directory / _REACHED}: not a reach of format {_FORMAT}")
    token, position = str(body["reached"]), int(body["position"])
    parsed = split_generation_token(token)
    if parsed is None or parsed[0] != incarnation or position < 0:
        raise DeltaListMismatchError(f"{directory / _REACHED}: {token!r} at {position} is no reach of {incarnation}")
    return token, position


def _trusted_reach(reach: tuple[str, int] | None, seen: int) -> str | None:
    """the point a reader may trust the list to: the recorded one, when its position is at or before ``seen`` (the
    newest entry the reader's own read saw, or its own position); None otherwise. Why: the writer records the point
    after the entries it counts, but a reader on another pod may still see an older block (the open block is replaced
    whole, by rename), and a point naming entries it cannot see would make it skip them."""
    if reach is None or reach[1] > seen:
        return None
    return reach[0]


def _record_reach_job(root: str, reaches: Sequence[tuple[str, str, str, int]]) -> tuple[tuple[str, int], ...]:
    """record how far the writer's walk reached in each table's list (module docstring, "How far the walk reached"),
    one small file a table, replaced whole (temporary name, flushed, renamed); the worker's job, one a list round for
    every table it names. Blocking.

    :param root: the delta files' root
    :ptype root: str
    :param reaches: each table's (table, incarnation, token the list holds every record through, list position of its
        newest entry at or before it)
    :ptype reaches: Sequence[tuple[str, str, str, int]]
    :return: each table's bytes written, in the order given
    :rtype: tuple[tuple[str, int], ...]
    :raises ValueError: when a table is not a plain name
    """
    written: list[tuple[str, int]] = []
    for table, incarnation, token, position in reaches:
        body = {"format": _FORMAT, "reached": token, "position": int(position)}
        data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        directory = _list_dir(Path(root), table, incarnation)
        directory.mkdir(parents=True, exist_ok=True)
        atomic_write_sync(directory / _REACHED, data, mode=0o644)
        written.append((table, len(data)))
    return tuple(written)


def _reach_job(root: str, table: str, incarnation: str) -> tuple[str, int] | None:
    """:func:`_read_reach` in a worker: the writer's read of its own point when it first holds a list. Blocking."""
    return _read_reach(_list_dir(Path(root), table, incarnation), incarnation)


def _head_and_reach_job(
    root: str, table: str, incarnation: str
) -> tuple[tuple[int, str, str | None, int] | None, tuple[str, int] | None, int]:
    """the list's newest entry (:func:`delta_list_head_job`), its recorded reach (:func:`_read_reach`) and the head
    blocks opened (1, or 2), in one job. By name: the head's existence checks and one block, then one small file; the
    head once more when the reach names an entry past it. Blocking.

    WHY the second head (replay 1209b, Cause B): the writer writes a round's entries, then its point, so a head read
    before the round and a point read after it name a point past the head; distrusted, the token was placed by a walk
    from the old head, which retention had let go (``list_behind_log``, final). Read once more, the head holds the
    round's entries; a point still past it is not trusted, as before."""
    head = delta_list_head_job(root, table, incarnation)
    reach = _read_reach(_list_dir(Path(root), table, incarnation), incarnation)
    if head is not None and reach is not None and reach[1] > head[0]:
        return delta_list_head_job(root, table, incarnation), reach, 2
    return head, reach, 1


def append_delta_list_job(
    root: str, table: str, incarnation: str, starts_after: str, entries: Sequence[Sequence[Any]]
) -> tuple[int, int]:
    """add ``entries`` to the table's list, each in its block; the worker's job (blocking, file I/O and JSON).

    Each block touched is read, the new entries appended after its last, and written whole (temporary name, flushed,
    renamed). An entry the block already holds at its position (another holder of the lease wrote it, or this round is
    a retry) must be the same, and is not written again. ``entries`` may be empty to start a list: block 0 is then
    written naming ``starts_after``.

    :param root: the delta files' root
    :ptype root: str
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param starts_after: where a list started now starts (block 0's ``starts_after``); ignored once it exists
    :ptype starts_after: str
    :param entries: the new entries, positions consecutive
    :ptype entries: Sequence[tuple]
    :return: (files written, bytes written)
    :rtype: tuple[int, int]
    :raises DeltaListMismatchError: when a block holds a different entry at a position, or the new entries do not
        follow its last
    """
    base = Path(root)
    written = 0
    size = 0
    by_block: dict[int, list[Sequence[Any]]] = {}  # function-local: the new entries, by block
    for entry in entries:
        by_block.setdefault(int(entry[0]) // _BLOCK, []).append(entry)
    if not by_block:
        path = _block_path(base, table, incarnation, 0)
        if _read_block(path, 0) is None:
            return 1, _write_block(path, 0, [], starts_after)
        return 0, 0
    for block, new in sorted(by_block.items()):
        path = _block_path(base, table, incarnation, block)
        held = _read_block(path, block)
        present, start = ([], starts_after) if held is None else (list(held[0]), held[1])
        fresh: list[Sequence[Any]] = []
        for entry in new:
            place = int(entry[0]) - _block_first(block)
            if place < len(present):
                if tuple(present[place]) != tuple(entry):
                    raise DeltaListMismatchError(
                        f"{path}: position {entry[0]} holds {present[place]!r}, not {tuple(entry)!r}"
                    )
                continue
            if place != len(present) + len(fresh):
                raise DeltaListMismatchError(f"{path}: position {entry[0]} does not follow the block's last")
            fresh.append(entry)
        if not fresh:
            continue
        size += _write_block(path, block, [*present, *fresh], start)
        written += 1
    return written, size


def delta_list_head_job(root: str, table: str, incarnation: str) -> tuple[int, str, str | None, int] | None:
    """the newest entry of the table's list: (its position, its token, where the list starts, the newest block); None
    when the table has no list of this incarnation. Found by name: the floor's block, then doubling and halving on the
    block number (about ``2 * log2(blocks)`` existence checks), never a listing. Blocking.

    :param root: the delta files' root
    :ptype root: str
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :return: (position, token, starts_after, block) or None; a list holding no entry yet answers position 0 and its
        ``starts_after`` as the token
    :rtype: tuple[int, str, str | None, int] | None
    """
    base = Path(root)
    directory = _list_dir(base, table, incarnation)
    floor = _floor(directory)
    if not _block_path(base, table, incarnation, floor).is_file():
        return None
    low, step = floor, 1
    while _block_path(base, table, incarnation, low + step).is_file():
        low, step = low + step, step * 2
    high = low + step  # absent
    while high - low > 1:
        middle = (low + high) // 2
        if _block_path(base, table, incarnation, middle).is_file():
            low = middle
        else:
            high = middle
    held = _read_block(_block_path(base, table, incarnation, low), low)
    if held is None:
        return None
    entries, start = held
    starts = start if low == 0 else _starts_after(base, table, incarnation, floor)
    if not entries:
        if starts is None:
            raise DeltaListMismatchError(f"{table}: an empty block {low} of a list that names no start")
        return 0, starts, starts, low
    return entries[-1][0], entries[-1][1], starts, low


def _starts_after(base: Path, table: str, incarnation: str, floor: int) -> str | None:
    if floor > 0:
        return None  # block 0 thinned: the list's start is below the floor, and a read there is answered thinned
    held = _read_block(_block_path(base, table, incarnation, 0), 0)
    return None if held is None else held[1]


class _PlaceNotHeld(PicklesWhole, DeltaListMismatchError):
    """the list holds no place the reader's: an entry at or below it past the reader's token, or the writer's reach
    at or past the token at a place below it, or a place past 0 under a list starting at or after the token. Never
    leaves :func:`_read_list_job`, which answers it ``before_list`` (the list starts after the token), from the reset
    after the reader's token (:func:`_reset_anchor`), or raises it as a plain :class:`DeltaListMismatchError`.

    :ivar opened: the list blocks the refused read opened (counted on the read that follows it)
    """

    def __init__(self, message: str, opened: int) -> None:
        super().__init__(message)
        self.opened = opened


def _reset_anchor(base: Path, table: str, incarnation: str, mine: int) -> tuple[int | None, int, bool]:
    """the list place of the table's last entry at or before ``mine`` (a reader's token's sequence), when the list's
    next entry is a reset whose token is past ``mine``; None otherwise. With the list blocks opened, and whether the
    list starts after ``mine`` (block 0's ``starts_after`` past it: the list began again after the reader's token, so
    the read is answered ``before_list``, no place searched; or it starts at or before ``mine`` and holds no entry at
    or before it, the first past it no reset: begun again under the reader, whose place past 0 it never held). Blocking.

    By name: the head's existence checks and its block (block 0's start with it, :func:`delta_list_head_job`), the
    floor, the halving on block numbers (:func:`_search_job`, about ``log2(blocks)`` blocks), then the one block
    holding the next place. Asked only where a read refused the reader's place (:func:`_read_list_job`), never on a
    read that agrees with it."""
    head = delta_list_head_job(str(base), table, incarnation)
    floor = _floor(_list_dir(base, table, incarnation))
    anchor: int | None = None
    opened = 1
    # block 0's start, None when block 0 was thinned (or names none): only an unthinned list says where it starts
    start = None if head is None or head[2] is None else _seq(head[2])
    before = start is not None and mine < start
    if head is not None and not before and _seq(head[1]) > mine:
        status, place, searched = _search_job(str(base), table, incarnation, mine, floor, head[3])
        opened += searched
        # a place of an entry the list holds at or before ``mine``: the halving answers the place before the floor's
        # first entry when every entry kept is past ``mine``, and that place is no entry the list vouches for, but for
        # place 0 of a list whose block 0 starts at or before ``mine``: the list holds every record after its start,
        # so a token between the start and the first entry stands at place 0. WHY (dev replay 17, 2026-12-12: 210 cuts
        # failed one move, ERROR each, written whole a move late): a volume cleared under a set's position in NATS
        # (720687 at 107), the writer began the list again after the log's front, below that token, and its first
        # entry was the table's cold-start reset (721513 at 1); place 0 was refused here and the read failed
        lowest = 0 if start is not None else max(1, floor * _BLOCK)
        if status == "ok" and place >= lowest:
            block = (place + 1) // _BLOCK
            held = _read_block(_block_path(base, table, incarnation, block), block)
            opened += 1
            entries = () if held is None else held[0]
            offset = place + 1 - _block_first(block)
            following = entries[offset] if 0 <= offset < len(entries) else None
            if following is not None and following[6] and following[11] is None and _seq(following[1]) > mine:
                anchor = place
        # the reader's token stands before every entry the list holds and no reset follows it: the list began again
        # under the reader (a place past 0 of one list holds a token past its first entry), answered as one before it
        before = status == "ok" and place == 0 and start is not None and anchor is None
    elif head is not None and start is not None and head[0] == 0:
        # a list begun again at or after the token and holding no entry yet: no place past 0 is one of its
        before = True
    return anchor, opened, before


def _read_list_job(
    root: str, table: str, incarnation: str, after_token: str, after_position: int, upto: str
) -> tuple[str, tuple[_Entry, ...], int, bool, str | None, str | None]:
    """the table's entries after ``after_position`` up to the first whose token is past ``upto``; the worker's job
    (blocking): :func:`_list_read`, and where it refuses the reader's place as one the list cannot hold, read once more
    from the list's place of the reader's token when the list's first entry past that token is a reset.

    WHY (cobalt dev replay 16, 2026-12-12: 48 cuts of two sets held back at every move, their readers served the files
    from before the night's reset). A reader past the list's end numbers the log's records on from the list's last
    place (module docstring, "What the list has not reached"): 90 records of ``lsf_projections`` after the writer's
    reach 712000, so the cuts stood at 712148, place 338. The reset at 713413 rolled those records up before the writer
    listed them, so the list went on 711906 at 248, the reset at 249: place 338 is one the list can never hold, and
    each read refused it (``DeltaListMismatchError``: first the reach 713438 at 249, then the entry at 256). A reset is
    the whole table, so for a reader whose token is before it nothing before it matters: the range read from the
    list's own place of the token begins with the reset, and the reader takes the reset's path (``cut_updates``
    ``Wrote.RESET``: the cut written whole once, as every other cut of the reset was). A list begun again under the
    reader (it starts after the token, or holds no entry at or before it and no reset follows it) is answered
    ``before_list`` at once, as a place-0 reader before it is. Anything else the list disagrees with still refuses, as
    before: never a place guessed.

    :param root: the delta files' root
    :ptype root: str
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param after_token: the reader's token
    :ptype after_token: str
    :param after_position: the reader's position
    :ptype after_position: int
    :param upto: the reader's copy position, a token
    :ptype upto: str
    :return: as :func:`_list_read`, the blocks opened counting every read and search the answer took
    :rtype: tuple[str, tuple, int, bool, str | None, str | None]
    :raises DeltaListMismatchError: when the list's entries disagree with the reader's position, the list holds an
        entry at or before its token (or its block 0 was thinned), and no reset after its token explains it
    """
    base = Path(root)
    try:
        answer = _list_read(base, table, incarnation, after_token, after_position, upto)
    except _PlaceNotHeld as refused:
        anchor, searched, before = _reset_anchor(base, table, incarnation, _seq(after_token))
        if before:
            # WHY (dev replay 17, 2026-12-12): a list begun again after the reader's token holds none of its places; it
            # was refused (``DeltaListMismatchError``, ERROR a cut) and only the next try, from the token placed again,
            # answered ``before_list``, a move late. Answered so at the first read, as a place-0 reader is: on one list
            # a place past 0 holds a token past its first entry, so this is never a mismatch of one list
            answer = ("before_list", (), refused.opened + searched, False, None, None)
        elif anchor is None:
            raise DeltaListMismatchError(str(refused)) from None
        else:
            try:
                status, entries, opened, ended, gap_after, reached = _list_read(
                    base, table, incarnation, after_token, anchor, upto
                )
            except _PlaceNotHeld as again:
                raise DeltaListMismatchError(str(again)) from None
            answer = (status, entries, refused.opened + searched + opened, ended, gap_after, reached)
    return answer


def _list_read(
    base: Path, table: str, incarnation: str, after_token: str, after_position: int, upto: str
) -> tuple[str, tuple[_Entry, ...], int, bool, str | None, str | None]:
    """the table's entries after ``after_position`` up to the first whose token is past ``upto`` (blocking). Opens
    block ``(after_position + 1) // 128``, and the next while the one read was full; where the list ends before
    ``upto``, also reads how far the writer's walk reached (:func:`_read_reach`, one small file by name).

    :param base: the delta files' root
    :ptype base: Path
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param after_token: the reader's token
    :ptype after_token: str
    :param after_position: the reader's position
    :ptype after_position: int
    :param upto: the reader's copy position, a token
    :ptype upto: str
    :return: (status, entries, blocks opened, whether the list ended before ``upto``, the gap's ``gap_after``, and
        where the list ended before ``upto`` the token the reader may trust it to (:func:`_trusted_reach`), else
        None). Status ``ok``, ``no_list``, ``list_not_started`` (:func:`_no_list`), ``before_list``, ``thinned`` or
        ``list_gap``
    :rtype: tuple[str, tuple, int, bool, str | None, str | None]
    :raises DeltaListMismatchError: when the list's entries disagree with the reader's position; :class:`_PlaceNotHeld`
        where they show a place the list cannot hold
    """
    directory = _list_dir(base, table, incarnation)
    high, mine = _seq(upto), _seq(after_token)
    found: list[_Entry] = []
    opened = 0
    # the newest list position this read saw (an entry, or the reader's own): a recorded point past it is not trusted
    seen = after_position

    def scan(block: int, first: bool) -> tuple[str, tuple[_Entry, ...], int, bool, str | None, str | None] | int:
        """read the blocks from ``block`` on, adding each entry past the last found: the answer, or the block the list
        ended in before ``upto`` (absent, or not full)."""
        nonlocal opened, seen
        while True:
            held = _read_block(_block_path(base, table, incarnation, block), block)
            opened += 1
            if held is None:
                if not first:
                    return block
                if block < _floor(directory):
                    return "thinned", (), opened + 1, False, None, None
                if block == 0:
                    return _no_list(base, table), (), opened + 1, False, None, None
                # the reader's position is past the list's newest block: the list has not reached it yet
                opened += 1
                return block
            entries, start = held
            if first and block == 0 and after_position == 0:
                if start is None or mine < _seq(start):
                    return "before_list", (), opened, False, None, None
            if block == 0 and after_position > 0 and start is not None and mine <= _seq(start):
                # place 1 is the first record after the list's start, so a reader at a place past 0 holds a token past
                # the start. One at or before it holds a place of a list since begun again (a reset emptied the volume,
                # its list with it; the set's position in NATS was kept): refused before it is numbered on, and answered
                # by :func:`_read_list_job` (``before_list`` when the token is before the start)
                raise _PlaceNotHeld(
                    f"{table}: the reader's {after_token} at position {after_position} is at or before where the list "
                    f"starts ({start}): a place of a list begun again",
                    opened,
                )
            done = int(found[-1][0]) if found else after_position
            for entry in entries:
                seen = max(seen, int(entry[0]))
                if entry[0] <= after_position and _seq(entry[1]) > mine:
                    # WHY every place at or below the reader's, not its own alone (dev 2026-12-12, a reset's list begun
                    # again under a kept set position 699672@4): while the new list was shorter than 4 the reader's own
                    # place was never read, the read numbered the log's records on from 4 and the set wrote that back.
                    # The reader's place is its token's last record's, so no entry at or below it is past its token
                    raise _PlaceNotHeld(
                        f"{table}: position {entry[0]} is the record at {entry[1]}, past the reader's "
                        f"{after_token} at position {after_position}",
                        opened,
                    )
                if entry[0] <= done:
                    continue
                if entry[0] == after_position + 1 and _seq(entry[1]) <= mine:
                    raise DeltaListMismatchError(
                        f"{table}: position {entry[0]} is the record at {entry[1]}, at or before the reader's "
                        f"{after_token} at position {after_position}"
                    )
                if entry[11] is not None:
                    if _seq(entry[11]) >= high:
                        return "ok", tuple(found), opened, False, None, None
                    return "list_gap", tuple(found), opened, False, entry[11], None
                if _seq(entry[1]) > high:
                    return "ok", tuple(found), opened, False, None, None
                found.append(entry)
            first = False
            if not entries or entries[-1][0] < _block_last(block):
                return block
            block += 1

    ended = scan((after_position + 1) // _BLOCK, True)
    if not isinstance(ended, int):
        return ended
    # key: (table, incarnation); one small file, read only where the list ends before the reader's copy position
    reach = _read_reach(directory, incarnation)
    if reach is not None and reach[1] < after_position and _seq(reach[0]) >= mine:
        # the writer vouches the list holds every record through its reach, the newest at place reach[1]; a token at or
        # before the reach is placed at or before it. A reader's place past it is a place of a list since begun again
        # (dev 2026-12-12: 699672@4 over a new list vouched through its head with 3 entries), refused here, where the
        # list ended before the reader's place: never numbered on from a place the list cannot have
        raise _PlaceNotHeld(
            f"{table}: the reader's {after_token} at position {after_position} is past the list's reach "
            f"{reach[0]} at position {reach[1]}: a place of a list begun again",
            opened,
        )
    if reach is not None and reach[1] > seen:
        # WHY (replay 1209b, Cause B; owner's ruling): the writer writes a round's entries, then its point. A reader
        # whose blocks came before the round and whose point came after saw a point past its entries, distrusted it,
        # and walked the log from the list's old end, which retention had let go: list_behind_log, final, though the
        # round's entries were on the volume. The point says they are, so the list's tail is read again, once, by
        # block number from the block it ended in; a point still ahead after that is not trusted, as before
        ended = scan(ended, False)
        if not isinstance(ended, int):
            return ended
    return "ok", tuple(found), opened, True, None, _trusted_reach(reach, seen)


def _no_list(base: Path, table: str) -> str:
    """why a table has no list of an incarnation (module docstring, "No list yet"):
    :data:`~threetears.core.collections.epoch_change.LIST_NOT_STARTED` when its writer lists it (the table's list
    directory exists, by name), else ``no_list``. Read by key: one existence check of ``<root>/<table>/records/``, never a
    listing. Blocking."""
    return LIST_NOT_STARTED if (base / table / _RECORDS).is_dir() else "no_list"


def _no_list_job(root: str, table: str) -> str:
    """:func:`_no_list` in a worker. Blocking."""
    return _no_list(Path(root), table)


def begin_delta_list_job(root: str, tables: Sequence[str]) -> tuple[str, ...]:
    """begin each table's list (module docstring, "Begun before the first full"): make ``<root>/<table>/records/`` and
    flush its entry (and the table's directory's, when made now), so a reader that finds it absent knows no writer ever
    listed the table. Called by the writer before it publishes anything of the tables; blocking (run it on a thread or
    in a worker).

    By name: one existence check a table, and a directory made and flushed only where it is absent, so a table begun
    costs one check at each later call. No block is written: what a block says (where the list starts) is the writer's
    first round's to say, from the log. A table whose name is not plain is left out: it has no list to begin (its list
    round refuses it, :func:`_list_dir`), so a reader of it is answered ``no_list`` as before.

    :param root: the delta files' root
    :ptype root: str
    :param tables: the tables the writer folds
    :ptype tables: Sequence[str]
    :return: the tables begun by this call (those already begun are not named)
    :rtype: tuple[str, ...]
    :raises OSError: when a directory cannot be made or flushed: the caller publishes nothing of the table then
    """
    base = Path(root)
    begun: list[str] = []
    for table in tables:
        if not _TABLE_NAME.match(table):
            continue
        records = base / table / _RECORDS
        if records.is_dir():
            continue
        new_table = not records.parent.is_dir()
        records.mkdir(parents=True, exist_ok=True)
        _flushed(records.parent)  # the ``records`` entry
        if new_table:
            _flushed(base)  # the table's own entry
        begun.append(table)
    return tuple(begun)


def _flushed(directory: Path) -> None:
    """flush a directory's entries to the volume (a made name is durable once this returns). Blocking."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _search_job(root: str, table: str, incarnation: str, seq: int, low: int, high: int) -> tuple[str, int, int]:
    """the position of the table's last record at or before ``seq``, by halving on blocks ``low..high`` (each holding
    entries in token order); (status, position, blocks read): ``ok``, ``list_gap`` (``seq`` falls in a gap).
    Blocking."""
    base = Path(root)
    opened = 0

    def first_seq(block: int) -> tuple[int, list[_Entry]]:
        nonlocal opened
        opened += 1
        held = _read_block(_block_path(base, table, incarnation, block), block)
        if held is None or not held[0]:
            raise DeltaListMismatchError(f"{table}: block {block} of the list is absent or empty below its newest")
        return _seq(held[0][0][1]), held[0]

    while low < high:
        middle = (low + high + 1) // 2
        if first_seq(middle)[0] <= seq:
            low = middle
        else:
            high = middle - 1
    start, entries = first_seq(low)
    position = entries[0][0] - 1 if start > seq else entries[0][0]
    for entry in entries:
        if _seq(entry[1]) > seq:
            if entry[11] is not None and _seq(entry[11]) < seq:
                return "list_gap", 0, opened
            break
        position = entry[0]
    return "ok", position, opened


async def _costed(workers: ProcessWorkers, costs: list[JobCost], job: Callable[..., Any], *args: Any) -> Any:
    """``job(*args)`` on ``workers``, its cost added to ``costs`` (the call's own list, function-local to it): the
    answer as :meth:`~threetears.core.process_workers.ProcessWorkers.run` gives it. A job that raises carries its cost
    on the error (``process_workers.job_cost``), and it is added to ``costs`` too, so the call's error can carry every
    job's (``process_workers.job_costs``)."""
    try:
        answer, cost = await workers.run_costed(job, *args)
    except Exception as error:
        raised = job_cost(error)
        if raised is not None:
            costs.append(raised)
        raise
    costs.append(cost)
    return answer


async def delta_list_position(
    reader: EpochChangeReader, root: Path, table: str, token: str, *, workers: ProcessWorkers
) -> DeltaListAt:
    """the list position of a token-only position: the one-time step a consumer takes to hold (token, position).

    A token at or before the list's newest entry is found in the list itself, by halving on its blocks (by name; about
    ``log2(blocks)`` reads): exact whatever its age. A token past it (the list not yet written that far) is counted
    from the newest entry by a walk of the log by key, which must be complete; the list's entries for those records,
    once written, are checked against it by every later read.

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param token: the consumer's token
    :ptype token: str
    :param workers: the worker processes the list's blocks are read in
    :ptype workers: ProcessWorkers
    :return: the position, or why there is none, with the list blocks opened (:attr:`DeltaListAt.blocks_read`) and
        what each worker job it ran cost (:attr:`DeltaListAt.costs`)
    :rtype: DeltaListAt
    :raises GenerationUnavailableError: when the log cannot be read
    :raises DeltaListMismatchError: when the list's blocks are not in order
    Each error carries every worker job's cost the search ran, in the order run (``process_workers.job_costs``).
    """
    costs: list[JobCost] = []
    try:
        return await _position_at(reader, root, table, token, workers, costs)
    except Exception as error:
        with_job_costs(error, costs)
        raise


async def _position_at(
    reader: EpochChangeReader, root: Path, table: str, token: str, workers: ProcessWorkers, costs: list[JobCost]
) -> DeltaListAt:
    """:func:`delta_list_position`, each worker job's cost added to ``costs`` as it ends (:func:`_costed`)."""
    parsed = split_generation_token(token)
    if parsed is None:
        raise ValueError(f"not a generation token: {token!r}")
    incarnation, seq = parsed
    # key: (table, incarnation); the newest block by name, then the recorded reach, one small file by name
    head, reach, opened = await _costed(workers, costs, _head_and_reach_job, str(root), table, incarnation)
    # the head job opens one block (the newest, or the floor's, tried and found absent), two when it read the head again
    if head is None:
        reason = await _costed(workers, costs, _no_list_job, str(root), table)
        return DeltaListAt(None, reason, opened, tuple(costs))
    head_position, head_token, starts_after, head_block = head
    if starts_after is not None and seq < _seq(starts_after):
        return DeltaListAt(None, "before_list", opened, tuple(costs))
    if head_position == 0 and seq <= _seq(head_token):
        # a list begun and holding no entry yet: its head token is where it starts, so the reader stands there, before
        # its first entry. Never a halving over its blocks, which hold none to compare (block 0 empty)
        return DeltaListAt(DeltaListPosition(token=token, position=0), blocks_read=opened, costs=tuple(costs))
    if seq <= _seq(head_token):
        floor = await _costed(workers, costs, _floor_job, str(root), table, incarnation)
        status, position, searched = await _costed(
            workers, costs, _search_job, str(root), table, incarnation, seq, floor, head_block
        )
        opened += searched
        if status != "ok":
            return DeltaListAt(None, status, opened, tuple(costs))
        if floor > 0 and position < floor * _BLOCK:
            return DeltaListAt(None, "thinned", opened, tuple(costs))
        return DeltaListAt(DeltaListPosition(token=token, position=position), blocks_read=opened, costs=tuple(costs))
    # past the list's newest entry: the list holds every record through the writer's recorded reach, when this read can
    # see its newest entry (_trusted_reach: its position is the head's), so the log is walked only after it
    reached = _trusted_reach(reach, head_position)
    start = reached if reached is not None and _seq(reached) > _seq(head_token) else head_token
    if seq <= _seq(start):
        return DeltaListAt(
            DeltaListPosition(token=token, position=head_position), blocks_read=opened, costs=tuple(costs)
        )
    walk = await _table_walk(reader, table, start, token)
    if not walk.complete:
        detail = _walk_detail(walk, start, head_token, reached, token)
        return DeltaListAt(None, _walk_reason(walk.reason), opened, tuple(costs), detail)
    return DeltaListAt(
        DeltaListPosition(token=token, position=head_position + len(walk.changes)),
        blocks_read=opened,
        costs=tuple(costs),
    )


def _walk_reason(reason: str) -> str:
    """the list's reason for a walk of the log's tail that is not complete: ``list_behind_log`` when the log let go of a
    record the list has not reached (retention, ``aged_out``; or a record gone for good, ``record_dropped``), final;
    else the walk's own (``record_missing``: the log moved, judged again by the next read).

    WHY (owner's ruling 2026-12-04): a record is never "not yet" on the log's walk, so a dropped one passed on as the
    walk's reason held every reader on a record nothing brings back."""
    return "list_behind_log" if reason in ("aged_out", RECORD_DROPPED) else reason


async def _table_walk(reader: EpochChangeReader, table: str, start: str, upto: str) -> EpochWalk:
    """the log's walk of ``table``'s records after ``start`` up to ``upto``, judged against the table's own newest
    record when the walk says one was dropped (module docstring, "A quiet table marked past the reach").

    The walk (``changes_after``) takes ``upto`` for one of the table's records and calls a walk that ends before it
    ``record_dropped``. A copy's mark of a quiet table is a record of another table, so for it that answer is asked
    again: complete when the walk found the table's newest record the log holds, or a second walk to a newest record
    past ``upto`` vouches nothing of the table lay between (:func:`_found_the_newest`), the same records. A second walk
    that would read more than :data:`_WALKED_SPAN` records is not run: the walk is answered
    :data:`~threetears.core.collections.epoch_change.LIST_NOT_REACHED`, a wait every reader of the list takes as one,
    which the writer's next list round ends (it lists the table to its generation, past ``upto``, so the same read then
    reads the span from the list and walks nothing). Every other answer is the walk's own. No read beyond the walk
    unless the walk said ``record_dropped``.

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param table: the table
    :ptype table: str
    :param start: where the walk starts (the list's end, or the writer's reach the read trusts)
    :ptype start: str
    :param upto: the reader's position: the copy's, or a full's token
    :ptype upto: str
    :return: the walk, complete when nothing of the table can lie past what it found
    :rtype: EpochWalk
    :raises GenerationUnavailableError: when the log cannot be read
    """
    walk = await reader.changes_after(table, start, upto)
    if not walk.complete and walk.reason == RECORD_DROPPED and isinstance(reader, EpochLogNewest):
        found = await _found_the_newest(reader, table, start, upto, walk)
        if found:
            walk = EpochWalk(changes=walk.changes, complete=True)
        elif found is None:
            # the second walk would read more than _WALKED_SPAN records: a wait, released by the writer's next list
            # round (LIST_NOT_REACHED), never a walk of the whole span and never a final answer
            walk = EpochWalk(
                changes=walk.changes,
                complete=False,
                first_missing=walk.first_missing,
                reason=LIST_NOT_REACHED,
                resets=walk.resets,
                skipped_to=walk.skipped_to,
            )
    return walk


async def _found_the_newest(reader: EpochLogNewest, table: str, start: str, upto: str, walk: EpochWalk) -> bool | None:
    """whether a walk that stopped before ``upto`` found every record of ``table`` the log can hold up to it: the log's
    newest record of the table is one the walk found, or at or before ``start``; or, the table written again after
    ``upto``, a second walk to that newest record vouches nothing of it lay between (:func:`quiet_past`). None when
    that second walk is not run: it would read more than :data:`_WALKED_SPAN` records (:func:`_walkable`).

    What the caller needs of it is a verdict, never a record: the first walk's records are the caller's (the list's
    places past its end, a full's check's summary), and the second walk's are only judged and let go. So the bound is
    on the second walk alone, and over it nothing is guessed: the caller is told to wait (``LIST_NOT_REACHED``).

    WHY bounded (cobalt dev 2026-12-16): after a writer idle or restarted, its reach (:945032) lay a night behind the
    head (:1050406), and this second walk read every record of the table from the reach to its newest: 105,374
    quiet-time cleanup records, ~64 MiB a pod over NATS, which tripped NATS' slow-consumer limit on both pods at
    11:35:39Z. No keyed read answers it (the newest data record skips cleanup's, which are list places here; the list
    is what has not reached it): the writer's next list round, which lists the table to its generation, is what does.

    WHY this proves nothing is missing: records leave this log only from its front (retention; discard-new evicts
    nothing) or by a reset's rollup, which leaves a newer record of its key. So no record of the table can be missing
    after its newest one held. Where the log holds none of the table, a record after ``start`` may have left by the
    front since the walk read: the log's state is read once more, after the newest, and its front must not have
    passed ``start`` (the writer's own rule for its reach, ``DeltaFolds._heard``).

    Reads, by key: one ``newest_epochs`` of the one table (the log's state, then the last record of each of the
    table's keys: one read a key, never a record of another table); one more read of the log's state only when it
    holds none of the table; only when its newest is past ``upto``, one walk of its own records from ``start`` to that
    newest and one more ``newest_epochs``. Nothing when the walk reached ``upto`` (the drop it saw is not at its end:
    never this question).

    :param reader: the epoch log
    :ptype reader: EpochLogNewest
    :param table: the table
    :ptype table: str
    :param start: where the walk started
    :ptype start: str
    :param upto: where it was asked to reach
    :ptype upto: str
    What the walk read counts its own records and, when it met no reset of any database, the newest record it skipped
    as another database's table of the name (``EpochWalk.skipped_to``, said only where every key's chain it read is
    intact). WHY (cobalt dev, a pod roll of 2026-12-12: the writer's reach 712000, the new copies' quiet marks 712148,
    every report's cuts refused ``list_behind_log`` after it, County Comparison's 51 among them, with ``record_dropped
    from 712000 ... first missing 712001``; dev carries a second set, 2026_12_12, with the same table names, and other
    agents share the log): the log's newest record of the table's keys (``newest_epochs``) counts another database's
    record, which the walk reads and skips and so never names among its changes. That record lay past what the walk
    "found", short of the mark, and the range was refused though nothing of this database lay in it. Counted only with
    no reset met: another database's reset rolls up this database's older records of the key too (its rollup removes
    the key's records whoever wrote them), so past one nothing is vouched and the range stays ``list_behind_log``.

    :param walk: the walk, which stopped before ``upto``
    :ptype walk: EpochWalk
    :return: True when nothing of the table can lie between what the walk found and ``upto``; None when the second
        walk would read more than :data:`_WALKED_SPAN` records and was not run
    :rtype: bool | None
    :raises GenerationUnavailableError: when the log cannot be read
    """
    low, high = split_generation_token(start), split_generation_token(upto)
    skipped = () if walk.resets else (walk.skipped_to,)
    found = max([low[1], *(_seq(change.token) for change in walk.changes), *skipped]) if low is not None else 0
    if low is None or high is None or low[0] != high[0] or found >= high[1]:
        return False
    quiet, unwalked = await _quiet_and_unwalked(
        reader,
        {table: (start, found, high[1])},
        data_only=False,
        list_root=None,
        list_workers=None,
        handed=len(walk.changes),
    )
    if table in quiet:
        return True
    return None if table in unwalked else False


async def quiet_past(
    reader: EpochLogNewest,
    marks: Mapping[str, tuple[str, int, int]],
    *,
    data_only: bool = False,
    list_root: Path | None = None,
    list_workers: ProcessWorkers | None = None,
    spans: QuietSpans | None = None,
) -> frozenset[str]:
    """the tables of ``marks`` the log can hold no record of between what their reader already has and how far it
    reads (module docstring, "A quiet table marked past the reach"): the one rule, shared by the list's walk
    (:func:`_found_the_newest`) and a full's check against a newer floor (``cut_updates.check_full``).

    ``data_only`` (a full's check alone): judged as the data marks are (``GenerationMarks.passed``), a table is quiet
    when no record of its own between the two counts is a write: quiet-time cleanup's own deletes
    (:attr:`EpochChange.cleanup`, set by the record's cleanup floor, whether or not it names its newest data record)
    change no row a reader sees, so they are walked past. A newest record between the two counts is then walked to as
    one past the count read up to is. Given ``list_root`` and ``list_workers`` and a reader that walks, every table
    that would be walked, or whose start the log's front has passed (the walk cannot be complete), is answered from the
    durable delta list first (:func:`delta_list_past`, from the start's place found by halving, never from the list's
    start; the log read only for its tail past the list's end): quiet when it covers the span, names no record that is
    not cleanup's, and its tail's walk met no reset; refused when it covers the span and names a write or its tail met
    a reset. Before it, the log's newest data record of each such table, read by key (``EpochLogNewestData``), vouches
    the span when the log still holds the count read and that record is at or before it (:func:`_quiet_by_key`). A span
    neither answers (no list, begun again, thinned, a gap, unreadable, a tail the log let go) is walked only within
    :data:`_WALKED_SPAN` log sequences of its start, else is not quiet: never a walk of the whole span. The list's walk
    never passes ``data_only``: its walk must find every record, a cleanup record's included (each is a list place);
    its second walk is bounded too (:func:`_walkable`), and over the bound its caller waits for the writer's list
    (:func:`_found_the_newest`).

    WHY never the whole span (cobalt dev 2026-12-16): a span the list could not cover fell back to walking every record
    of the table from the pin :945032 to the head :1050406, 105,374 records, ~64 MiB a pod over NATS. Every read is by
    key: the newest data read answers the span the log holds, the list (or ``check_full``'s read of the writer's data
    mark) the span it has aged past, and what neither vouches is refused (late, never wrong) until the copy's pin moves
    or the writer's quiet move says the data mark (:func:`_quiet_by_key`).

    WHY the list first (cobalt dev 2026-12-16 11:35Z): with the log still holding the pin :945032, a full's check
    walked it record by record to the head ~:1050406, ~100k cleanup records, ~64 MiB a pod over NATS, and both pods
    were cut off as slow consumers, the move hung: a scan in disguise. The list answers the same span by key.

    WHY (cobalt dev 2026-12-16): demographic_analysis and race_detail's set positions were lifted to a quiet-moved
    full's token (:1050283, the log's head, a record of another table) while every replica's copy pinned the tables at
    their data mark (:945032); between them lay only quiet-time cleanup's records, and the log had aged past the pin.
    Every cut's full was refused (306 refused cuts, demographic_analysis 186 and race_detail 120), every minute, the old
    files served: late, not wrong, but stuck for good, since this check counted cleanup records as writes and could not
    walk an aged log.

    ``marks`` gives, per table, where its reading started (a token), the count of the newest record of the table
    already read (the start's own count when none), and the count it reads up to (the copy's mark, or the floor). A
    table is quiet when the log's state is of the start's incarnation and either

    - the table's newest record the log holds is at or before the count already read; when the log holds none of the
      table, the log's front, read once more after, must not have passed the start (no record after it can have left
      the log unheard: the writer's own rule for its reach, ``DeltaFolds._heard``); or
    - the table's newest record is past the count read up to (the table written again after the reader's mark) and
      the walk of its records from the start to that newest one (:func:`_quiet_before_a_later_write`) vouches none
      lay between: only for a reader that walks (``EpochChangeReader``).

    WHY this proves nothing is missing: records leave this log only from its front (retention; discard-new evicts
    nothing) or by a reset's rollup, which leaves a newer record of its key. So no record of a table can be missing
    after its newest one held.

    Reads, by key: one ``newest_epochs`` of the named tables (the log's state, then the last record of each table's
    keys: one read a key, never a record of another table); one more read of the log's state only when it holds none
    of some table; and only for a table written again past its count read up to, one walk of its own records from the
    start and one more ``newest_epochs`` of those tables. Nothing when ``marks`` names no table with a valid token.
    With ``data_only``, a table whose newest record lies between the two counts is walked the same way (its own records
    from the start to that newest: on 2026-12-16 dev, the cleanup records of one table since its pin), and a table
    whose start the log's front has passed, given the lists, reads its durable list first (:func:`delta_list_past`: key
    (table, incarnation); about ``2 * log2(B)`` existence checks and ``log2(B)`` blocks to find the start's place in a
    list of B blocks, then ``ceil(R / 128) + 1`` blocks forward for the R entries up to the count read up to, in a
    worker that hands back only the summary; never a block before the start's, never a listing, nothing from L3; the
    log only past the list's end), and walks the log only where the list cannot cover the span.

    :param reader: the epoch log
    :ptype reader: EpochLogNewest
    :param marks: per table, its reading's start token, the count of the newest of its records already read, and the
        count it reads up to
    :ptype marks: Mapping[str, tuple[str, int, int]]
    :param data_only: walk past quiet-time cleanup's records between the two counts, and read the durable list where
        the log has aged past the start (a full's check, ``cut_updates.check_full``); False for the list's own walk
    :ptype data_only: bool
    :param list_root: the delta files' root, which holds the durable lists; None reads no list
    :ptype list_root: Path | None
    :param list_workers: the process workers the lists' blocks are read in; None reads no list
    :ptype list_workers: ProcessWorkers | None
    :param spans: the caller's move's answers (:class:`QuietSpans`): a table's span asked before in the move is
        answered from that run, never walked again; None runs every table here
    :ptype spans: QuietSpans | None
    :return: the tables nothing of which the log can hold between their count read and their count read up to
    :rtype: frozenset[str]
    :raises GenerationUnavailableError: when the log cannot be read
    """
    if spans is not None:
        return await spans.quiet_past(
            reader, marks, data_only=data_only, list_root=list_root, list_workers=list_workers
        )
    return await _quiet_past(reader, marks, data_only=data_only, list_root=list_root, list_workers=list_workers)


async def _quiet_past(
    reader: EpochLogNewest,
    marks: Mapping[str, tuple[str, int, int]],
    *,
    data_only: bool,
    list_root: Path | None,
    list_workers: ProcessWorkers | None,
) -> frozenset[str]:
    """:func:`quiet_past`'s one run over ``marks``."""
    quiet, _unwalked = await _quiet_and_unwalked(
        reader, marks, data_only=data_only, list_root=list_root, list_workers=list_workers
    )
    return quiet


async def _quiet_and_unwalked(
    reader: EpochLogNewest,
    marks: Mapping[str, tuple[str, int, int]],
    *,
    data_only: bool,
    list_root: Path | None,
    list_workers: ProcessWorkers | None,
    handed: int | None = None,
) -> tuple[frozenset[str], frozenset[str]]:
    """:func:`quiet_past`'s one run over ``marks``: the quiet tables, and those not quiet only because their walk
    would read more than :data:`_WALKED_SPAN` records (:func:`_walkable`), so was not run.

    :param handed: the records the caller's own walk of the span handed back (:func:`_found_the_newest`), which the
        second walk reads again; None when no walk came first
    :ptype handed: int | None
    """
    unwalked: frozenset[str] = frozenset()
    starts = {
        table: (split, found, upto)
        for table, (start, found, upto) in marks.items()
        if (split := split_generation_token(start))
    }
    quiet: set[str] = set()  # function-local
    # key: the tables' own keys in the log; the log's state, then each key's last record
    state, newest = await reader.newest_epochs(tuple(starts)) if starts else (None, {})
    if state is not None:
        front = state.held_from
        quiet = {
            table
            for table, ((incarnation, _), found, _upto) in starts.items()
            if state.incarnation == incarnation and newest.get(table, 0) <= found
        }
        held_none = [table for table in quiet if newest.get(table, 0) == 0]
        if held_none:
            # the log holds none of these tables: its front, read after, must not have passed each one's start
            later, _ = await reader.newest_epochs(())
            if later is not None and later.incarnation == state.incarnation:
                front = max(front, later.held_from)
            for table in held_none:
                incarnation, start = starts[table][0]
                if later is None or later.incarnation != incarnation or later.held_from > start + 1:
                    quiet.discard(table)
        written_after = {
            table: (starts[table][0], found, upto, newest[table])
            for table, ((incarnation, start), found, upto) in starts.items()
            if state.incarnation == incarnation
            and (
                found < upto < newest.get(table, 0)
                # data_only: a newest record between the two counts is walked to as well (cleanup's are walked past);
                # never where the front has passed the start: that walk cannot be complete, the list answers it
                or (data_only and found < newest.get(table, 0) <= upto and front <= start + 1)
            )
        }
        aged = [
            table
            for table, ((incarnation, start), _found, _upto) in starts.items()
            if table not in quiet
            and table not in written_after
            and state.incarnation == incarnation
            and front > start + 1
        ]
        # the tables answered by key (vouched quiet, or the list named a write between): never walked in the log
        answered: set[str] = set()  # function-local
        if data_only and (written_after or aged):
            answered = await _quiet_by_key(
                reader,
                {table: starts[table] for table in (*written_after, *aged)},
                list_root=list_root,
                list_workers=list_workers,
                vouched=quiet,
            )
        # WHY bounded (cobalt dev 2026-12-16): a full's check whose span no keyed answer vouched walked every record
        # of the table from the pin :945032 to the head :1050406, 105,374 records, ~64 MiB a pod over NATS; and the
        # list's own second walk (_found_the_newest) from an idle writer's reach the same night span. A span whose walk
        # may read more than _WALKED_SPAN records is not walked (late, never wrong: _quiet_by_key and LIST_NOT_REACHED
        # say what releases each)
        unasked = {table: span for table, span in written_after.items() if table not in answered}
        walked = {table: span for table, span in unasked.items() if _walkable(span, data_only, handed)}
        unwalked = frozenset(table for table in unasked if table not in walked)
        if walked and isinstance(reader, EpochChangeReader):
            quiet |= await _quiet_before_a_later_write(reader, walked, data_only=data_only)
    return frozenset(quiet), unwalked


def _walkable(span: tuple[tuple[str, int], int, int, int], data_only: bool, handed: int | None) -> bool:
    """whether the walk of a table's records from its start to its newest (:func:`_quiet_before_a_later_write`) reads
    at most :data:`_WALKED_SPAN` records, as far as what is known before it says.

    A walk reads at most one record a log sequence, so a span of at most :data:`_WALKED_SPAN` sequences from the start
    to the newest is walked. For the list's second walk (not ``data_only``, ``handed`` given) it is also walked when the
    records the first walk handed back (read again) and the sequences past the count read up to (each at most one
    record) are at most that: the span may be a night of other tables' records with a handful of the table's own (dev
    replay 2026-12-12: reach 704241, mark 704263, the table's next record 704269; on a busy night ~100k records of
    other tables lie between a reach and a mark), which the walk never reads.

    :param span: the table's start (incarnation, count), the count read, the count read up to, its newest record
    :ptype span: tuple[tuple[str, int], int, int, int]
    :param data_only: a full's check (:func:`quiet_past`), which no walk came before
    :ptype data_only: bool
    :param handed: the records the first walk handed back, or None
    :ptype handed: int | None
    :return: whether the walk is run
    :rtype: bool
    """
    (_incarnation, start), _found, upto, newest = span
    if newest - start <= _WALKED_SPAN:
        return True
    return not data_only and handed is not None and handed + (newest - upto) <= _WALKED_SPAN


#: the most records a quiet check's walk of a table's records reads (:func:`_walkable`): a full's check (``data_only``)
#: over at most this many log sequences from its start to the table's newest record when no keyed answer vouched for its
#: span (:func:`_quiet_by_key`), a longer span refused; the list's second walk (:func:`_found_the_newest`) likewise, or
#: when the first walk's records and the sequences past the mark are at most this, else a wait (``LIST_NOT_REACHED``).
#: A walk reads at most one record a sequence: 4,096 records are ~2.6 MiB at cobalt dev's 2026-12-16 average (~64 MiB
#: for 105,374 records, ~640 bytes each), about 4 ms judged (1 us a record, :data:`_INLINE_JUDGED`), where the night's
#: whole walk was 105,374. The span it is kept for, a table written again past the floor a few records after the
#: copy's mark (dev replay 2026-12-12: 704241 to 704269, 28 sequences), is far under it
_WALKED_SPAN: Final = 4096


async def _quiet_by_key(
    reader: EpochLogNewest,
    asked: Mapping[str, tuple[tuple[str, int], int, int]],
    *,
    list_root: Path | None,
    list_workers: ProcessWorkers | None,
    vouched: set[str],
) -> set[str]:
    """a full's quiet check (``data_only``) of the tables ``asked``, answered by key, never by a walk of the span:
    each table vouched quiet is added to ``vouched`` (the caller's function-local set). Answers the tables answered:
    vouched, or the durable list named a write or a reset in the span (refused, never walked).

    In turn, the second only for the tables the first did not vouch:

    1. the log's newest data record of each table (:class:`~threetears.core.collections.epoch_change.EpochLogNewestData`,
       the reader's own keyed read: the log's state, then the last record of each of the table's keys, its newest
       record that is not quiet-time cleanup's read off it): quiet when the log is of the start's incarnation, its front
       has not passed the count read (``held_from <= found + 1``) and that newest data record is at or before it.
       WHY it proves the span: records leave the log only from its front, or by a reset's rollup, which leaves the
       reset (a write) as its key's newest; so with the front at or before ``found + 1`` every key holding a record past
       ``found`` is read at its true last record, which names its key's newest data record (a cleanup record of a hub
       built before the field is read as data itself: it refuses, never vouches wrongly). It is the read a copy's data
       mark is made by (``GenerationMarks.saw_newest``), so a caught-up copy's pin is where this vouches. On cobalt dev
       2026-12-16 11:35Z (the log still holding the pin :945032) it answers the span of ~100k cleanup records with one
       read a key, where the walk pulled every one of them.
    2. the durable list (:func:`_quiet_in_the_list`), as before: the span the log has aged past.

    What neither answers the caller walks only within :data:`_WALKED_SPAN`, else refuses; ``cut_updates.check_full``
    then asks the writer's data mark in the current full (``volume_fulls.full_data_marks``: a span the log aged past and
    no list covers). What releases each refusal, with nothing rebuilt (late, never wrong):

    - the log holding the start, a newest data record past the count read: a write the copy has not read yet (or a
      pre-field cleanup record, which the copy reads as data too). The copy reads it by the same keyed read and its pin
      moves to it: past the floor, the full is not below its set; at or before it, rule 1 vouches the span;
    - the log aged past the start, the list unable to cover the span (never listed, begun again after the pin, thinned,
      a gap, unreadable): the writer's quiet move of the table publishes its full at the head with its data mark, which
      ``check_full`` reads; and the table's next write moves the copy's pin past the floor.

    Reads, by key, nothing that grows with the span: one ``newest_data_epochs`` of the tables (one read a key); only
    for the tables it did not vouch, the list as before (``ceil(R / 128) + 1`` blocks, in a worker).

    :param reader: the epoch log
    :ptype reader: EpochLogNewest
    :param asked: per table, its start (incarnation, count), the count read, and the count read up to
    :ptype asked: Mapping[str, tuple[tuple[str, int], int, int]]
    :param list_root: the delta files' root, which holds the lists; None reads no list
    :ptype list_root: Path | None
    :param list_workers: the process workers the lists' blocks are read in; None reads no list
    :ptype list_workers: ProcessWorkers | None
    :param vouched: the caller's quiet tables, added to
    :ptype vouched: set[str]
    :return: the tables answered
    :rtype: set[str]
    :raises GenerationUnavailableError: when the log cannot be read
    """
    keyed: set[str] = set()  # function-local: the tables vouched quiet here
    if isinstance(reader, EpochLogNewestData):
        # key: the tables' own keys in the log; the log's state, then each key's last record
        state, data = await reader.newest_data_epochs(tuple(asked))
        if state is not None:
            keyed = {
                table
                for table, ((incarnation, _start), found, _upto) in asked.items()
                if state.incarnation == incarnation and state.held_from <= found + 1 and data.get(table, 0) <= found
            }
    rest = {table: span for table, span in asked.items() if table not in keyed}
    covered: set[str] = set()  # function-local: the tables the list answered, a write or a reset in the span included
    if rest and list_root is not None and list_workers is not None and isinstance(reader, EpochChangeReader):
        # WHY the list, by key (cobalt dev 2026-12-16 11:35Z): a full's check walked the log record by record from the
        # pin :945032 to the head ~:1050406, ~100k quiet-time cleanup records, ~64 MiB a pod, and NATS cut both pods
        # off as slow consumers: the move hung. The list holds the same records' facts in blocks of 128, read in a
        # worker by (table, incarnation) from the pin's place; the log only for its tail past the list's end
        listed, covered = await _quiet_in_the_list(reader, list_root, list_workers, rest)
        keyed |= listed
    vouched |= keyed
    return keyed | covered


async def _quiet_in_the_list(
    reader: EpochChangeReader,
    root: Path,
    workers: ProcessWorkers,
    asked: Mapping[str, tuple[tuple[str, int], int, int]],
) -> tuple[set[str], set[str]]:
    """the tables of ``asked`` whose durable list, read from the count already read up to the count read up to
    (:func:`delta_list_past`), answers the span: those it covers, and of them those it vouches quiet (it names no record
    in the span that is not quiet-time cleanup's, and the walk of the log's tail past it met no reset of any database:
    rule 3 of :func:`_quiet_before_a_later_write`). A list that cannot cover the span (no list, begun again after the
    start, thinned, a gap, the log letting go of the tail past the list's reach) or cannot be read answers nothing: the
    caller walks the log only within :data:`_WALKED_SPAN` sequences of the start, else keeps its refusal.

    WHY first (cobalt dev 2026-12-16): the pins :945032 lay before the log's front, so no walk could vouch for the
    cleanup records between them and the set positions :1050283; and where the log still held them (11:35Z), its
    walk read ~100k records, ~64 MiB a pod, over NATS, and both pods were cut off as slow consumers. The list holds every
    record as long as the files, each entry saying whether it is cleanup's (the writer reads it the same way for its own
    aged log, ``DeltaFolds._list_past``).

    Reads, by key (table, incarnation), one :func:`delta_list_past` a table, gathered: the start's place by halving, the
    blocks forward from it to the count read up to (``ceil(R / 128) + 1`` for R entries: ~100k entries ~790 blocks), in
    a worker that hands back only the summary; only where the list ends before that count, one walk of the table's own
    records from where it ends (the writer's lag, a list round's records), never from the start.

    :param reader: the epoch log
    :ptype reader: EpochChangeReader
    :param root: the delta files' root
    :ptype root: Path
    :param workers: the process workers the blocks are read in
    :ptype workers: ProcessWorkers
    :param asked: per table, its start (incarnation, count), the count read, and the count read up to
    :ptype asked: Mapping[str, tuple[tuple[str, int], int, int]]
    :return: (the tables the list vouches quiet, the tables it answered: vouched, or a write or a reset in the span)
    :rtype: tuple[set[str], set[str]]
    :raises GenerationUnavailableError: when the log cannot be read
    """
    names = tuple(asked)
    pasts = await asyncio.gather(
        *(
            _list_past_or_unsure(reader, root, workers, table, f"{incarnation}:{found}", f"{incarnation}:{upto}")
            for table, ((incarnation, _start), found, upto) in asked.items()
        )
    )
    answered = {table for table, past in zip(names, pasts, strict=True) if past.complete}
    vouched = {
        table
        for table, past in zip(names, pasts, strict=True)
        if past.complete and past.written is None and not past.tail_resets
    }
    return vouched, answered


async def _list_past_or_unsure(
    reader: EpochChangeReader, root: Path, workers: ProcessWorkers, table: str, floor: str, upto: str
) -> DeltaListPast:
    """:func:`delta_list_past`, a list that disagrees with itself (``DeltaListMismatchError``) or cannot be read from
    the volume (``OSError``) answered not complete: refusing is never wrong, and the caller's refusal is said loudly
    there (``check_full``'s WARNING and its refused-fulls count)."""
    try:
        return await delta_list_past(reader, root, table, floor, upto, workers=workers)
    except DeltaListMismatchError, OSError:
        return DeltaListPast(complete=False, reason="list_unreadable")


async def _quiet_before_a_later_write(
    reader: EpochChangeReader,
    written: Mapping[str, tuple[tuple[str, int], int, int, int]],
    *,
    data_only: bool = False,
) -> set[str]:
    """the tables of ``written`` (each written again past the count its reader reads up to) whose own records, walked
    from the reader's start to the table's newest record, hold none between the count read and the count read up to.

    WHY (cobalt dev replay 2026-12-12: 208 cuts refused in one move). A copy moved two quiet LSF tables' marks to the
    log's head (704263, another table's record); before its cut reads ran, a new load wrote them again (704269). The
    cut read walks from the writer's reach (704241) to the mark, finds nothing of the table, and the newest record
    (704269) is past the mark, so the 12-10 rule could not tell a write after the mark from a record lost before it,
    and answered ``list_behind_log``, final, though nothing was lost. Moves take minutes on a busy night, so this
    recurs. The table's own newest record is a walk target the log vouches for: walked to, the walk is complete only
    when every key's records link back to the start (each record names its key's previous one, so a record lost
    between is named by the next of its key) and it reaches that newest record.

    A table is quiet only when all hold:

    1. the walk is complete (the chain intact, the newest reached);
    2. it found no record of the table after the count read and at or before the count read up to (with ``data_only``,
       none that is not quiet-time cleanup's own delete: :func:`quiet_past`);
    3. it met no reset, of any database (``EpochWalk.resets``, and a reset among its records): a reset's rollup is the
       one way a record within the log's age leaves it with no later record of its key naming it;
    4. read after the walk, the log is the same incarnation, its front has not passed the start (nothing of the walk
       aged out under it), and the table's newest record is still the one walked to (a reset appended after the first
       read, past the walk's end, rolled up nothing the walk then trusted).

    Anything else is not quiet: the reader's answer stays ``list_behind_log``, final (refusing is never wrong).

    Cost, only on this refusing path, by key: one walk of the table's own records since the start (the reader's pin
    or the writer's reach: tonight 704241 to 704269, a handful of records), never another table's; one more
    ``newest_epochs`` of the walked tables (the log's state, then one read a key). The records are judged off the
    event loop from :data:`_INLINE_JUDGED` on (:func:`_judged_walks`): a full's check after a long quiet stretch walks
    one record a cleanup since its pin (about 100k on cobalt dev 2026-12-16).

    :param reader: the epoch log, which walks a table's records and reads their newest
    :ptype reader: EpochChangeReader
    :param written: per table, its start (incarnation, count), the count read, the count read up to, and its newest
    :ptype written: Mapping[str, tuple[tuple[str, int], int, int, int]]
    :param data_only: cleanup's own deletes between the two counts are not writes (:func:`quiet_past`)
    :ptype data_only: bool
    :return: the tables vouched quiet
    :rtype: set[str]
    :raises GenerationUnavailableError: when the log cannot be read
    """
    names = tuple(written)
    spans = tuple((found, upto) for _start, found, upto, _newest in written.values())
    # key: each table's own keys in the log, from its start to its own newest record. Held in a one-item list the judge
    # takes the walks from, so its thread holds their only reference and lets their records go there (_judged_walks)
    held = [
        list(
            await asyncio.gather(
                *(
                    reader.changes_after(table, f"{incarnation}:{start}", f"{incarnation}:{newest}")
                    for table, ((incarnation, start), _found, _upto, newest) in written.items()
                )
            )
        )
    ]
    # WHY off the loop (cobalt dev 2026-12-16, after a cold start: 72 loop stalls in 2 minutes, 04:33:58-04:35:59Z,
    # 4.9 s in all, up to 106 ms each, in this judging): each claimed cut's full check walked the table's records from
    # its pin (:945032) to the head (:1050406), about 100k records nearly all quiet-time cleanup's, and judged each on
    # the loop. A walk of :data:`_INLINE_JUDGED` records or more is judged on a thread taking turns with the loop
    if sum(len(walk.changes) for walk in held[0]) < _INLINE_JUDGED:
        walked = _judged_walks(names, spans, held, data_only, None)
    else:
        walked = await asyncio.to_thread(_judged_walks, names, spans, held, data_only, asyncio.get_running_loop())
    quiet: set[str] = set()  # function-local
    if walked and isinstance(reader, EpochLogNewest):
        # key: the walked tables' own keys; the log's state, then each key's last record, read after the walks
        after, newest = await reader.newest_epochs(tuple(walked))
        quiet = {
            table
            for table in walked
            if after is not None
            and after.incarnation == written[table][0][0]
            and after.held_from <= written[table][0][1] + 1
            and newest.get(table, 0) == written[table][3]
        }
    return quiet


#: below this many records in all, a :func:`_quiet_before_a_later_write`'s walks are judged on the event loop, from it
#: on on a thread taking turns with it (:func:`_judged_walks`), as :data:`_INLINE_ENTRIES` bounds the list's entries.
#: Measured 2026-12-16 on the test pool (brooks-nas): 105,374 cleanup records judged on the loop held it 108.6 ms, about
#: 1 us a record, against a thread's round trip of 24-26 us (:data:`_INLINE_ENTRIES`); 512 records are about 0.5 ms,
#: :data:`threetears.core.loop_turns._HOLD_SECONDS`
_INLINE_JUDGED: Final = 512


def _vouched(walk: EpochWalk, found: int, upto: int, data_only: bool, turns: LoopTurns | None) -> bool:
    """whether ``walk`` vouches that its table holds no record after ``found`` and at or before ``upto``: rules 1-3 of
    :func:`_quiet_before_a_later_write` (rule 4 is read after, on the loop). Taking ``turns`` every
    :data:`~threetears.core.loop_turns.STEP_ITEMS` records on a thread; None on the loop itself.

    :param walk: the table's walk from its start to its newest record
    :ptype walk: EpochWalk
    :param found: the count already read
    :ptype found: int
    :param upto: the count read up to
    :ptype upto: int
    :param data_only: cleanup's own deletes between the two counts are not writes
    :ptype data_only: bool
    :param turns: the thread's turns with the caller's loop; None on the loop
    :ptype turns: LoopTurns | None
    :return: whether the walk vouches
    :rtype: bool
    """
    if not walk.complete or walk.resets:
        return False
    changes = walk.changes
    # two passes, as the judging always made them: a reset anywhere in the walk refuses before any token is read
    for index, change in enumerate(changes):
        if turns is not None and index % STEP_ITEMS == 0:
            turns.take()
        if change.whole_table and change.reason == RESET_REASON:
            return False
    for index, change in enumerate(changes):
        if turns is not None and index % STEP_ITEMS == 0:
            turns.take()
        if found < _seq(change.token) <= upto and not (data_only and change.cleanup):
            return False
    return True


def _judged_walks(
    names: tuple[str, ...],
    spans: tuple[tuple[int, int], ...],
    held: list[list[EpochWalk]],
    data_only: bool,
    loop: asyncio.AbstractEventLoop | None,
) -> list[str]:
    """the tables of ``names`` whose walk vouches for its span (:func:`_vouched`): on a thread taking turns with
    ``loop``, or on the loop itself with ``loop`` None.

    On a thread the walks are taken out of ``held`` (the caller keeps no other reference to them) and their records let
    go here, a slice at a time with the loop's turns between (:func:`~threetears.core.loop_turns.emptied_in_turns`):
    about 100k records of one walk (cobalt dev 2026-12-16) dropped by their last reference on the loop would be freed
    there in one stretch.

    :param names: each walk's table, in order
    :ptype names: tuple[str, ...]
    :param spans: each table's count already read and count read up to, in order
    :ptype spans: tuple[tuple[int, int], ...]
    :param held: one item, the walks in ``names``' order; emptied
    :ptype held: list[list[EpochWalk]]
    :param data_only: cleanup's own deletes between the two counts are not writes
    :ptype data_only: bool
    :param loop: the caller's event loop, handed the turns; None when run on it
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the tables vouched for, in order
    :rtype: list[str]
    """
    walks = held.pop()
    turns = LoopTurns(loop) if loop is not None else None
    walked = [
        table
        for table, (found, upto), walk in zip(names, spans, walks, strict=True)
        if _vouched(walk, found, upto, data_only, turns)
    ]
    if turns is not None:
        while walks:
            records = list(walks.pop().changes)
            # the walk and its tuple are gone; what held the records is this list alone, emptied in slices
            emptied_in_turns([records], turns)
    return walked


@dataclass(frozen=True, slots=True)
class _Asked:
    """one table's span asked of :class:`QuietSpans`, and the run of :func:`quiet_past` that answers it."""

    table: str
    start: str
    found: int
    upto: int
    data_only: bool
    lists: bool
    answer: asyncio.Task[frozenset[str]]

    def same(self, table: str, start: str, found: int, upto: int, data_only: bool, lists: bool) -> bool:
        """whether this is the same question."""
        return (table, start, found, upto, data_only, lists) == (
            self.table,
            self.start,
            self.found,
            self.upto,
            self.data_only,
            self.lists,
        )


class QuietSpans:
    """one move's answers of :func:`quiet_past`, by table and span: a span asked again (the same table, start, count
    read and count read up to) is answered from the first run's verdict, never walked again. The caller makes one a
    move and hands it to every full's check of the move (``cut_updates.check_full(spans=)``); it holds nothing past the
    move. Use from the serving loop; its state is replaced whole, never changed in place.

    WHY (cobalt dev 2026-12-16, after a cold start: 72 loop stalls in 2 minutes, 4.9 s in all): every claimed cut's
    full check of one move asked the same span of the same table (its set's position :1050406 past the move's pin
    :945032, about 100k cleanup records between), and each walked the log and judged every record for itself. A move's
    cuts share its pin, and a set's cuts its position, so one walk answers them all.

    A run that fails (the log unreadable) or is cancelled answers nothing kept: its askers are raised what it raised,
    and the next asker runs again. Concurrent askers of a span in flight await the one run (never a second walk); an
    asker cancelled leaves the run going for the others.

    It holds the move's read of the writer's data marks in the current full the same way (:meth:`full_data_marks`):
    one read a move, shared by every refused check of it.

    :ivar runs: the runs of :func:`quiet_past` made
    :ivar shared: the tables answered from a run already made or in flight
    :ivar marks_read: the reads of the current full's data marks made (:meth:`full_data_marks`)
    """

    __slots__ = ("_asked", "_marks", "marks_read", "runs", "shared")

    def __init__(self) -> None:
        self._asked: tuple[_Asked, ...] = ()
        # the move's read of the current full's data marks: (the root, its run), replaced whole
        self._marks: tuple[str, asyncio.Task[Mapping[str, tuple[str | None, str | None]]]] | None = None
        self.runs = 0
        self.shared = 0
        self.marks_read = 0

    async def full_data_marks(
        self, root: str, read: Callable[[], Coroutine[Any, Any, Mapping[str, tuple[str | None, str | None]]]]
    ) -> Mapping[str, tuple[str | None, str | None]]:
        """every table's floor and data mark in the current full under ``root``, read once a move: ``read`` runs for
        the first asker, and every later or concurrent asker of the move awaits that run (``cut_updates.check_full``'s
        fallback, ``_past_the_data_marks``). A run that fails or is cancelled keeps nothing: its askers are raised what
        it raised, and the next asker reads again.

        WHY (2026-12-16, the review of the quiet-check fallback): each refused cut's check read and decoded the current
        manifest in a worker on its own, so a move stranded on a span nothing else answers paid one manifest decode a
        refused cut (306 refused cuts of demographic_analysis and race_detail a minute on cobalt dev that day). The
        move's cuts ask the same manifest, and a fact it states (a table's newest data record at or before a floor)
        stays true, so one read answers the move; the next move reads the manifest as it then is.

        :param root: the delta files' root the manifest is read under
        :ptype root: str
        :param read: makes the read (the manifest decoded in a worker), every table's pair as a read-only mapping
        :ptype read: Callable[[], Coroutine[Any, Any, Mapping[str, tuple[str | None, str | None]]]]
        :return: per table of the full, its floor and data mark
        :rtype: Mapping[str, tuple[str | None, str | None]]
        """
        held = self._marks
        if held is None or held[0] != root:
            run = asyncio.ensure_future(read())
            held = (root, run)
            self._marks = held
            self.marks_read += 1
            run.add_done_callback(self._marks_settled)
        # shielded: an asker cancelled leaves the read going for the move's other askers
        return await asyncio.shield(held[1])

    def _marks_settled(self, answer: asyncio.Task[Mapping[str, tuple[str | None, str | None]]]) -> None:
        """the data marks' read ended: one that failed or was cancelled is let go, read again by the next asker."""
        held = self._marks
        if (answer.cancelled() or answer.exception() is not None) and held is not None and held[1] is answer:
            self._marks = None

    def _found(self, table: str, start: str, found: int, upto: int, data_only: bool, lists: bool) -> _Asked | None:
        """the same question asked in this move; None for none (a few a move: a table a report set)."""
        return next((asked for asked in self._asked if asked.same(table, start, found, upto, data_only, lists)), None)

    def _settled(self, answer: asyncio.Task[frozenset[str]]) -> None:
        """a run ended: one that failed or was cancelled is let go, its questions asked again by the next asker."""
        if answer.cancelled() or answer.exception() is not None:
            self._asked = tuple(asked for asked in self._asked if asked.answer is not answer)

    async def quiet_past(
        self,
        reader: EpochLogNewest,
        marks: Mapping[str, tuple[str, int, int]],
        *,
        data_only: bool = False,
        list_root: Path | None = None,
        list_workers: ProcessWorkers | None = None,
    ) -> frozenset[str]:
        """:func:`quiet_past` of ``marks``, each table's span answered from this move's run that asked it first; the
        tables none asked yet in one run of their own.

        :param reader: the epoch log
        :ptype reader: EpochLogNewest
        :param marks: per table, its reading's start token, the count already read, and the count it reads up to
        :ptype marks: Mapping[str, tuple[str, int, int]]
        :param data_only: as :func:`quiet_past`
        :ptype data_only: bool
        :param list_root: as :func:`quiet_past`
        :ptype list_root: Path | None
        :param list_workers: as :func:`quiet_past`
        :ptype list_workers: ProcessWorkers | None
        :return: the tables nothing of which the log can hold between their count read and their count read up to
        :rtype: frozenset[str]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        lists = list_root is not None and list_workers is not None
        # function-local: each table's run, found or made here
        answers: dict[str, asyncio.Task[frozenset[str]]] = {}
        unasked: dict[str, tuple[str, int, int]] = {}
        for table, (start, found, upto) in marks.items():
            asked = self._found(table, start, found, upto, data_only, lists)
            if asked is None:
                unasked[table] = (start, found, upto)
            else:
                answers[table] = asked.answer
        self.shared += len(answers)
        if unasked:
            run = asyncio.ensure_future(
                _quiet_past(reader, unasked, data_only=data_only, list_root=list_root, list_workers=list_workers)
            )
            run.add_done_callback(self._settled)
            self._asked = (
                *self._asked,
                *(_Asked(table, *span, data_only, lists, run) for table, span in unasked.items()),
            )
            self.runs += 1
            answers.update(dict.fromkeys(unasked, run))
        quiet: set[str] = set()  # function-local
        for table, answer in answers.items():
            # shielded: an asker cancelled leaves the run going for the move's other askers
            if table in await asyncio.shield(answer):
                quiet.add(table)
        return frozenset(quiet)


def _walk_detail(walk: EpochWalk, start: str, list_end: str, reach: str | None, upto: str) -> str:
    """a walk the log left incomplete, as text for the reader's log line (:attr:`DeltaListRange.detail`): its own
    reason, where it started, the list's end, the writer's reach the read trusted, and where it was asked to reach."""
    waits = (
        f"; the table was written again past {upto} and vouching the span would walk more than {_WALKED_SPAN:,} "
        "records: it waits for the writer's next list round"
        if walk.reason == LIST_NOT_REACHED
        else ""
    )
    return (
        f"the log's walk answered {walk.reason}: from {start} (the list ends at {list_end}; the writer's reach "
        f"{'trusted: ' + reach if reach is not None else 'not recorded or not trusted'}) to {upto}; first missing "
        f"{walk.first_missing}{waits}"
    )


def _floor_job(root: str, table: str, incarnation: str) -> int:
    """the list's oldest kept block (``floor.json``; 0 when never thinned). Blocking."""
    return _floor(_list_dir(Path(root), table, incarnation))


@dataclass(frozen=True, slots=True)
class DeltaListEntry:
    """one record's entry in a table's list, as :func:`delta_list_entry_at` finds it (module docstring, "An entry").

    :ivar position: its list position
    :ivar token: the record's epoch
    :ivar file: the delta file it names, or None
    :ivar unconfirmed: it names its file unconfirmed (a failed load request's)
    :ivar intent: it is a load's intent record
    :ivar whole_table: its reach is the whole table (a load's or a clear's prefixes, a reset)
    :ivar reset: it is a reset
    :ivar keys_unknown: its commit was too big to list its keys
    :ivar cleanup: it is quiet-time cleanup's own delete
    :ivar s_min: its commit's lowest row epoch, or None
    :ivar s_max: its commit's highest row epoch, or None (a writer built before the field)
    :ivar owed: the kind of the file its table's owner owes (``EpochChange.delta_file_owed``), or None
    """

    position: int
    token: str
    file: str | None
    unconfirmed: bool
    intent: bool
    whole_table: bool
    reset: bool
    keys_unknown: bool
    cleanup: bool
    s_min: int | None
    s_max: int | None
    owed: str | None = None


def _entry_job(root: str, table: str, incarnation: str, seq: int) -> tuple[str, _Entry | None]:
    """the table's entry whose token is ``{incarnation}:{seq}``, found by name: the newest block by doubling and
    halving on block numbers (:func:`delta_list_head_job`), the block holding the last record at or before ``seq`` by
    halving on blocks (:func:`_search_job`), then that one block. Blocking: the worker's job.

    :param root: the delta files' root
    :ptype root: str
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param seq: the record's sequence
    :ptype seq: int
    :return: (status, the entry or None). Status ``ok``, ``no_list``, ``before_list``, ``thinned``, ``list_gap``,
        ``not_listed_yet`` (past the list's newest entry: the writer's fold has not listed it) or ``no_record`` (the
        list holds every record of the table there, and none is at ``seq``)
    :rtype: tuple[str, tuple | None]
    """
    base = Path(root)
    head = delta_list_head_job(root, table, incarnation)
    if head is None:
        return "no_list", None
    head_position, head_token, starts_after, head_block = head
    if starts_after is not None and seq <= _seq(starts_after):
        return "before_list", None
    if head_position == 0 or seq > _seq(head_token):
        return "not_listed_yet", None
    floor = _floor(_list_dir(base, table, incarnation))
    status, position, _ = _search_job(root, table, incarnation, seq, floor, head_block)
    if status != "ok":
        return status, None
    if position < max(floor * _BLOCK, 1):
        return "thinned", None
    block = position // _BLOCK
    held = _read_block(_block_path(base, table, incarnation, block), block)
    if held is None:
        return "thinned", None
    entry = held[0][position - _block_first(block)]
    if entry[11] is not None:
        # a gap entry ends at its token: the records in (gap_after, token] are not known, this one among them
        return "list_gap", None
    if _seq(entry[1]) != seq:
        return "no_record", None
    return "ok", entry


async def delta_list_entry_at(root: Path, table: str, token: str, *, workers: ProcessWorkers) -> DeltaListEntry | str:
    """the table's list entry of the record at ``token``, whatever its age: read from the list alone, never the log.
    For the writer rebuilding a lost delta file whose record has left the log (``delta_recreate``, plan T9).

    Cost, by name, never a listing: about ``2 * log2(blocks)`` existence checks for the newest block, ``log2(blocks)``
    block reads to find the block holding the token, and that block (each at most 128 entries, about 30 KB), in a
    worker process. For 1,000,000 records (7,813 blocks): about 26 existence checks and 14 block reads.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param token: the record's epoch, ``{incarnation}:{N}``
    :ptype token: str
    :param workers: the worker processes the blocks are read in
    :ptype workers: ProcessWorkers
    :return: the entry; or why there is none: ``no_list``, ``before_list``, ``thinned``, ``list_gap``,
        ``not_listed_yet``, ``no_record`` (:func:`_entry_job`), ``not_a_token``
    :rtype: DeltaListEntry | str
    :raises DeltaListMismatchError: when the list's blocks are not in order
    """
    parsed = split_generation_token(token)
    if parsed is None:
        return "not_a_token"
    incarnation, seq = parsed
    status, entry = await workers.run(_entry_job, str(root), table, incarnation, seq)
    if status != "ok" or entry is None:
        return str(status)
    return DeltaListEntry(
        position=int(entry[0]),
        token=str(entry[1]),
        file=entry[2],
        unconfirmed=bool(entry[3]),
        intent=bool(entry[4]),
        whole_table=bool(entry[5]),
        reset=bool(entry[6]),
        keys_unknown=bool(entry[7]),
        cleanup=bool(entry[8]),
        s_min=entry[9],
        s_max=entry[10],
        owed=entry[len(_FIELDS) + 1] if len(entry) > len(_FIELDS) + 1 else None,
    )


#: one record's facts for a range: (position, token, file, unconfirmed, intent, whole_table, reset, keys_unknown,
#: cleanup, keys_only, owed)
_Fact = tuple[
    int, str, "str | None", bool, bool, bool, bool, bool, bool, bool, "str | None", "int | None", "int | None"
]


def _fact(entry: Sequence[Any]) -> _Fact:
    """an entry's facts for a range (:data:`_Fact`): its first nine, then whether its file is keys-only, its owed kind,
    and its ``s_min`` and ``s_max`` (2026-12-05: a copy's as-it-is check orders whole files by them)."""
    owed = entry[len(_FIELDS) + 1] if len(entry) > len(_FIELDS) + 1 else None
    return (*entry[:9], len(entry) > len(_FIELDS) and bool(entry[len(_FIELDS)]), owed, entry[9], entry[10])


def _records(facts: Sequence[_Fact]) -> tuple[DeltaFileRecord, ...]:
    """the range's typed records, an intent superseded within the range marked so: the rule of
    :func:`~threetears.core.collections.epoch_change.superseded_intents`, over the same records."""
    last: dict[str, int] = {}  # function-local: each file's last index in the range
    for index, fact in enumerate(facts):
        if fact[2] is not None:
            last[fact[2]] = index
    return tuple(
        DeltaFileRecord(
            token=fact[1],
            file=fact[2],
            confirmed=not fact[3],
            superseded=fact[4] and fact[2] is not None and last.get(fact[2], index) > index,
            whole_table=fact[5],
            reset=fact[6],
            keys_unknown=fact[7],
            cleanup=fact[8],
            position=fact[0],
            keys_only=fact[9],
            owed=fact[10],
            s_min=fact[11],
            s_max=fact[12],
        )
        for index, fact in enumerate(facts)
    )


def _incomplete(
    table: str,
    after: DeltaListPosition,
    upto: str,
    reason: str,
    opened: int,
    missing: str | None = None,
    listed: Sequence[_Fact] = (),
    costs: tuple[JobCost, ...] = (),
    detail: str | None = None,
) -> DeltaListRange:
    span = DeltaFileRange(
        table=table,
        after=after.token,
        upto=upto,
        outcome="incomplete",
        reason=reason,
        first_missing=missing or after.token,
    )
    return DeltaListRange(
        span=span,
        reached=None,
        blocks_read=opened,
        held=_held(table, after, missing, listed),
        costs=costs,
        detail=detail,
    )


def _held(table: str, after: DeltaListPosition, missing: str | None, listed: Sequence[_Fact]) -> DeltaListRange | None:
    """the part of a range before its stop (:attr:`DeltaListRange.held`): the records read before ``missing``, through
    the token before it, complete. Why: a caller that passes a wait takes the keys up to the stop and reads on from
    there next pass; dropping them made it read the same blocks again for them (two opens of each block per wait).

    :param table: the table
    :ptype table: str
    :param after: the reader's position
    :ptype after: DeltaListPosition
    :param missing: the oldest epoch known or suspected missing, the stop; None when the reason names none
    :ptype missing: str | None
    :param listed: the facts read before the stop, in list order (the list's entries, then the log's records numbered on)
    :ptype listed: Sequence[_Fact]
    :return: the part before the stop; None when nothing stands between the reader's position and the stop
    :rtype: DeltaListRange | None
    """
    low = split_generation_token(after.token)
    stop = split_generation_token(missing) if missing is not None else None
    if low is None or stop is None or stop[0] != low[0] or stop[1] - 1 <= low[1]:
        return None
    through = f"{stop[0]}:{stop[1] - 1}"
    kept = [fact for fact in listed if _seq(fact[1]) < stop[1]]
    span = DeltaFileRange(table=table, after=after.token, upto=through, outcome="complete", records=_records(kept))
    position = kept[-1][0] if kept else after.position
    return DeltaListRange(span=span, reached=DeltaListPosition(token=through, position=position), blocks_read=0)


async def _bridged(
    reader: EpochChangeReader, table: str, after: DeltaListPosition, upto: str, lost: tuple[str, int], restored: str
) -> DeltaListPosition | DeltaListRange:
    """a reader's position under a lost log, carried onto the log restored from it (module docstring, "Across a
    restore"): just before the new list's first entry, ``{restored}:0`` at position 0, when the restored log's label
    vouches for the reader's mark (it continues the reader's incarnation, and ``covered_from`` is at or before its
    sequence). A wait (:data:`~threetears.core.collections.epoch_change.LOG_RESTORING`) while it is still being restored
    from the reader's; else ``incarnation``, final. One read of the log's state, no record and no list block.

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param table: the table
    :ptype table: str
    :param after: the reader's position, under the lost log
    :ptype after: DeltaListPosition
    :param upto: the reader's copy position, under the restored log
    :ptype upto: str
    :param lost: the reader's token, parsed: (incarnation, sequence)
    :ptype lost: tuple[str, int]
    :param restored: ``upto``'s incarnation
    :ptype restored: str
    :return: the carried position, or the range's answer when there is none
    :rtype: DeltaListPosition | DeltaListRange
    :raises GenerationUnavailableError: when the log cannot be read
    """
    lineage = await reader.continues(restored) if isinstance(reader, EpochLogExtent) else None
    if isinstance(lineage, LogRestoring) and lineage.lost == lost[0]:
        return _incomplete(table, after, upto, LOG_RESTORING, 0)
    if not isinstance(lineage, tuple) or lineage[0] != lost[0] or lineage[1] is None or lost[1] < lineage[1]:
        # another log's restore, one whose notes vouch for none of the lost log, or a mark older than they reach: an
        # epoch the reader missed may be one no restored record names
        return _incomplete(table, after, upto, "incarnation", 0)
    return DeltaListPosition(token=f"{restored}:0", position=0)


def _before(changes: Sequence[EpochChange], missing: str | None) -> tuple[EpochChange, ...]:
    """the walk's records before its first missing epoch (an incomplete walk may hold records past it): none when it
    names none."""
    stop = split_generation_token(missing) if missing is not None else None
    if stop is None:
        return ()
    found: list[EpochChange] = []
    for change in changes:
        if _seq(change.token) >= stop[1]:
            break
        found.append(change)
    return tuple(found)


async def _range_at(
    reader: EpochChangeReader, root: Path, table: str, after: DeltaListPosition, upto: str, workers: ProcessWorkers
) -> DeltaListRange:
    """one table's range (:func:`delta_file_ranges_at`); an error raised by its worker job, or after it (the log's
    walk), carries the job's cost (``process_workers.job_costs``)."""
    ran: list[JobCost] = []
    try:
        return await _range_read(reader, root, table, after, upto, workers, ran)
    except Exception as error:
        with_job_costs(error, ran)
        raise


async def _range_read(
    reader: EpochChangeReader,
    root: Path,
    table: str,
    after: DeltaListPosition,
    upto: str,
    workers: ProcessWorkers,
    ran: list[JobCost],
) -> DeltaListRange:
    """:func:`_range_at`, its worker job's cost added to ``ran`` as the job ends (:func:`_costed`)."""
    low, high = split_generation_token(after.token), split_generation_token(upto)
    if low is None or high is None:
        return _incomplete(table, after, upto, "incarnation", 0)
    bridged = False
    if low[0] != high[0]:
        carried = await _bridged(reader, table, after, upto, low, high[0])
        if isinstance(carried, DeltaListRange):
            return carried
        after, low, bridged = carried, (high[0], 0), True
    if low[1] >= high[1]:
        span = DeltaFileRange(table=table, after=after.token, upto=upto, outcome="complete")
        return DeltaListRange(span=span, reached=after, blocks_read=0)
    read = await _costed(workers, ran, _read_list_job, str(root), table, low[0], after.token, after.position, upto)
    status, entries, opened, ended, gap_after, reached = read
    costs = tuple(ran)
    if bridged and status in ("no_list", LIST_NOT_STARTED):
        # the writer has not started the restored log's list yet: what it has not reached comes from the log, by key,
        # from the restored log's start, exactly as for any list not reached yet
        status, ended = "ok", True
    facts: list[_Fact] = [_fact(entry) for entry in entries]
    if status == "list_gap":
        missing = f"{low[0]}:{_seq(gap_after) + 1}" if gap_after is not None else None
        return _incomplete(table, after, upto, "list_gap", opened, missing, facts, costs)
    if status != "ok":
        return _incomplete(table, after, upto, status, opened, costs=costs)
    position = entries[-1][0] if entries else after.position
    if ended:
        list_end = entries[-1][1] if entries else after.token
        start = list_end
        if reached is not None and _seq(reached) > _seq(start):
            # the writer's walk vouched the list holds every record of the table through ``reached`` (module
            # docstring, "How far the walk reached"): no record lies between the list's end and it, so the log is
            # walked only after it (a quiet table's walk from its old last entry was aged_out: list_behind_log)
            start = reached
        if _seq(start) < high[1]:
            # the copy's position may be a quiet mark, another table's record: judged against the table's own newest
            # record (module docstring, "A quiet table marked past the reach")
            walk = await _table_walk(reader, table, start, upto)
            if not walk.complete:
                reason = _walk_reason(walk.reason)
                # the list's entries read, then the log's records it holds before the stop, numbered on: the part
                # before the stop a caller passing a wait takes (DeltaListRange.held), never read again for it
                for change in _before(walk.changes, walk.first_missing):
                    position += 1
                    facts.append(_fact(_delta_list_entry(position, change)))
                detail = _walk_detail(walk, start, list_end, reached, upto)
                return _incomplete(table, after, upto, reason, opened, walk.first_missing, facts, costs, detail)
            for change in walk.changes:
                position += 1
                facts.append(_fact(_delta_list_entry(position, change)))
    span = DeltaFileRange(table=table, after=after.token, upto=upto, outcome="complete", records=_records(facts))
    return DeltaListRange(
        span=span, reached=DeltaListPosition(token=upto, position=position), blocks_read=opened, costs=costs
    )


async def delta_file_ranges_at(
    reader: EpochChangeReader,
    root: Path,
    ranges: Mapping[str, tuple[DeltaListPosition, str]],
    *,
    workers: ProcessWorkers,
) -> tuple[DeltaListRange, ...]:
    """each table's delta-file records after a list position up to a copy position, from the durable list, then the
    log for what the list has not reached yet: the same typed records
    :func:`~threetears.core.collections.epoch_change.delta_file_ranges` answers, each with its list position, and the
    position the consumer stands at once it has handled them. Whatever the range's age: never ``aged_out`` for a range
    the list holds.

    Cost: ``ceil(R / 128) + 1`` list blocks for R records the list holds, by name, in a worker; one walk of the log by
    key for the records past the list's newest entry, if any. A position under a log since restored (module docstring,
    "Across a restore") adds one read of the log's state and opens nothing of the lost log's list.

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param root: the delta files' root
    :ptype root: Path
    :param ranges: each table, onto (the consumer's position, its copy position as a token)
    :ptype ranges: Mapping[str, tuple[DeltaListPosition, str]]
    :param workers: the worker processes the blocks are read in
    :ptype workers: ProcessWorkers
    :return: each table's range, in the order given, each with what its worker job cost
        (:attr:`DeltaListRange.costs`)
    :rtype: tuple[DeltaListRange, ...]
    :raises GenerationUnavailableError: when the log cannot be read
    :raises DeltaListMismatchError: when the list disagrees with a consumer's position
    Every table's read ends before an error is raised: the first in the tables' order, carrying every worker job's
    cost the call ran, the tables' order (``process_workers.job_costs``).
    """
    answers = await asyncio.gather(
        *(_range_at(reader, root, table, after, upto, workers) for table, (after, upto) in ranges.items()),
        return_exceptions=True,
    )
    read: list[DeltaListRange] = []
    failed: BaseException | None = None
    for answer in answers:
        if isinstance(answer, DeltaListRange):
            read.append(answer)
        elif failed is None:
            failed = answer
    if failed is not None:
        costs = [
            cost
            for answer in answers
            for cost in (answer.costs if isinstance(answer, DeltaListRange) else job_costs(answer))
        ]
        with_job_costs(failed, costs)
        raise failed
    return tuple(read)


#: the highest sequence a token can name: the bound :func:`delta_list_listed` reads the list to, so it stops only at the
#: list's own end (a reach, a gap, a thinned block), never at a copy position
_UNBOUNDED: Final = 2**63 - 1


async def delta_list_listed(
    root: Path, table: str, after: DeltaListPosition, *, workers: ProcessWorkers
) -> DeltaListRange:
    """one table's records after a list position, read from the durable list alone to the point the list vouches for:
    its newest entry, or the writer's recorded reach past it (module docstring, "How far the walk reached"). Never the
    log: the caller walks the log from :attr:`DeltaListRange.reached` itself, once it has judged that walk.

    WHY (owner's ruling 2026-12-04, "the copy catches up from the saved files"): a copy whose mark the log's retention
    passed reads the records it missed from the list, applies their files in the list's order (the log's order: the
    appliers let the last file win, so order matters), then follows the log from where the list ends. Unlike
    :func:`delta_file_ranges_at`, which numbers the log's tail into bare facts, this hands back only the list's own
    entries, so the log's tail is walked as the normal walk walks it, its records whole.

    Cost: ``ceil(R / 128) + 1`` list blocks for R entries, by name, in a worker, and the reach file by name where the
    list ends; nothing else.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param after: the reader's position (:func:`delta_list_position`)
    :ptype after: DeltaListPosition
    :param workers: the worker processes the blocks are read in
    :ptype workers: ProcessWorkers
    :return: complete, every listed record after ``after`` in list order, :attr:`DeltaListRange.reached` the point the
        list vouches for (the reader's own position when the list holds nothing past it); else incomplete with the
        list's typed reason (``no_list``, ``list_not_started``, ``before_list``, ``thinned``, ``list_gap``,
        ``incarnation``)
    :rtype: DeltaListRange
    :raises DeltaListMismatchError: when the list disagrees with the reader's position
    """
    ran: list[JobCost] = []
    try:
        low = split_generation_token(after.token)
        if low is None:
            return _incomplete(table, after, after.token, "incarnation", 0)
        upto = f"{low[0]}:{_UNBOUNDED}"
        read = await _costed(workers, ran, _read_list_job, str(root), table, low[0], after.token, after.position, upto)
        status, entries, opened, _, gap_after, reached = read
        costs = tuple(ran)
        facts = [_fact(entry) for entry in entries]
        if status == "list_gap":
            missing = f"{low[0]}:{_seq(gap_after) + 1}" if gap_after is not None else None
            return _incomplete(table, after, upto, "list_gap", opened, missing, facts, costs)
        if status != "ok":
            return _incomplete(table, after, upto, status, opened, costs=costs)
        position = entries[-1][0] if entries else after.position
        through = entries[-1][1] if entries else after.token
        if reached is not None and _seq(reached) > _seq(through):
            through = reached
        span = DeltaFileRange(table=table, after=after.token, upto=through, outcome="complete", records=_records(facts))
        return DeltaListRange(
            span=span, reached=DeltaListPosition(token=through, position=position), blocks_read=opened, costs=costs
        )
    except Exception as error:
        with_job_costs(error, ran)
        raise


@dataclass(frozen=True, slots=True)
class DeltaListPast:
    """what a table's records past a full's floor are, read from the durable list and then the log's tail after it
    (:func:`delta_list_past`): never the records themselves, only what the writer judges by.

    :ivar complete: whether the list and the log's tail after it hold every record of the table past the floor up to
        the token asked; False when either cannot say (:attr:`reason`), and then nothing else here may be trusted
    :ivar reason: why not complete (a list's reason, as :attr:`DeltaListAt.reason`, or ``list_behind_log`` for a tail
        the log let go); None when complete
    :ivar written: the first record past the floor that is not quiet-time cleanup's own delete, None when every one is
        cleanup's: such a table is quiet
    :ivar named: of the files asked about, those a record past the floor names
    :ivar cleared: of the files asked about, each ``(file, token)`` a record past the floor names as an owed reset's
        clear (``owed`` ``cleared``)
    :ivar blocks_read: the list blocks opened, the floor's search and the range's
    :ivar detail: for a span the log's walk left incomplete, the walk as text for a log line; else None
    :ivar tail_resets: the walk of the log's tail past the list met a reset of some database (``EpochWalk.resets``):
        its rollup may have taken a record of the table from the tail with no later record naming it, so a full's quiet
        check (:func:`quiet_past`) does not vouch from it (rule 3 of :func:`_quiet_before_a_later_write`)
    """

    complete: bool
    reason: str | None = None
    written: str | None = None
    named: frozenset[str] = frozenset()
    cleared: tuple[tuple[str, str], ...] = ()
    blocks_read: int = 0
    detail: str | None = field(default=None, compare=False)
    tail_resets: bool = False


def _past_job(
    root: str, table: str, incarnation: str, after_token: str, after_position: int, upto: str, files: tuple[str, ...]
) -> tuple[str, str | None, tuple[str, ...], tuple[tuple[str, str], ...], int, bool, str, str | None]:
    """the list's entries after ``after_position`` up to ``upto`` (:func:`_read_list_job`, its refusals of a place the
    list cannot hold with it), summed up here: the entries never leave the worker. Blocking: the worker's job.

    Key: (table, incarnation), the blocks by number from the reader's place: ``ceil(R / 128) + 1`` blocks for R entries,
    never a listing, never a block before the place.

    :param root: the delta files' root
    :ptype root: str
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param after_token: the floor, as a token
    :ptype after_token: str
    :param after_position: the floor's list place (:func:`delta_list_position`)
    :ptype after_position: int
    :param upto: where the span ends, a token
    :ptype upto: str
    :param files: the files whose naming is asked
    :ptype files: tuple[str, ...]
    :return: (status, the first entry's token that is not cleanup's, the asked files an entry names, the asked files an
        entry names as an owed clear with its token, blocks opened, whether the list ended before ``upto``, the list's
        last entry's token read here or ``after_token``, the writer's reach the read trusts)
    :rtype: tuple
    """
    status, entries, opened, ended, _, reached = _read_list_job(
        root, table, incarnation, after_token, after_position, upto
    )
    asked = frozenset(files)  # function-local
    written: str | None = None
    named: list[str] = []
    cleared: list[tuple[str, str]] = []
    for entry in entries:
        fact = _fact(entry)
        if written is None and not fact[8]:
            written = fact[1]
        if fact[2] is not None and fact[2] in asked:
            named.append(fact[2])
            if fact[10] == OWED_CLEARED:
                cleared.append((fact[2], fact[1]))
    last = str(entries[-1][1]) if entries else after_token
    return status, written, tuple(sorted(frozenset(named))), tuple(cleared), opened, ended, last, reached


async def delta_list_past(
    reader: EpochChangeReader,
    root: Path,
    table: str,
    floor: str,
    upto: str,
    *,
    files: Sequence[str] = (),
    workers: ProcessWorkers,
) -> DeltaListPast:
    """what ``table``'s records after a full's ``floor`` up to ``upto`` are, read from the durable list from the
    floor's place, then the log's tail after where the list vouches (its newest entry, or the writer's recorded reach):
    whether one is not quiet-time cleanup's, and which of ``files`` they name, and which as an owed reset's clear. For
    the writer, where the epoch log no longer holds the span (its retention passed the floor), or cannot say it (a
    cleanup record written before cleanup named its newest data record counts as data there).

    WHY (cobalt dev 2026-12-16: lsf_projections' full stuck at its floor ``:942421`` for a day). From 2026-12-15 00:33Z
    only quiet-time cleanup's records were written past it (38,180 entries in its list), yet the log's newest-data read
    put data past the floor: cleanup records written before the hub named ``newest_data`` count as data, and every
    later cleanup record of their key copies that value forward, so the floor never moved. Once the log's retention
    passed it the writer owed a lost-log recovery, which could not place the hub's owed reset file (listed at
    ``:941718``, below the floor) without the log and refused it every try (7 refusals in 3 minutes, never ending). The
    list holds every record as long as the files, each entry saying whether it is cleanup's: it answers both.

    Late is survivable, wrong never: a span the list and the log's tail cannot both cover (no list, the floor before it
    or thinned, a gap, the log letting go of the tail past the list's reach) is answered not complete, and the caller
    keeps its loud answer; nothing is guessed.

    Reads, by key: the floor's list place (:func:`delta_list_position`: about ``2 * log2(B)`` existence checks and
    ``log2(B)`` blocks for a list of B blocks, by name); the blocks from that place, ``ceil(R / 128) + 1`` for the R
    entries past the floor, in a worker that hands back only the summary; and, only where the list ends before
    ``upto``, one walk of the table's own records from where it ends. Never a block before the floor's, never a
    listing, nothing from L3. 2026-12-16's 38,180 cleanup entries are 299 blocks, read once: the table then moves to
    the log's head, so the next read starts there.

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param floor: the full's floor (``FullTable.floor``), as a token
    :ptype floor: str
    :param upto: where the span ends: the log's head, or the generation a start or recovery read
    :ptype upto: str
    :param files: files whose naming past the floor is asked (owed files of the unversioned name)
    :ptype files: Sequence[str]
    :param workers: the worker processes the blocks are read in
    :ptype workers: ProcessWorkers
    :return: the answer
    :rtype: DeltaListPast
    :raises GenerationUnavailableError: when the log cannot be read
    :raises DeltaListMismatchError: when the list's blocks are not in order or disagree with the floor's place
    """
    low, high = split_generation_token(floor), split_generation_token(upto)
    if low is None or high is None or low[0] != high[0]:
        return DeltaListPast(complete=False, reason="incarnation")
    at = await delta_list_position(reader, root, table, floor, workers=workers)
    if at.position is None:
        return DeltaListPast(
            complete=False, reason=at.reason or "no_list", blocks_read=at.blocks_read, detail=at.detail
        )
    if low[1] >= high[1]:
        return DeltaListPast(complete=True, blocks_read=at.blocks_read)
    status, written, named, cleared, opened, ended, last, reached = await workers.run(
        _past_job, str(root), table, low[0], at.position.token, at.position.position, upto, tuple(files)
    )
    blocks = at.blocks_read + opened
    if status != "ok":
        return DeltaListPast(complete=False, reason=status, blocks_read=blocks)
    tail_resets = False
    if ended:
        start = reached if reached is not None and _seq(reached) > _seq(last) else last
        if _seq(start) < high[1]:
            # the table's own records past where the list vouches, by key (as a range read past the list's end)
            walk = await _table_walk(reader, table, start, upto)
            if not walk.complete:
                return DeltaListPast(
                    complete=False,
                    reason=_walk_reason(walk.reason),
                    blocks_read=blocks,
                    detail=_walk_detail(walk, start, last, reached, upto),
                )
            tail_resets = bool(walk.resets)
            asked = frozenset(files)  # function-local
            if written is None:
                written = next((change.token for change in walk.changes if not change.cleanup), None)
            named = (
                *named,
                *(
                    change.delta_file
                    for change in walk.changes
                    if change.delta_file is not None and change.delta_file in asked
                ),
            )
            cleared = (
                *cleared,
                *(
                    (change.delta_file, change.token)
                    for change in walk.changes
                    if change.delta_file is not None
                    and change.delta_file in asked
                    and change.delta_file_owed == OWED_CLEARED
                ),
            )
    return DeltaListPast(
        complete=True,
        written=written,
        named=frozenset(named),
        cleared=tuple(cleared),
        blocks_read=blocks,
        tail_resets=tail_resets,
    )


def thin_delta_list_job(root: str, table: str, incarnation: str) -> tuple[int, int]:
    """remove each full block, oldest first, whose every named file is gone, and move ``floor.json`` past it, the floor
    written before the block goes; the fold's delete step calls it when it deleted files (``retention="delete"``).
    The newest block is never removed. Cost: the floor block's named files checked on the volume by name (at most 128),
    and each block removed. Blocking.

    :param root: the delta files' root
    :ptype root: str
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :return: (blocks removed, the floor)
    :rtype: tuple[int, int]
    """
    base = Path(root)
    directory = _list_dir(base, table, incarnation)
    head = delta_list_head_job(root, table, incarnation)
    floor = _floor(directory)
    if head is None:
        return 0, floor
    removed = 0
    while floor < head[3]:
        held = _read_block(_block_path(base, table, incarnation, floor), floor)
        if held is not None and any(entry[2] is not None and (base / entry[2]).exists() for entry in held[0]):
            break
        atomic_write_sync(directory / _FLOOR, json.dumps({"floor": floor + 1}).encode(), mode=0o644)
        _block_path(base, table, incarnation, floor).unlink(missing_ok=True)
        floor += 1
        removed += 1
    return removed, floor


#: Why the position's text is read here and not in moved_keys, which uses it most: it is text only, and cut_claims
#: reads a recorded position with it. moved_keys is Arrow's own (NumPy and pyarrow at its top), so importing from it
#: made cut_claims fail to import in a core installed without the Arrow extras.
#: A position's text: its token (``{incarnation}:{N}``, the incarnation everything before the count's ``:``), then
#: ``@{K}`` when it records its list place. ASCII digits only, so every count and place reads as an int; an empty
#: incarnation never matches
_POSITION_TEXT: Final = re.compile(r"(?P<token>.+:[0-9]+)(?:@(?P<place>[0-9]+))?")


class PositionTextError(ValueError):
    """a recorded position's text is neither ``{incarnation}:{N}`` nor ``{incarnation}:{N}@{K}``. Never read as a
    position: split by hand, ``"7"`` and ``"5"`` read as counts of one empty incarnation, and a cut listed at
    garbage was taken as having nothing to make."""


@dataclass(frozen=True, slots=True)
class RecordedPosition:
    """a table's position as a cut, a set or a copy records it, read once from its text (:meth:`parse`): its token
    and, for a delta's, its place in the table's durable delta list. Every reader of a recorded position compares
    positions through the named comparisons here, never by splitting the text itself, so no two readers can disagree
    on whether one position is at or past another. The text form is unchanged (:func:`position_text` writes it).

    **Across incarnations.** An incarnation names one lifetime of the epoch log; a count under one is never compared
    with a count under another. :meth:`covers` and :meth:`is_past` answer False for positions of different
    incarnations (a log replaced since is behind, never at or past); :meth:`rank` names how a position of another
    incarnation than the copy's sorts.

    :ivar token: the token, ``{incarnation}:{N}``, as the text spells it
    :ivar incarnation: the token's incarnation
    :ivar count: the token's count
    :ivar place: the token's place in the table's durable delta list (``@{K}``); None for a token alone (a full's,
        which reached the copy's token and no list place)
    """

    token: str
    incarnation: str
    count: int
    place: int | None = None

    @classmethod
    def parse(cls, text: str) -> RecordedPosition:
        """read a recorded position from its text: the one parser of ``{incarnation}:{N}[@{K}]``. The token is split by
        :func:`~threetears.core.collections.generation.split_generation_token`, the validating splitter every
        generation token is read with.

        :param text: the recorded position
        :ptype text: str
        :return: the position
        :rtype: RecordedPosition
        :raises PositionTextError: when the text is not a position
        """
        matched = _POSITION_TEXT.fullmatch(text)
        split = None if matched is None else split_generation_token(matched.group("token"))
        if matched is None or split is None:
            raise PositionTextError(f"not a recorded position, {{incarnation}}:{{N}}[@{{K}}]: {text!r}")
        place = matched.group("place")
        return cls(
            token=matched.group("token"),
            incarnation=split[0],
            count=split[1],
            place=None if place is None else int(place),
        )

    @property
    def listed(self) -> DeltaListPosition | None:
        """the position in the durable delta list it records; None for a token alone."""
        return None if self.place is None else DeltaListPosition(token=self.token, position=self.place)

    def same_incarnation(self, other: RecordedPosition) -> bool:
        """whether the two are of one incarnation of the log, so their counts compare.

        :param other: the other position
        :ptype other: RecordedPosition
        :return: True when both name one incarnation
        :rtype: bool
        """
        return self.incarnation == other.incarnation

    def covers(self, other: RecordedPosition) -> bool:
        """whether this position is at or past ``other``: the same incarnation and a count no lower. The list place
        never counts: it says where the token is in the list, never how far.

        Right where the question is whether anything is left to do: a cut listed at a position that covers the copy's
        has nothing to make (``cut_claims.reaches``); a set whose position covers the copy's reads nothing
        (``cut_updates.update_set``). Equal is enough there: the records through the copy's token are all handled.

        Across incarnations: False. The log was replaced since; the caller decides what a replaced log needs.

        :param other: the position asked about (the copy's)
        :ptype other: RecordedPosition
        :return: True when at or past it
        :rtype: bool
        """
        return self.same_incarnation(other) and self.count >= other.count

    def is_past(self, other: RecordedPosition) -> bool:
        """whether this position is strictly past ``other``: the same incarnation and a higher count. The list place
        never counts.

        Right where an equal position must give way to the other's read: a cut listed exactly at its set's position
        needs exactly the range the set's one read gives, so only a cut strictly past it reads from its own listing
        (``cut_updates``, a named cut's start). At or past (:meth:`covers`) would send an equal cut to a read of its
        own for nothing.

        Across incarnations: False, so a cut listed under a log replaced since reads from the set's position, which
        its content is at (a cut nothing named was left where it was while the set moved on).

        :param other: the position asked about (the set's)
        :ptype other: RecordedPosition
        :return: True when strictly past it
        :rtype: bool
        """
        return self.same_incarnation(other) and self.count > other.count

    def rank(self, incarnation: str) -> tuple[bool, int, bool]:
        """this position's place among one table's positions, as a sort key, against the copy's incarnation: for the
        lowest and the highest of several (``cut_updates``, the set's position).

        A position of another incarnation than ``incarnation`` sorts before every position of it: it stands before
        the log was replaced. Then by count; then one recording its list place after one without (the same token,
        read faster). Two positions both of incarnations other than ``incarnation`` are ordered by count alone, as
        they always were: incarnations have no order of their own, so that order is a tie broken by count, not a
        claim that one is newer.

        :param incarnation: the copy's incarnation of the table
        :ptype incarnation: str
        :return: the sort key
        :rtype: tuple[bool, int, bool]
        """
        return self.incarnation == incarnation, self.count, self.place is not None


def position_text(at: DeltaListPosition) -> str:
    """a table's position as a cut records it: the token and its place in the table's durable delta list.

    :param at: the position, as ``delta_list.delta_file_ranges_at`` answers where a reader stands
    :ptype at: DeltaListPosition
    :return: ``{incarnation}:{N}@{K}``
    :rtype: str
    """
    return f"{at.token}@{at.position}"


def listed_at(position: str) -> tuple[str, DeltaListPosition | None]:
    """a recorded position's token, and its place in the durable delta list when it records one (a delta's); None
    for a token alone (a full's, which reached the copy's token and no list place). Read by
    :meth:`RecordedPosition.parse`.

    :param position: the recorded position
    :ptype position: str
    :return: the token, and the list position or None
    :rtype: tuple[str, DeltaListPosition | None]
    :raises PositionTextError: when the text is not a position
    """
    parsed = RecordedPosition.parse(position)
    return parsed.token, parsed.listed
