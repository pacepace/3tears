"""What moved for a cut, from the delta files of the copy it follows: per source table, the distinct keys that moved
and their scope, each filed under its cut (:class:`CutRule`), the prefixes cleared, and whether the keys are known at
all. The first stage of "file sets that follow a copy": a file set's cut advances by the keys that moved, never by a
rebuild.

**The range.** A cut stands at position H; the copy holds position P. The commits from H to P are each one delta file
per table, named by its epoch record, and every record is kept, as long as the files, in the durable delta list
(:mod:`~threetears.core.collections.delta_list`), so the range is read from the list by the cut's list position
(``delta_file_ranges_at``: ``ceil(R / 128) + 1`` blocks by name for R records, then the log by key for what the list
has not reached yet), whatever its age, and each named file is read for its keys alone (``read_delta_key_rows``: the
key columns, the scope column and the delete flag, no payload column decoded). A cut that records a token and no list
position (a full's) has its place found once (``delta_list_position``). Nothing compares an old copy with a new one,
nothing lists a directory, nothing reads a scope's part, a version or a cut: the work is the list blocks and the files
in the range and the key rows they hold, all counted on the answer so change-cost tests can hold it to that.

What this does not say: whether a moved key is now written or deleted. That is the copy's to say at the position
reached (:mod:`~threetears.core.collections.moved_rows` looks each key up in the copy by key): a recreated file's
delete flags are L3's at recreate time, so the file's flag is not trusted. The flag is carried through as the key's last
word in the range, null where no file vouches for it (:data:`DELETED_COLUMN`), and nothing here depends on it; the one
reader is ``moved_rows``' refusal of a written key the copy does not hold.

**Known or unknown.** The verdict per table is ``keys known`` or ``keys unknown``, and whether a record's keys are known
is ``epoch_change.delta_range_keys``' rule, applied here and re-derived nowhere. Unknown means only that: the table
cannot be advanced by its keys this pass, and nothing republishes, rebuilds or replaces the table or a cut on it; the
cure is at the cause. It is unknown when the list can never give the range as things stand, by its typed reason
(:data:`FINAL_REASONS`: never by age), or a record in it is a reset, names no file, names a file the writer recreated
only in part (``recreated_partial``), or reaches the whole table by a reach its file does not name
(``unnamed_reach``); a load's file is not that: its rows are its whole change (``DeltaKeyRows.load``). A file the
writer recreated whole is taken as the original (its key set is the commit's). The record that made a table's keys
unknown is named (:attr:`MovedTable.decided_by`), so the pass's log line says which record to look at.

**The prefixes a commit cleared** (every row under a key prefix gone; the empty prefix of a reset) are carried as
``read_delta_key_rows`` reads them (:attr:`MovedTable.prefixes`, typed Arrow of ``arrow_keys.prefix_table_schema``)
and filed by cut and width in the worker (:attr:`MovedTable.clears`): a prefix naming the scope under that scope, one
naming a located value under the scope the range's own keys give it, one naming none under :data:`EVERY_CUT`. Each
group's prefixes are written beside the keys in the job's result, so the writer is lent them as Arrow where they are.

**A source every cut reads** (:attr:`MovedSource.every_cut`): its keys and prefixes are all filed under
:data:`EVERY_CUT`, whatever their scope, so its change names every cut but the shared one and each takes the same
moved keys, as a slice of one table (:func:`keys_of_cut`); the cut list read is the one row :data:`EVERY_CUT`.

**A reason that is passing is a wait, never unknown** (:data:`PASSING_REASONS`). The range stops at the last position
the list holds, exactly as at an unconfirmed record: the keys before it are taken, the cut advances that far, and the
next pass reads on from there (:attr:`MovedTable.stopped_why`). A cut that cannot yet be placed in the list for such a
reason waits where it stands, nothing read. Any reason not known to be passing is final.

**A file that cannot be read** is asked for by name (:class:`FileAsk`, ``DeltaRecreateRequester.named_file``: the
writer rebuilds it from L3 by key, the reader never reads L3) and read on the next pass: the range stops at its record
as at an unconfirmed one. Only an answer that says the file will never be rebuilt makes the table's keys unknown
(``file_unread: <answer>``). A rebuilt file's delete of a table keyed without its scope may carry no scope
(``DeltaKeyRows.state_unknown``): that key is filed under every scope's cut (:data:`EVERY_SCOPE_CUT`), never under
none.

**Progress.** ``delta_range_keys`` answers ``wait`` for a whole range at its first unconfirmed record, which cannot
say how far the range got, so the rule is applied to the records one at a time, oldest first, and the first that is
not known decides: ``wait`` stops the range there (its keys the records before it), ``unknown`` makes the table's keys
unknown.

**Where it runs.** The walk reads files, IO and decode, in a worker process (:func:`moved_keys_job`, submitted by
:func:`moved_keys` on a ``SharedArrowPool``), the moved keys handed back as shared Arrow in the job's result segment,
never pickled; a cut's keys are a table of their own there, so the next job is lent one cut's keys where they are. The
list's blocks are read in ``ProcessWorkers``, the log's tail by the serving process (an async read of L2). What the
list's jobs cost is kept on :attr:`MovedKeys.list_costs`.

**One walk a pass, shared by every set** (:class:`RangeWalks`). A walk of a table's range depends on the table, its key,
its scope column and the range the list gave (its records, where it starts and ends), never on the set reading it:
the cut each key is filed under is a step of its own (:func:`_filed_walk`). A caller passing several sets over the same
copy position in one pass (the reports product's browser files: 13 report sets, one after the other) hands every set's
read the pass's one :class:`RangeWalks` (``moved_keys(walks=)``, ``cut_updates.UpdatePass.walks``): the first read of
a range walks it, its distinct keys kept in that job's result; every later read of the same range is lent them where
they are, reading no file. Each set's read is still one job (:func:`walked_keys_job`: the ranges no set walked yet
walked there, then every read's keys filed by the set's own cuts); a result holding a walk is the walks' to close, at
the pass's end (:attr:`MovedKeys.kept`), never the set's.
A walk is shared only when the range is the same to the record (a set standing elsewhere walks its own), and never
when it stopped at a file it could not read (the next read asks for it, and may find it rebuilt). A read for a caller
writing a reset whole (``moved_keys(whole_on_reset=)``) may leave a reset table's keys unread, decided by its source's
filing of the clear: that walk is shared only with reads of the same source asking the same (:class:`_WalkKey`), so a
read needing the keys is never lent a walk without them.
WHY (reports, dev history reload 2026-12-14, ``diagnosis-dev-history-reload-2026-12-14.md`` items 2 and 4): each of
the 13 report sets walked the same range for itself, one pass read 0.72 to 1.06 billion key rows to write 6.2 to 8.6
million and took 1,914 to 1,970 s, so every pass covered more than the last and the files fell further behind.

**Memory: a walk holds the range's distinct keys, never its rows or its files.** A delta file's key rows are read
zero-copy from its mapping, every column of the file (``read_delta_key_rows``), so a read kept keeps the whole file
mapped. Each file taken is copied out at once as its own distinct keys, the key columns alone (:func:`_last_of_keys`),
and its read kept as its flags alone for 3tears' rule (``delta_range_keys`` reads no row): one file is mapped at a
time. Those keys are folded into the distinct keys taken so far once the rows waiting reach :data:`_FOLD_ROWS` or the
keys held, whichever is more, so a walk holds at most about twice its distinct keys and one fold's worth of rows
(:attr:`TableWalk.key_rows_held`), whatever the range's length. WHY (same diagnosis, item 4): the walk kept every
file's read, so every file of its range stayed mapped until its end, and the job grew 1.0 to 3.5 GiB a run (Linux's
resident high water, which counts a mapped file's pages) against the worker's 2 GiB as the range grew.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Protocol

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from threetears.core.arrow_keys import PREFIX_SCOPE, PREFIX_WIDTH, distinct_keys, key_codes
from threetears.core.collections.delta_files import (
    DeltaFileUnreadableError,
    DeltaKeyRows,
    read_delta_file_facts,
    read_delta_key_rows,
)
from threetears.core.collections.delta_list import (
    DeltaListPosition,
    RecordedPosition,
    listed_at,
    position_text,
    DeltaListRange,
    delta_file_ranges_at,
    delta_list_position,
)
from threetears.core.collections.epoch_change import (
    LIST_NOT_REACHED,
    LIST_NOT_STARTED,
    LOG_RESTORING,
    OWED_WAIT,
    UNCONFIRMED_WAIT,
    DeltaFileRange,
    EpochChangeReader,
    delta_range_keys,
    split_generation_token,
)
from threetears.core.collections.recreate_answers import RecreateAnswer, RecreateOutcome, recreate_answer
from threetears.core.collections.volume_fulls import full_data_marks
from threetears.core.process_workers import JobCost, ProcessWorkers
from threetears.core.shared_arrow import JobContext, JobResult, MappedSegment, SegmentTables, in_pieces
from threetears.interfaces.errors import PicklesWhole
from threetears.observe import get_logger
from threetears.observe.metrics import counter

__all__ = [
    "COUNT_COLUMN",
    "CUT_COLUMN",
    "DELETED_COLUMN",
    "EVERY_CUT",
    "EVERY_SCOPE_CUT",
    "STOPPED_FILE_UNREAD",
    "STOPPED_OWED",
    "STOPPED_UNCONFIRMED",
    "CLEARED_COLUMNS",
    "CutRule",
    "DeltaKeyMismatchError",
    "FileAsk",
    "JobPool",
    "KeysVerdict",
    "MovedKeys",
    "MovedSource",
    "MovedTable",
    "RangeWalks",
    "UnknownReason",
    "WaitReason",
    "clears_of_cut",
    "lifted_by_data_marks",
    "moved_keys",
    "moved_keys_job",
    "position_text",
    "walked_keys_job",
]

log = get_logger(__name__)


#: the cut a delete marker naming no scope is filed under, for a table keyed without its scope (3tears
#: ``DeltaKeyRows.state_unknown``: "A reader filing deletes by scope cannot place such a key and must treat it as of
#: every scope, never as of none"): every scope cut's (:func:`keys_of_cut`: a cut not holding the key is unchanged),
#: never the unscoped cut's
EVERY_SCOPE_CUT: Final = "_every_scope"
#: the cut a cleared key prefix naming no scope is filed under (a clear by locator value on a table keyed without its scope, a
#: clear of a table's leading non-scope columns, or the empty prefix of a reset): every scope's cut and the unscoped
#: cut take it, never the shared cut, which holds no row of a table filed by scope (:func:`clears_of_cut`). Not :data:`EVERY_SCOPE_CUT`: a delete marker of unknown scope names one
#: row that was some scope's, but a prefix the change cleared removed every row under it from the copy whatever its
#: scope, the unscoped rows (the unscoped cut's own value or no scope) among them, so a unscoped cut left without it would keep rows the
#: copy no longer holds. A cut holding no row under it is left as it was by it. Every key and prefix of a source filed
#: under every cut (:attr:`MovedSource.every_cut`) is filed here too, and taken by the same cuts (:func:`keys_of_cut`)
EVERY_CUT: Final = "_every_cut"
#: the column of a moved-keys table naming the cut each key is filed under
CUT_COLUMN: Final = "_cut"
#: the column of a moved-keys table's cut counts naming how many keys a cut holds (:attr:`MovedTable.cut_counts`)
COUNT_COLUMN: Final = "_count"
#: the delete flag (3tears ``delta_files._DELETED_COLUMN``, the last column ``read_delta_key_rows`` answers): carried
#: through as the key's last word in the range. Whether the key is now written or deleted is the copy's to say, never
#: this flag's. Null where no file vouches for it (:func:`_unvouched`: keys-only, recreated or confirmed from L3) or
#: the key of a table keyed without its scope is named under two scopes (:func:`_one_scope_word`). Read for one thing:
#: a key whose last word is ``False`` (written) that the copy, past the range, does not hold is refused
#: (``moved_rows.WrittenKeysAbsentError``), never written as a delete
DELETED_COLUMN: Final = "_3tears_deleted"
#: each cleared prefix's place while the walk files them: function-local to :func:`_filed_clears`
_ROW: Final = "_row"
#: a moved key's locator value as text, while a locator value's cut is read off the range's keys: function-local to :func:`_located_cuts`
_LOCATED: Final = "_located"
#: a cut's keys' table in the moved keys' job's result: ``t<i>k<n>``, the ``n``-th of the table's cut counts
_CUT_KEYS: Final = "k"
#: the column of a table's filed clears (:attr:`MovedTable.clears`) naming the key columns its prefixes name (the key's
#: first ``width`` columns, ``arrow_keys.PREFIX_WIDTH``), joined by ``,`` in the file's key order (the empty prefix:
#: ``""``)
CLEARED_COLUMNS: Final = "_columns"
#: beside each key row while the walk runs: 3tears' ``DeltaKeyRows.state_unknown`` (a delete marker whose scope the
#: file does not hold); dropped once each key is filed under its cut
_SCOPE_UNKNOWN: Final = "_scope_unknown"
#: the writer's answers to a named ask (``DeltaRecreateRequester.named_file``) that say the file will never be
#: rebuilt: the table's keys are unknown. ``covered``: deleted once a full covered it; ``record_not_in_log``: its record
#: is nowhere the writer can read it; ``keys_not_listed``: its keys were only in the file; ``no_bracket``: no epoch
#: range to read its rows back by; ``recovering``: the writer recovers the whole table. Every other answer
#: (``recreated``, ``present``, ``pending``, ``superseded``, ``no_writer``, ``failed``) is asked again on the next pass
_NEVER_REBUILT: Final = frozenset(
    {
        RecreateOutcome.COVERED,
        RecreateOutcome.RECORD_NOT_IN_LOG,
        RecreateOutcome.KEYS_NOT_LISTED,
        RecreateOutcome.NO_BRACKET,
        RecreateOutcome.RECOVERING,
    }
)
#: why a range stopped at a record: it names its file unconfirmed (3tears' ``wait``), or its file could not be read
#: and was asked for
STOPPED_UNCONFIRMED: Final = UNCONFIRMED_WAIT
STOPPED_FILE_UNREAD: Final = "file_unread"
#: why a range stopped at a record naming a change file its table's owner has not written yet (3tears
#: ``delta_range_keys``' ``wait`` with why ``owed``, ``DeltaFileRecord.owed``): the owner writes it marked confirmed,
#: and the next pass reads on
STOPPED_OWED: Final = OWED_WAIT
#: the reasons the list or the log cannot give a range *yet* (3tears ``delta_file_ranges_at`` / ``delta_list_position``),
#: which the next read can answer: the record or entry is simply not there yet. A range meeting one stops at the last
#: position the list holds, as at an unconfirmed record, and the reason is :attr:`MovedTable.stopped_why`.
#: ``record_missing``: the log moved under the walk of the tail the list has not reached (3tears
#: ``epoch.generation.changes_after``: the log absent, under another incarnation, or gone mid-walk; the walk's default
#: reason, ``epoch_change.EpochWalk.reason``); the next read judges the log as it then is (a restore carries the cut
#: over, or the list says ``incarnation``), and the writer's own fold walks again too. A record the log dropped for good
#: is never this: the walk says ``record_dropped`` and the list answers ``list_behind_log``, final (owner's ruling
#: 2026-12-04: a record is never "not yet" on that walk, so a wait on it was for ever). ``owed`` (:data:`STOPPED_OWED`):
#: a record names a change file its table's owner has not written yet, which it writes marked confirmed (3tears
#: ``delta_range_keys``: a wait). ``log_restoring``
#: (3tears ``LOG_RESTORING``): the cut's log was lost and the one restored from it is not labelled yet; once it is, the
#: same read carries the cut onto the restored log (3tears ``delta_list``, "Across a restore"). ``list_not_started``
#: (3tears ``LIST_NOT_STARTED``): the writer lists the table but has not begun this incarnation's list yet (a full's
#: cut, a token alone, made before its first round); its next round begins it and the same read places the cut
#: (3tears ``delta_list``, "No list yet"). ``list_not_reached`` (3tears ``LIST_NOT_REACHED``): the writer's list has not
#: reached the cut's position and the log's tail past it cannot be vouched within a bounded walk; its next round lists
#: it and the same read reads on from the list
PASSING_REASONS: Final = frozenset({"record_missing", STOPPED_OWED, LOG_RESTORING, LIST_NOT_STARTED, LIST_NOT_REACHED})


class UnknownReason(StrEnum):
    """why a table's moved keys are unknown (:attr:`MovedTable.reason`): decided once, where the walk or the list's
    read decides it (:func:`_unknown_reason`), and what :data:`_UNKNOWN` labels and ``CutUpdateCosts.cannot_advance``
    counts by. The values are 3tears' own words (the durable list's reasons, ``DeltaRangeKeys.why``)."""

    #: no writer has ever listed the table (no list of any incarnation: 3tears' existence check of its list directory)
    NO_LIST = "no_list"
    #: the cut stands before the list's start
    BEFORE_LIST = "before_list"
    #: the blocks holding the cut's place were removed
    THINNED = "thinned"
    #: the list names the span a gap (records the log let go before the fold listed them)
    LIST_GAP = "list_gap"
    #: the log let go of records the list has not reached (the fold writes that span as a gap)
    LIST_BEHIND_LOG = "list_behind_log"
    #: the cut's position and the copy's are of different logs
    INCARNATION = "incarnation"
    #: a record in the range is a reset (3tears ``DeltaRangeKeys.why``)
    RESET = "reset"
    #: a record in the range names no file
    NO_FILE = "no_file"
    #: a file in the range could not be read, and the writer answered it will never be rebuilt (:data:`_NEVER_REBUILT`:
    #: the answer is :attr:`MovedTable.answered`)
    FILE_UNREAD = STOPPED_FILE_UNREAD
    #: a file in the range was recreated only in part
    RECREATED_PARTIAL = "recreated_partial"
    #: a record reaches the whole table by a reach its file does not name
    UNNAMED_REACH = "unnamed_reach"
    #: a reason this version does not know (a lower layer's newer word): final, as every reason not known to be
    #: passing is (never a guessed wait); its word is :attr:`MovedTable.why`, and it is logged where it is read
    UNRECOGNISED = "unrecognised"


#: the reasons the list can never give a range as things stand: the table cannot be advanced by its keys. Any reason
#: in neither set is taken as final too (never a guessed wait: :attr:`UnknownReason.UNRECOGNISED`)
FINAL_REASONS: Final = frozenset(
    {
        UnknownReason.NO_LIST,
        UnknownReason.BEFORE_LIST,
        UnknownReason.THINNED,
        UnknownReason.LIST_GAP,
        UnknownReason.LIST_BEHIND_LOG,
        UnknownReason.INCARNATION,
    }
)


class WaitReason(StrEnum):
    """why a table's range stopped short of the copy's position (:attr:`MovedTable.stopped_why`): the cut advances as
    far as it got and the next pass reads on. What :data:`_WAITS` labels and ``CutUpdateCosts.waiting`` counts by."""

    #: a record names its file unconfirmed (3tears ``wait``): the writer confirms it, or a later record supersedes it
    UNCONFIRMED = STOPPED_UNCONFIRMED
    #: a record names a change file its table's owner has not written yet (:data:`STOPPED_OWED`)
    OWED = STOPPED_OWED
    #: its file could not be read and was asked for by name (:attr:`MovedTable.asked`)
    FILE_UNREAD = STOPPED_FILE_UNREAD
    #: the log moved under the walk of the tail the list has not reached (3tears ``record_missing``); never a record the
    #: log dropped, which is final (``list_behind_log``)
    RECORD_MISSING = "record_missing"
    #: the cut's log was lost and the one restored from it is not labelled yet (3tears ``LOG_RESTORING``)
    LOG_RESTORING = LOG_RESTORING
    #: the writer lists the table but has not begun this incarnation's list yet (3tears ``LIST_NOT_STARTED``)
    LIST_NOT_STARTED = LIST_NOT_STARTED
    #: the writer's list has not reached the cut's position, and the log's tail past it cannot be vouched within a
    #: bounded walk (3tears ``LIST_NOT_REACHED``): its next round lists it
    LIST_NOT_REACHED = LIST_NOT_REACHED


def _unknown_reason(why: str) -> UnknownReason:
    """a lower layer's word for why a table's keys are unknown (the durable list's final reason, or 3tears
    ``DeltaRangeKeys.why``) as its typed reason: the one place that word is read. A word this version does not know is
    :attr:`UnknownReason.UNRECOGNISED`, logged, and final."""
    try:
        return UnknownReason(why)
    except ValueError:
        # NOSILENT: an unknown reason is its own reason, final, and said here
        log.warning(
            "moved keys: a table's keys are unknown for a reason this version does not know",
            extra={"extra_data": {"why": why}},
        )
        return UnknownReason.UNRECOGNISED


#: each table whose moved keys are unknown in a read, by table and reason (:class:`UnknownReason`): the typed
#: "cannot" with nothing behind it; the table cannot advance by its keys and nothing is written for it or in its place.
#: Counted once a read (a set's one read, or a cut's own), where :func:`moved_keys` decides it
_UNKNOWN = counter(
    "moved_keys_unknown_total",
    description="tables whose moved keys are unknown in a moved-keys read, by table and reason (no_list, before_list, "
    "thinned, list_gap, list_behind_log, incarnation, reset, no_file, file_unread, recreated_partial, unnamed_reach, "
    "unrecognised); "
    "the table cannot advance by its keys and nothing is written in its place",
    label_names=("table", "reason"),
)

#: each delta file a walk could not read, asked for by name, by table and the writer's answer (``RecreateOutcome``):
#: ``recreated`` is the repair; ``covered``, ``record_not_in_log``, ``keys_not_listed``, ``no_bracket`` and
#: ``recovering`` make the table's keys unknown (``file_unread: <answer>``); every other is asked again next pass.
#: Counted as each answer comes back, in the serving process
_FILE_ASKS = counter(
    "moved_keys_file_asks_total",
    description="delta files a moved-keys walk could not read and asked the writer for by name, by table and the "
    "writer's answer (recreated: rebuilt from L3 by key; covered, record_not_in_log, keys_not_listed, no_bracket, "
    "recovering: never rebuilt, the table's keys unknown; unrecognised: a word this version does not know; any "
    "other: asked again next pass)",
    label_names=("table", "answer"),
)

#: each table whose range stopped short of the copy's position this read, by table and reason (:class:`WaitReason`):
#: the cut advances as far as it got and the next pass reads on from there; nothing is unknown
_WAITS = counter(
    "moved_keys_waits_total",
    description="tables whose moved-keys range stopped short of the copy's position, by table and reason "
    "(unconfirmed, owed, file_unread, record_missing, log_restoring, list_not_started, list_not_reached); the next "
    "pass reads on",
    label_names=("table", "reason"),
)

#: each table answered ``before_list`` whose position the writer's data mark lifted (:func:`lifted_by_data_marks`):
#: its data unchanged since the position, so read on from the lifted token instead of failing every cut of its set.
#: Counted once a read (a set's one read, a cut's own, or a settle placing a set's position)
_QUIET_LIFTED = counter(
    "moved_keys_quiet_lifted_total",
    description="tables whose position stood before their restarted durable list and whose data the writer's data "
    "mark in the current full vouches unchanged since it: the position lifted, by table",
    label_names=("table",),
)

#: the pieces the job's result is written in: *assumed* 16 MiB, as other worker jobs' results. A move's keys are a few
#: thousand rows of a few columns; a night's catch-up across every table is more pieces, not a bigger one
_RESULT_PIECE_BYTES: Final = 16 << 20

#: the key rows a walk lets wait before folding them into the distinct keys it holds (:func:`_walk_range`): it folds
#: once the rows waiting reach this or the keys held, whichever is more, so each fold costs at most about twice the
#: rows it takes in (the work stays the range's rows, never rows x folds) and the walk holds at most about twice its
#: distinct keys and this many rows. *Assumed* a million rows: a key row is a few columns (about 40 to 80 bytes), so
#: tens of MB waiting at most, against the 0.7 to 3.5 GiB a walk holding its whole range reached on dev (2026-12-14);
#: one LSF version's file is a few hundred thousand rows, so a fold every few files of a history reload
_FOLD_ROWS: Final = 1 << 20


class KeysVerdict(StrEnum):
    """whether a table's moved keys are known from its delta files: known, the keys below are every key that moved
    in the range read; unknown, the table cannot be advanced by its keys this pass (:attr:`MovedTable.reason` says why),
    and nothing is written for it or in its place."""

    KNOWN = "keys known"
    UNKNOWN = "keys unknown"


class DeltaKeyMismatchError(PicklesWhole, ValueError):
    """a delta file in a table's range keyed by other columns than the table's declared key: the definition does not
    match the writer's, so the moved keys are refused whole, never answered as unknown. A ``ValueError``, so a caller
    catching that still catches it; a caller telling this from any other refusal catches it alone, never by the text.
    Raised in the worker walking the range and crosses back whole (:class:`~threetears.interfaces.errors.PicklesWhole`).

    :ivar table: the table
    :ivar file: the delta file, relative to the delta files' root
    :ivar found: the file's key columns, in key order
    :ivar declared: the table's declared key columns (:attr:`MovedSource.key`)
    """

    def __init__(self, table: str, file: str, found: tuple[str, ...], declared: tuple[str, ...]) -> None:
        super().__init__(
            f"{table}: the delta file {file} is keyed by {list(found)}, the definition by {list(declared)}"
        )
        self.table = table
        self.file = file
        self.found = found
        self.declared = declared


@dataclass(frozen=True, slots=True)
class CutRule:
    """which cut a changed key is filed under: a key of a scope under the cut named by its scope's value; a key of no
    scope, or whose scope's value is :attr:`unscoped`, under :attr:`unscoped`; every key of a shared table under
    :attr:`shared`. A cut taking every key (a set cut whole) takes them all.

    :ivar unscoped: the cut a key of no scope is filed under (a scope value spelled the same is that cut too)
    :ivar shared: the cut a shared table's keys are filed under (a table every cut's reader reads whole)
    """

    unscoped: str = "unscoped"
    shared: str = "shared"


@dataclass(frozen=True, slots=True)
class MovedSource:
    """one source table of a set as its moved keys are read: what the set's definition says of it.

    :ivar table: the table, as the writer's epoch log and delta files name it
    :ivar key: its key columns, in key order (the file's own key must be these)
    :ivar scope_column: the column naming a row's scope: a key column, or for a table keyed without its scope the
        table's ``delta_scope`` column (its delete markers carry the scope there, 3tears decision 27); None for a table
        of no scope, whose keys are unscoped
    :ivar shared: a shared table (one every cut's reader reads whole): its keys go to :attr:`CutRule.shared`
    :ivar locator: for a table keyed without its scope, the key column naming one scope (a locator value: the copy's
        ``PartRule.locator``); a cleared prefix naming it is filed under that
        scope's cut when the range's own keys say the scope (:func:`_prefix_cuts`). None for every other table
    :ivar every_cut: a table whose rows every cut's derived data reads, whatever scope they are held under: every key
        and every cleared prefix of it is filed under :data:`EVERY_CUT`, so a change to it names every cut but the
        shared one (``cut_updates._named``), each taking the table's real moved keys (:func:`keys_of_cut`), and a cut
        keeps the copy's rows of it whatever their scope (``moved_rows``). False (the default) files by scope as
        always. Never with :attr:`shared` (a shared table's keys go to the shared cut alone)
    :raises ValueError: when :attr:`every_cut` and :attr:`shared` are both set

    WHY :attr:`every_cut` (reports, 2026-12-11, the owner's ruling): County Comparison's four national tables are held
    under one scope (``US``) and feed a per-state derived table; a change to one of them must reach every state cut's
    next version. Filed by scope, an upsert under ``US`` named the ``US`` cut alone, and only a delete of no scope
    (:data:`EVERY_SCOPE_CUT`) or a prefix of no scope (:data:`EVERY_CUT`) named the others. :data:`EVERY_CUT`, not
    :data:`EVERY_SCOPE_CUT`: the latter is not the unscoped cut's, and the unscoped cut (``US``) is where such a
    table's rows were filed before the flag, so it keeps them.
    """

    table: str
    key: tuple[str, ...]
    scope_column: str | None
    shared: bool = False
    locator: str | None = None
    cuts: CutRule = CutRule()
    """how its keys are filed under cuts"""
    every_cut: bool = False

    def __post_init__(self) -> None:
        """refuse a source both shared and filed under every cut: the two file its keys apart.

        :return: nothing
        :rtype: None
        :raises ValueError: when :attr:`every_cut` and :attr:`shared` are both set
        """
        if self.every_cut and self.shared:
            raise ValueError(f"{self.table}: a source is shared or filed under every cut, not both")


@dataclass(frozen=True, slots=True)
class TableRead:
    """one table's range to walk, as the worker job is given it (pickled: the range's records, names only, no rows).

    :ivar source: the table
    :ivar span: its range as the durable list gave it (``delta_file_ranges_at``), complete, each record with its list
        position; each file relative to the delta files' root
    :ivar start_at: where the cut stands in the table's list
    :ivar upto_at: where it stands once the whole range is handled (``DeltaListRange.reached``)
    :ivar blocks_read: the list's blocks opened reading the range
    :ivar waits: the passing reason (:data:`PASSING_REASONS`) the range was cut short at the list's last position for:
        once its records are walked the range stops there, at :attr:`waits_at`; None when the range is the copy's
    :ivar waits_at: the first record the list did not hold (the reason's ``first_missing``); None with :attr:`waits`
    :ivar whole_on_reset: the caller writes a reset whole and the list names a reset in the range: the files are read
        for their words first (:func:`_walk_table`), and the keys only when the range taken clears no whole table
    """

    source: MovedSource
    span: DeltaFileRange
    start_at: DeltaListPosition
    upto_at: DeltaListPosition
    blocks_read: int = 0
    waits: WaitReason | None = None
    waits_at: str | None = None
    whole_on_reset: bool = False


@dataclass(frozen=True, slots=True)
class TableWalk:
    """one table's range walked: where its keys reach and why they are unknown, if they are, beside its rows in the
    job's result (pickled back: small).

    :ivar reached: the position its keys reach (see :attr:`MovedTable.reached`)
    :ivar stopped_by: the record that stopped it; None when not stopped, or when the cut could not be placed in the
        list yet (:attr:`stopped_why` a passing reason, the record not known)
    :ivar files_read: delta files read for it
    :ivar key_rows_read: rows and delete markers those files held
    :ivar prefixes: the key prefixes the files taken clear, each once, typed (``arrow_keys.prefix_table_schema``, as
        3tears' ``DeltaKeyRows.prefixes``); None when none, or its keys are unknown
    :ivar why: why its keys are unknown (3tears ``DeltaRangeKeys.why``, or the list's reason), typed where it is
        decided (:func:`_unknown_reason`); None when known
    :ivar word: the lower layer's own word for :attr:`why` (the same text, or a word this version does not know, for
        :attr:`UnknownReason.UNRECOGNISED`); None when known
    :ivar cuts: each cut its moved keys are filed under and how many, in the rows' order (see
        :attr:`MovedTable.cut_counts`); None when no key was taken
    :ivar reached_at: :attr:`reached` with its place in the table's list; None when its keys are unknown
    :ivar list_blocks_read: the list's blocks opened for it
    :ivar stopped_why: why it stopped at :attr:`stopped_by` (:data:`STOPPED_UNCONFIRMED`,
        :data:`STOPPED_FILE_UNREAD`, or a passing reason of the list's, :data:`PASSING_REASONS`); None when not stopped
    :ivar unread: the file :attr:`stopped_by` names that could not be read, to ask for; None for none
    :ivar clears: :attr:`prefixes` filed by cut and shape, a row a group (:attr:`MovedTable.clears`), each group's
        prefixes named ``c<n>`` in the job's result beside the keys; None when none, or its keys are unknown
    :ivar prefix_cuts: the cut each of :attr:`prefixes` is filed under, in their order (:attr:`MovedTable.prefix_cuts`);
        None when none
    :ivar clears_unplaced: of :attr:`prefixes`, those naming a locator value whose scope the range's keys do not say, filed
        under :data:`EVERY_CUT` (:attr:`MovedTable.clears_unplaced`)
    :ivar decided_by: the record whose answer made its keys unknown (3tears ``DeltaRangeKeys.token``); None when known,
        or when the range itself decided it
    :ivar detail: the list's read as text for the log, where it decided the range unknown with one (3tears
        ``DeltaListRange.detail`` / ``DeltaListAt.detail``: the log's walk, from where to where); None otherwise
    :ivar key_rows_held: the most key rows the walk held at once (its distinct keys so far and the rows waiting to be
        folded into them, :data:`_FOLD_ROWS`): what bounds its memory, never the range's rows; 0 for no file walked
    :ivar keys_unread: the range taken clears the whole table and the caller writes a reset whole: no key was read
        (:attr:`MovedTable.keys_unread`)
    """

    reached: str
    stopped_by: str | None
    files_read: int
    key_rows_read: int
    prefixes: pa.Table | None
    why: UnknownReason | None
    cuts: pa.Table | None = None
    reached_at: DeltaListPosition | None = None
    list_blocks_read: int = 0
    stopped_why: WaitReason | None = None
    unread: str | None = None
    clears: pa.Table | None = None
    prefix_cuts: pa.Array | None = None
    clears_unplaced: int = 0
    word: str | None = None
    decided_by: str | None = None
    detail: str | None = None
    key_rows_held: int = 0
    keys_unread: bool = False


@dataclass(frozen=True, slots=True)
class MovedTable:
    """one source table's moves in the range read.

    :ivar source: the table
    :ivar verdict: whether its keys are known
    :ivar why: why they are unknown, as text for the log: the reason's word (:attr:`reason`), or for a file the writer
        will never rebuild ``file_unread: <the writer's answer>``; None when known (a passing reason is a wait:
        :attr:`stopped_why`). Never read for the reason: that is :attr:`reason`
    :ivar start: the position the range starts after (the cut's, as it records it:
        :func:`listed_at`)
    :ivar upto: the position asked to (the copy's)
    :ivar reached: the position these keys bring the table to: ``upto``, or the last position before the record that
        stopped the range (the cut's own, when it could not be placed in the list yet)
    :ivar stopped_by: the record that stopped the range (:attr:`stopped_why`); None when it was not stopped, or when
        the cut could not be placed in the list yet (the record not known)
    :ivar rows: the distinct moved keys, one row a key and scope: the key columns, the scope column (when it is not a
        key column), :data:`DELETED_COLUMN` (the key's last word in the range, not to be relied on) and
        :data:`CUT_COLUMN`, sorted by cut then key; None when the keys are unknown or nothing was read
    :ivar prefixes: the key prefixes the range's files clear, each once, a row a prefix, typed as 3tears reads them
        (``DeltaKeyRows.prefixes``, the declared ``arrow_keys.prefix_table_schema``: each key column in key order typed
        as the file holds it, null past the prefix's width, then ``arrow_keys.PREFIX_WIDTH``, 0 the empty prefix);
        every row the copy held under one is gone, and no file lists them. None when none, or the keys are unknown
    :ivar files_read: delta files read for the table
    :ivar key_rows_read: rows and delete markers those files held
    :ivar cut_names: each cut's keys' table in :attr:`MovedKeys.segment`, in :attr:`cut_counts`' order: the worker
        writes a cut's keys as a table of their own (``t<i>k<n>``), so a cut's keys are lent to the next job
        (``MappedSegment.lend``) where they are, that cut's alone, never copied (:meth:`names_of_cut`). :attr:`rows`
        is these tables laid end to end (no copy). Empty when :attr:`rows` is None
    :ivar cut_counts: each cut :attr:`rows` files keys under and how many (:data:`CUT_COLUMN` and :data:`COUNT_COLUMN`),
        in the rows' order (sorted by cut), counted by the worker that sorted them: a cut's keys are a slice of
        :attr:`rows` (:func:`keys_of_cut`), taken with no row visited. A row a cut, never one a key; None when
        :attr:`rows` is None
    :ivar reached_at: :attr:`reached` with its place in the table's durable delta list: what the cut records
        (:attr:`recorded`); None when the keys are unknown (nothing is written for the table), or the cut waits
        unplaced (it records its token alone, as it stood)
    :ivar list_blocks_read: the list's blocks opened reading the range (``DeltaListRange.blocks_read``; both reads of
        a range cut short by a passing reason)
    :ivar stopped_why: why the range stopped at :attr:`stopped_by`: :data:`STOPPED_UNCONFIRMED` (the writer confirms
        it, or a later record supersedes it), :data:`STOPPED_FILE_UNREAD` (its file could not be read and was asked
        for: :attr:`asked`), or a passing reason of the list's (:data:`PASSING_REASONS`: the next pass reads on); None
        when not stopped
    :ivar asked: the writer's answer to the named ask for the unread file (``DeltaRecreateRequester.named_file``), as
        its text; None when none was asked
    :ivar clears: :attr:`prefixes` filed by cut and by the columns they name, a row a group, in the worker that read
        them: :data:`CUT_COLUMN` (a scope's code, the unscoped cut, the shared cut, or :data:`EVERY_CUT` for a
        prefix naming no scope), :data:`CLEARED_COLUMNS` and :data:`COUNT_COLUMN` (its prefixes). Group ``n``'s
        prefixes are the table ``<clears_named>c<n>`` of :attr:`MovedKeys.segment`, one a row, the key's first
        ``width`` columns typed as the files hold them (one width's slice of :attr:`prefixes`, the form
        ``write_version(cleared=)`` takes), lent to the writer where they are; the empty prefix (every row of the
        table) has none. A cut's groups are :func:`clears_of_cut`'s. None when none were cleared, or the keys are
        unknown
    :ivar clears_named: what :attr:`clears`' tables are named after in :attr:`MovedKeys.segment`; None with them
    :ivar prefix_cuts: the cut each of :attr:`prefixes` is filed under, in their rows' order, as :attr:`clears` files
        it: an Arrow string array (a few a commit, as :attr:`prefixes` are); None when none
    :ivar clears_unplaced: of :attr:`prefixes`, those naming a locator value (:attr:`MovedSource.locator`) but no scope whose
        scope neither the file (its writer named none, ``arrow_keys.PREFIX_SCOPE``) nor a key of the range says (a clear
        with no row of the locator value written back in the range): filed under
        :data:`EVERY_CUT`, as a prefix naming no locator value is. Counted (``CutUpdateCosts.clears_every_cut``)
    :ivar reason: why the keys are unknown, typed where it is decided: the list's final reason when it can never give
        the range (:data:`FINAL_REASONS`), 3tears ``DeltaRangeKeys.why`` for a record in it, or
        :attr:`UnknownReason.FILE_UNREAD` for a file the writer will never rebuild (:attr:`answered`). Set exactly when
        :attr:`verdict` is unknown; what every count and label of an unknown table is by
    :ivar answered: :attr:`asked` read once (``recreate_answers.recreate_answer``): the writer's typed outcome and its
        detail; None when none was asked
    :ivar decided_by: the record whose answer made the keys unknown (3tears ``DeltaRangeKeys.token``, or the unread
        file's record): what the pass's "nothing written" line names, so the next such failure names its record. None
        when known, or when the list's range itself decided it
    :ivar detail: when the list's read decided the keys unknown, that read as text for the log (3tears
        ``DeltaListRange.detail``: for ``list_behind_log``, the log walk's own reason, ``aged_out`` or
        ``record_dropped``, where it started, where the list ended, the writer's reach it trusted and where it was asked
        to reach); None otherwise. Never read for the reason (:attr:`reason`). Why (dev round 2, 2026-12-10): 612 cuts
        logged ``list_behind_log`` and nothing said which walk decided it
    :ivar keys_unread: the range read clears the whole table (a reset, its empty prefix filed under every cut the
        table's keys could name) and the read was asked for a caller writing a reset whole (``moved_keys(
        whole_on_reset=True)``): its files were read for their words and prefixes alone, no key (:attr:`rows` None,
        :attr:`key_rows_read` 0). Its verdict, reach, prefixes and the cuts its clears name are those of a read of
        every key; a prefix naming a locator value is filed with no key to place it (:attr:`clears_unplaced`). A cut
        writing the reset as a delta needs the keys: read the range again without ``whole_on_reset``
    :raises ValueError: when :attr:`reason` is set for known keys, or missing for unknown ones
    """

    source: MovedSource
    verdict: KeysVerdict
    why: str | None
    start: str
    upto: str
    reached: str
    stopped_by: str | None
    rows: pa.Table | None
    prefixes: pa.Table | None
    files_read: int
    key_rows_read: int
    cut_names: tuple[str, ...] = ()
    cut_counts: pa.Table | None = None
    reached_at: DeltaListPosition | None = None
    list_blocks_read: int = 0
    stopped_why: WaitReason | None = None
    asked: str | None = None
    clears: pa.Table | None = None
    clears_named: str | None = None
    prefix_cuts: pa.Array | None = None
    clears_unplaced: int = 0
    reason: UnknownReason | None = None
    answered: RecreateAnswer | None = None
    decided_by: str | None = None
    detail: str | None = None
    keys_unread: bool = False

    def __post_init__(self) -> None:
        """refuse a reason that does not match the verdict: an unknown table always carries its typed reason.

        :return: nothing
        :rtype: None
        :raises ValueError: when :attr:`reason` is set for known keys, or missing for unknown ones
        """
        if (self.reason is None) != (self.verdict is KeysVerdict.KNOWN):
            raise ValueError(f"{self.source.table}: keys {self.verdict.value} with reason {self.reason!r}")

    def names_of_cut(self, cut: str, *, every: bool = False) -> tuple[str, ...]:
        """the tables of :attr:`MovedKeys.segment` holding the keys a cut takes (:attr:`cut_names`), as
        :func:`keys_of_cut` takes them: the cut's own, for a scope's cut :data:`EVERY_SCOPE_CUT`'s, and for every cut
        but the shared one :data:`EVERY_CUT`'s; every one for a cut taking every key. Arrow compute over :attr:`cut_counts` (a row a cut), never a key.

        :param cut: a scope's value, or the source's unscoped or shared cut (:class:`CutRule`)
        :ptype cut: str
        :param every: the cut takes every key of the table (a set cut whole)
        :ptype every: bool
        :return: the tables' names, in :attr:`cut_counts`' order; empty when none, or the keys are unknown
        :rtype: tuple[str, ...]
        """
        if self.verdict is KeysVerdict.UNKNOWN or self.cut_counts is None or not self.cut_names:
            return ()
        if every:
            return self.cut_names
        return tuple(self.cut_names[int(at)] for at in _cuts_taken(self.cut_counts, cut, self.source.cuts))

    @property
    def recorded(self) -> str:
        """the position a cut advanced by these keys records for the table (:func:`position_text`): the token
        reached with its list place; the token alone when the keys are unknown.

        :return: the position, as the cut's listing records it
        :rtype: str
        """
        return self.reached if self.reached_at is None else position_text(self.reached_at)

    def cuts(self) -> pa.Array:
        """the cuts some key of the table moved in, sorted; :data:`EVERY_SCOPE_CUT` among them when a delete marker
        named no scope (every scope cut of the table takes it: :meth:`of_cut`).

        :return: the cuts' names, an Arrow string array (empty when none moved or the keys are unknown)
        :rtype: pyarrow.Array
        """
        if self.rows is None or self.cut_counts is None:
            return pa.array([], pa.string())
        return self.cut_counts.column(CUT_COLUMN).combine_chunks()

    def of_cut(self, cut: str) -> pa.Table | None:
        """the keys that moved in one cut, as :attr:`rows` holds them (:func:`keys_of_cut`: slices of the moved keys,
        no row visited).

        :param cut: a scope's value, or the source's unscoped or shared cut (:class:`CutRule`)
        :ptype cut: str
        :return: the cut's keys; None when the keys are unknown
        :rtype: pyarrow.Table | None
        """
        if self.verdict is KeysVerdict.UNKNOWN or self.rows is None or self.cut_counts is None:
            return None
        return keys_of_cut(self.rows, self.cut_counts, cut, self.source.cuts)


def keys_of_cut(rows: pa.Table, counts: pa.Table, cut: str, rule: CutRule) -> pa.Table:
    """the moved keys a cut takes (``rows`` as :attr:`MovedTable.rows` holds them, sorted by cut, and their
    :attr:`MovedTable.cut_counts`): those filed under it and, for a scope's cut, those filed under
    :data:`EVERY_SCOPE_CUT` (a delete marker that named no scope); for every cut but the shared one, those filed under
    :data:`EVERY_CUT` (a source filed under every cut, :attr:`MovedSource.every_cut`); the shared cut takes its own alone.
    Zero-copy slices of the moved keys: the work is over ``counts`` (a row a cut, at most the scopes, the unscoped and
    shared cuts and :data:`EVERY_SCOPE_CUT`), never a row of the keys, so it may run where the caller is.

    :param rows: the moved keys, with :data:`CUT_COLUMN`, sorted by it
    :ptype rows: pyarrow.Table
    :param counts: each cut's count of keys, in the rows' order (:attr:`MovedTable.cut_counts`)
    :ptype counts: pyarrow.Table
    :param cut: a scope's value, or the rule's unscoped or shared cut
    :ptype cut: str
    :param rule: how the table's keys were filed under cuts
    :ptype rule: CutRule
    :return: the cut's keys
    :rtype: pyarrow.Table
    """
    sizes = np.asarray(counts.column(COUNT_COLUMN).to_numpy(), dtype=np.int64)
    starts = np.concatenate(([0], np.cumsum(sizes)[:-1]))
    pieces = [rows.slice(int(starts[at]), int(sizes[at])) for at in _cuts_taken(counts, cut, rule)]
    if not pieces:
        return rows.slice(0, 0)
    return pieces[0] if len(pieces) == 1 else pa.concat_tables(pieces)


def _cuts_taken(counts: pa.Table, cut: str, rule: CutRule) -> npt.NDArray[np.int64]:
    """the places among a table's cut counts (:attr:`MovedTable.cut_counts`) of the cuts whose keys ``cut`` takes: its
    own; for a scope's cut, :data:`EVERY_SCOPE_CUT`'s; for every cut but the shared one, :data:`EVERY_CUT`'s (only a
    source filed under every cut files keys there). Arrow compute over the counts, a row a cut."""
    filed = counts.column(CUT_COLUMN)
    mine = pc.equal(filed, pa.scalar(cut, pa.string()))
    if cut not in (rule.unscoped, rule.shared):
        mine = pc.or_(mine, pc.equal(filed, pa.scalar(EVERY_SCOPE_CUT, pa.string())))
    if cut != rule.shared:
        mine = pc.or_(mine, pc.equal(filed, pa.scalar(EVERY_CUT, pa.string())))
    return np.flatnonzero(np.asarray(mine.to_numpy(zero_copy_only=False), dtype=bool)).astype(np.int64)


def clears_of_cut(clears: pa.Table, cut: str, rule: CutRule, *, every: bool = False) -> npt.NDArray[np.int64]:
    """the groups of a table's cleared prefixes a cut takes (:attr:`MovedTable.clears`), by their place: those filed
    under it and, for a scope's cut or the unscoped cut, those naming no scope (:data:`EVERY_CUT`); every one for a
    cut taking every key (a set cut whole). A shared table's are filed under the shared cut and a table of no
    scope's under the unscoped cut alone, so no other cut takes them; the shared cut takes its own alone (it holds
    the shared tables' rows, none of a table filed by scope). Arrow compute over the groups (a row a cut and shape),
    never a prefix.

    :param clears: a table's filed prefixes
    :ptype clears: pyarrow.Table
    :param cut: a scope's value, or the rule's unscoped or shared cut
    :ptype cut: str
    :param rule: how the table's prefixes were filed under cuts
    :ptype rule: CutRule
    :param every: the cut takes every key of the table (a set cut whole)
    :ptype every: bool
    :return: the places of the groups it takes, in order
    :rtype: numpy.ndarray
    """
    filed = clears.column(CUT_COLUMN)
    mine = pc.equal(filed, pa.scalar(cut, pa.string()))
    if every:
        mine = pc.is_valid(filed)
    elif cut != rule.shared:
        mine = pc.or_(mine, pc.equal(filed, pa.scalar(EVERY_CUT, pa.string())))
    return np.flatnonzero(np.asarray(mine.to_numpy(zero_copy_only=False), dtype=bool)).astype(np.int64)


def _prefix_cuts(prefixes: pa.Table, source: MovedSource, keys: pa.Table | None) -> tuple[pa.Array, pa.Array]:
    """the cut each cleared prefix is filed under, as :func:`_with_cuts` files a key: a shared table's under
    the shared cut; a source every cut reads' under :data:`EVERY_CUT` (:attr:`MovedSource.every_cut`); a table of no
    scope's under the unscoped cut; a prefix naming the scope under that scope
    (the unscoped cut's own value is the unscoped cut); for a table keyed without its scope, one its writer cleared in
    a scope under that scope (the file's word, ``arrow_keys.PREFIX_SCOPE``: :func:`_cleared_in`); one naming a locator
    value (:attr:`MovedSource.locator`) and no scope under the locator value's
    cut when the range's own keys say it (:func:`_located_cuts`); every other under :data:`EVERY_CUT`. Arrow compute
    over the typed prefixes (a column is named by a prefix when its place in the key is under the prefix's width,
    :func:`_named_by`) and the range's distinct keys (``keys``, :func:`_distinct`'s; None for none).

    **Why the file's scope** (the owner's decision, 2026-12-03): a race cleared with nothing written back has no key
    in the range to place it, so it went to every cut (52 files at night size for one race). The writer names the
    scope where it clears, the file carries it, and it is read here off the prefixes already read: the clear goes to
    one cut, nothing more read.

    :return: each prefix's cut, and whether it names a locator value whose scope the keys do not say (filed every cut)
    """
    count = prefixes.num_rows
    nowhere = pa.repeat(pa.scalar(False, pa.bool_()), count)
    if source.shared or source.every_cut:
        # a shared table's clears go to the shared cut; a source every cut reads files its clears where its keys go,
        # every cut but the shared one (:attr:`MovedSource.every_cut`)
        whole = source.cuts.shared if source.shared else EVERY_CUT
        return pa.repeat(pa.scalar(whole, pa.string()), count), nowhere
    if source.scope_column is None:
        return pa.repeat(pa.scalar(source.cuts.unscoped, pa.string()), count), nowhere
    # a scope named the unscoped cut's own value is the unscoped cut's by its name (the unscoped cut); a table keyed
    # without its scope: the scope its writer cleared the prefix in, off the file
    named = pc.coalesce(_named_by(prefixes, source, source.scope_column), _cleared_in(prefixes))
    if source.locator is None or source.locator not in source.key:
        filed: pa.Array = pc.fill_null(named, pa.scalar(EVERY_CUT, pa.string()))
        return filed, nowhere
    located = _named_by(prefixes, source, source.locator)
    placed = pc.coalesce(named, _located_cuts(located, source, keys))
    # a prefix naming a locator value and no scope whose scope no key of the range says: every cut, counted
    unplaced: pa.Array = pc.and_(pc.is_null(placed), pc.is_valid(located))
    return pc.fill_null(placed, pa.scalar(EVERY_CUT, pa.string())), unplaced


def _cleared_in(prefixes: pa.Table) -> pa.Array:
    """each prefix's scope as its writer named it in the file (``arrow_keys.PREFIX_SCOPE``, 3tears
    ``DeltaKeyRows.prefixes`` of a table keyed without its scope), as text; null where it named none, and every one
    for prefixes carrying no scope. Read off the prefixes already read: no row, no file more."""
    if PREFIX_SCOPE not in prefixes.column_names:
        return pa.nulls(prefixes.num_rows, pa.string())
    said: pa.Array = pc.cast(prefixes[PREFIX_SCOPE], pa.string()).combine_chunks()
    return said


def _named_by(prefixes: pa.Table, source: MovedSource, column: str) -> pa.Array:
    """each prefix's value of a key column as text, null where the prefix does not name it: its place in the key is
    not under the prefix's width (``arrow_keys.PREFIX_WIDTH``; the width says it, never a null), or it is no key
    column. Arrow compute over the prefixes."""
    if column not in source.key:
        return pa.nulls(prefixes.num_rows, pa.string())
    at = source.key.index(column)
    values = pc.cast(prefixes[column], pa.string()).combine_chunks()
    named = pc.greater(prefixes[PREFIX_WIDTH], pa.scalar(at, pa.int32())).combine_chunks()
    held: pa.Array = pc.if_else(named, values, pa.nulls(prefixes.num_rows, pa.string()))
    return held


def _located_cuts(located: pa.Array, source: MovedSource, keys: pa.Table | None) -> pa.Array:
    """each cleared prefix's locator value's cut, from the range's own keys (``keys``: one row a moved key and scope, filed by
    :func:`_with_cuts`); null for a prefix naming no locator value, or one whose locator value no key of the range files under exactly
    one cut.

    **Why it is exact.** A clear of a locator value removed every row the copy held under it, and a file-set cut holds a locator value's
    rows under the scope the copy held them in (``moved_rows``: a row is the cut's by its own scope). A locator value names one
    scope: the copy's locator places each locator value in one part (3tears ``Locator.extended`` refuses rows naming one locator value in
    two), and a product declares its locator-keyed tables on that rule ("the key column
    naming one scope"). So any key of the locator value in the range, written back after the clear or before it, names the
    scope every row of the locator value was held in, and that scope's cut (the unscoped cut's own value or none: the unscoped cut) is the one cut
    holding rows under the prefix. A locator value whose keys in the range name two cuts breaks the rule and is filed every cut,
    as one no key names; a delete marker of unknown scope (:data:`EVERY_SCOPE_CUT`) says no scope and is not counted.

    **What it costs**: one group-by over the range's distinct keys (the change's size, already in this worker) and
    one hash lookup a prefix; nothing of the copy or any file is read. A clear with no key of its locator value in the range
    (nothing written back) cannot be placed this way: the copy no longer holds the locator value's rows. 3tears' locator read
    (``KeyedRead(located=True)``) answers a value's part at one version, the pass's; the version the cut advances from,
    whose locator surely held the locator value, is not held by the pass (only the copy's version at the position reached is
    leased, and a superseded version nobody holds is retired at once). Such a clear is placed by the scope its writer
    named in the file (:func:`_cleared_in`, the owner's decision of 2026-12-03); only one whose writer named none is
    filed every cut and counted."""
    unknown = pa.nulls(len(located), pa.string())
    if keys is None or not keys.num_rows or source.locator is None:
        return unknown
    said = keys.filter(pc.not_equal(keys[CUT_COLUMN], pa.scalar(EVERY_SCOPE_CUT, pa.string())))
    if not said.num_rows:
        return unknown
    held = pa.table({_LOCATED: pc.cast(said[source.locator], pa.string()), CUT_COLUMN: said[CUT_COLUMN]})
    grouped = pa.TableGroupBy(held, [_LOCATED], use_threads=False).aggregate([(CUT_COLUMN, "min"), (CUT_COLUMN, "max")])
    one = pc.equal(grouped[f"{CUT_COLUMN}_min"], grouped[f"{CUT_COLUMN}_max"])
    values = grouped[_LOCATED].filter(one).combine_chunks()
    cuts = grouped[f"{CUT_COLUMN}_min"].filter(one).combine_chunks()
    found: pa.Array = cuts.take(pc.index_in(located, value_set=values))
    return found


@dataclass(frozen=True, slots=True)
class _Filed:
    """a table's cleared prefixes filed (:func:`_filed_clears`).

    :ivar clears: the groups (:attr:`MovedTable.clears`); None for none
    :ivar tables: each group's prefixes, by its name in the walk (``c<n>``): one width's, its key columns alone
    :ivar cuts: each prefix's cut, in their order (:attr:`MovedTable.prefix_cuts`); None for none
    :ivar unplaced: the prefixes naming a locator value whose scope no key of the range says (:attr:`MovedTable.clears_unplaced`)
    """

    clears: pa.Table | None
    tables: dict[str, pa.Table]
    cuts: pa.Array | None = None
    unplaced: int = 0


def _filed_clears(prefixes: pa.Table | None, source: MovedSource, keys: pa.Table | None) -> _Filed:
    """a table's cleared prefixes filed by cut and by width (:attr:`MovedTable.clears`, a row a group), and each
    group's prefixes as one width's table (the key's first ``width`` columns, typed as the files hold them: what
    ``write_version(cleared=)`` takes), one prefix a row, named ``c<n>`` after its group's place, to write beside the
    keys; the empty prefix's group has none. A prefix naming a locator value is filed under the locator value's cut when the range's own
    keys (``keys``) say it (:func:`_located_cuts`).

    The prefixes are 3tears' typed table (``DeltaKeyRows.prefixes``, ``arrow_keys.prefix_table_schema``): every step
    is Arrow compute over it, a group-by over the cut and the width, a take and a select a group. A few a commit (a
    scope's part, a run's markers, a reset)."""
    if prefixes is None or not prefixes.num_rows:
        return _Filed(None, {})
    cuts, unplaced = _prefix_cuts(prefixes, source, keys)
    shapes = pa.table(
        {
            CUT_COLUMN: cuts,
            PREFIX_WIDTH: prefixes.column(PREFIX_WIDTH),
            _ROW: pa.array(np.arange(prefixes.num_rows), pa.int64()),
        }
    )
    groups = pa.TableGroupBy(shapes, [CUT_COLUMN, PREFIX_WIDTH], use_threads=False).aggregate([(_ROW, "list")])
    rows = groups.column(f"{_ROW}_list").combine_chunks()
    widths = np.asarray(groups.column(PREFIX_WIDTH).to_numpy(zero_copy_only=False), dtype=np.int64)
    tables: dict[str, pa.Table] = {}
    spelled: list[str] = []
    for at in range(groups.num_rows):
        shape = list(source.key[: int(widths[at])])
        spelled.append(",".join(shape))
        if shape:
            tables[f"c{at}"] = prefixes.take(rows[at].values).select(shape)
    filed = pa.table(
        {
            CUT_COLUMN: groups.column(CUT_COLUMN),
            CLEARED_COLUMNS: pa.array(spelled, pa.string()),
            COUNT_COLUMN: pc.cast(pc.list_value_length(rows), pa.int64()),
        }
    )
    placed = int(np.count_nonzero(np.asarray(unplaced.to_numpy(zero_copy_only=False), dtype=bool)))
    return _Filed(filed, tables, cuts.combine_chunks() if isinstance(cuts, pa.ChunkedArray) else cuts, placed)


def _cut_counts(rows: pa.Table) -> pa.Table:
    """each cut's count of keys in rows sorted by cut, in their order (:data:`CUT_COLUMN`, :data:`COUNT_COLUMN`): a
    row a cut, never one a key. Arrow compute over the cut column alone."""
    counted = pc.value_counts(rows[CUT_COLUMN])
    return pa.table({CUT_COLUMN: counted.field("values"), COUNT_COLUMN: pc.cast(counted.field("counts"), pa.int64())})


@dataclass(frozen=True, slots=True)
class MovedKeys:
    """every source table's moves in the range read, and the job's segment its rows are mapped from.

    The rows are the worker's result files, mapped (:class:`~threetears.core.shared_arrow.MappedSegment`): a table
    kept past :meth:`MappedSegment.close` keeps its files, and the segment can be lent to the next job as it stands
    (``MappedSegment.lend``). The caller closes the segment (on a thread, as every segment is closed: it sweeps the
    store's directory) once nothing more is lent from it.

    :ivar tables: each source table's moves, by its name, in the order given
    :ivar segment: the job's result; None when no file was read (no job ran)
    :ivar list_costs: what each worker job reading the durable delta lists cost (3tears ``DeltaListAt.costs`` of each
        full's token placed, then ``DeltaListRange.costs`` of each range read), as 3tears measured it in the list
        worker; empty when no list was read
    :ivar kept: the segment is the pass's walks' (:class:`RangeWalks`: it holds a range's walk the pass's later reads
        are lent) and is closed with them, never by the caller; False (the default) leaves it the caller's to close
    """

    tables: Mapping[str, MovedTable]
    segment: MappedSegment | None
    list_costs: tuple[JobCost, ...] = ()
    kept: bool = False

    @property
    def files_read(self) -> int:
        """delta files read across the tables.

        :return: the count
        :rtype: int
        """
        return sum(table.files_read for table in self.tables.values())

    @property
    def key_rows_read(self) -> int:
        """rows and delete markers read across the tables' files.

        :return: the count
        :rtype: int
        """
        return sum(table.key_rows_read for table in self.tables.values())

    @property
    def list_blocks_read(self) -> int:
        """durable delta list blocks opened across the tables.

        :return: the count
        :rtype: int
        """
        return sum(table.list_blocks_read for table in self.tables.values())

    @property
    def keys_unread(self) -> bool:
        """whether a table's keys were left unread for its reset (:attr:`MovedTable.keys_unread`).

        :return: whether any was
        :rtype: bool
        """
        return any(table.keys_unread for table in self.tables.values())


class JobPool(Protocol):
    """what submits a job to the pod's worker processes: 3tears ``SharedArrowPool`` (``ComputeWorkers``' pool)."""

    def run(
        self,
        job: Callable[..., Any],
        *args: Any,
        read: bool | str = ...,
        result_pieces: int | None = ...,
        tables: Mapping[str, Any] | None = ...,
        result_grow_to: int | None = ...,
    ) -> Awaitable[JobResult]:
        """run ``job(context, *args)`` in a worker; its result tables mapped back.

        :param job: the job, a module function
        :ptype job: Callable[..., Any]
        :param args: its arguments after the context
        :ptype args: Any
        :param read: the copy version it maps; False for none
        :ptype read: bool | str
        :param result_pieces: its result written in pieces of at most this many bytes
        :ptype result_pieces: int | None
        :param tables: tables handed to it (``SharedArrowStore.hand``: written on a thread, mapped in the worker as
            ``context.tables``); None for none
        :ptype tables: Mapping[str, Any] | None
        :param result_grow_to: the most one piece may grow to for a file of its own (``result_grow_to``); None for
            no growth: a caller sizes its first piece to what it expects and grows past it as it writes
        :ptype result_grow_to: int | None
        :return: its value and result
        :rtype: Awaitable[JobResult]
        """
        ...


class FileAsk(Protocol):
    """what asks the writer to rebuild one named delta file: 3tears ``DeltaRecreateRequester``."""

    def named_file(self, table: str, file: str, token: str) -> Awaitable[str]:
        """ask once that the writer rebuild the file ``token``'s record names (3tears
        ``DeltaRecreateRequester.named_file``).

        :param table: the table
        :ptype table: str
        :param file: the file's name, as the record names it
        :ptype file: str
        :param token: the record's epoch
        :ptype token: str
        :return: the writer's answer
        :rtype: Awaitable[str]
        """
        ...


# -- the range read from the durable list: what to walk, and what is decided before any file -------------------------


def _decided(
    reached: str, why: str | None, at: DeltaListPosition | None = None, blocks: int = 0, detail: str | None = None
) -> TableWalk:
    """a table's walk decided with no file read: ``why`` the list's word for why its keys are unknown, typed here;
    ``detail`` the list's read as text for the log (3tears ``DeltaListRange.detail``), when it gave one."""
    return TableWalk(
        reached=reached,
        stopped_by=None,
        files_read=0,
        key_rows_read=0,
        prefixes=None,
        why=None if why is None else _unknown_reason(why),
        reached_at=at if why is None else None,
        list_blocks_read=blocks,
        word=why,
        detail=detail,
    )


def _waiting(
    reached: str, at: DeltaListPosition | None, reason: WaitReason, missing: str | None, blocks: int = 0
) -> TableWalk:
    """a table's walk that waits where the cut stands, with no file read: a passing reason (:data:`PASSING_REASONS`)
    met before any record the list holds past the cut."""
    return TableWalk(
        reached=reached,
        stopped_by=missing,
        files_read=0,
        key_rows_read=0,
        prefixes=None,
        why=None,
        reached_at=at,
        list_blocks_read=blocks,
        stopped_why=reason,
    )


async def _placed(
    reader: EpochChangeReader, root: Path, table: str, recorded: str, workers: ProcessWorkers
) -> tuple[DeltaListPosition | str, tuple[JobCost, ...], str | None]:
    """where a cut stands in a table's durable list: the place it records (a delta's), or for a token alone (a full's)
    the place 3tears finds for it once (``delta_list_position``: by name, about ``log2(blocks)`` block reads); or the
    list's reason there is none (``no_list``, ``list_not_started``, ``before_list``, ``list_gap``, ``thinned``,
    ``list_behind_log``, or the log walk's own, ``record_missing`` (the log moved), for a token past the list's newest
    entry); and what
    the search's worker jobs cost (``DeltaListAt.costs``: none for a recorded place); and the search's walk as text
    for the log where it found none (``DeltaListAt.detail``)."""
    token, at = listed_at(recorded)
    placed: tuple[DeltaListPosition | str, tuple[JobCost, ...], str | None] = (at or "no_list", (), None)
    if at is None:
        found = await delta_list_position(reader, root, table, token, workers=workers)
        where = found.position if found.position is not None else found.reason or "no_list"
        placed = (where, found.costs, found.detail)
    return placed


async def plan_reads(
    reader: EpochChangeReader,
    sources: Sequence[MovedSource],
    start: Mapping[str, str],
    upto: Mapping[str, str],
    root: Path | str,
    *,
    workers: ProcessWorkers,
    whole_on_reset: bool = False,
) -> tuple[dict[str, TableRead | TableWalk], tuple[JobCost, ...]]:
    """each table's range read from its durable delta list once, by the cut's list position (3tears
    ``delta_file_ranges_at``: the list's blocks by name, then the log by key for what the list has not reached): the
    range for the worker to walk, or the table's walk when it is decided with no file read (a new incarnation; a range
    the list can never give, by its final reason; a range of no record, among them an empty span, a position at or past
    the token it reads up to, known with no list read, so a table lifted to exactly ``upto`` has no key; a wait where
    the cut stands).

    A range the list cannot give *yet* (a passing reason, :data:`PASSING_REASONS`) is walked up to the last position
    the list or log holds before the first missing record (the reason's ``first_missing``): that part is 3tears'
    answer's own (``DeltaListRange.held``, read with the range, its blocks opened once), the cut advances that far and
    the next pass reads on. A cut not placed yet for such a reason, or with nothing held past it, waits where it
    stands.

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param sources: the set's source tables
    :ptype sources: Sequence[MovedSource]
    :param start: each table's position the cut stands at, as it records it (``{incarnation}:{N}@{K}``, or a token
        alone: :func:`listed_at`); the range starts after it
    :ptype start: Mapping[str, str]
    :param upto: each table's position the pod's copy holds, a token
    :ptype upto: Mapping[str, str]
    :param root: the delta files' root (3tears ``delta_files_root``), which holds the lists
    :ptype root: Path | str
    :param workers: the process workers the list's blocks are read in
    :ptype workers: ProcessWorkers
    :param whole_on_reset: the caller writes a reset whole: a range whose list names a reset is walked for its
        files' words first (:attr:`TableRead.whole_on_reset`, read off the records the list's blocks already gave)
    :ptype whole_on_reset: bool
    :return: table -> its range to walk, or its walk; and what each worker job reading the lists cost, as 3tears
        measured it (each place found, then each range read: ``DeltaListAt.costs``, ``DeltaListRange.costs``; a range's
        ``held`` part carries none, its job counted on the range)
    :rtype: tuple[dict[str, TableRead | TableWalk], tuple[JobCost, ...]]
    :raises KeyError: when a table has no position
    :raises GenerationUnavailableError: when the log cannot be read
    :raises DeltaListMismatchError: when a list disagrees with the cut's position (never a guess)
    """
    planned, costs = await _plan_reads(
        reader, sources, start, upto, root, workers=workers, whole_on_reset=whole_on_reset
    )
    # WHY (cobalt dev 2026-12-16, after the reset of enr_election_night/2026_12_22): three geography tables had no
    # write since the reset, so their positions stayed at :945032/:945033 while every other table's moved to :13485xx,
    # below their lists the reset began again. Every pass answered them ``before_list``, failing 746 of 767 cuts at
    # every move, and the settle made the same too-low place again from the cuts' own files: for good. A table answered
    # ``before_list`` whose data the writer's data mark vouches unchanged since its position is lifted to where that
    # mark vouches and planned again from there (:func:`lifted_by_data_marks`); one the mark cannot vouch for stays
    # ``before_list``, loud, as before. Read only on this path: one manifest read for the read's quiet tables
    quiet = {
        table: (listed_at(start[table])[0], upto[table])
        for table, walk in planned.items()
        if isinstance(walk, TableWalk) and walk.why is UnknownReason.BEFORE_LIST
    }
    lifted = await lifted_by_data_marks(root, workers, quiet) if quiet else {}
    if lifted:
        again, more = await _plan_reads(
            reader,
            [source for source in sources if source.table in lifted],
            {**start, **lifted},
            upto,
            root,
            workers=workers,
            whole_on_reset=whole_on_reset,
        )
        planned, costs = {**planned, **again}, (*costs, *more)
    return planned, costs


async def lifted_by_data_marks(
    root: Path | str, workers: ProcessWorkers, spans: Mapping[str, tuple[str, str]]
) -> dict[str, str]:
    """of tables whose position stands before their durable list (``before_list``), each one the writer's data mark in
    the current full vouches unchanged since its position, with the token it may stand at instead: the full's floor
    for the table, or ``upto`` where the floor is past it. A table the mark cannot vouch for is left out, and stays
    ``before_list`` with its caller.

    The marks compared (``volume_fulls.full_data_marks``, the same pair a full's quiet check reads,
    ``cut_updates._past_the_data_marks``): the full's floor ``F`` for the table (every record of it at or before ``F``
    is in the full) and its data mark ``D`` for that very floor (``FullTable.data_at``: the table's newest record that
    is not quiet-time cleanup's own delete, at or before ``F``, as the writer knew it when it set ``F``). With the
    position's token ``S`` and ``upto`` ``E``, the table is vouched when ``S``, ``E``, ``F`` and ``D`` are of one
    incarnation, ``D <= S`` and ``S < F``: no record of the table that changes a row a reader sees lies in ``(S, F]``,
    so a cut at ``S`` holds the same rows as at ``min(F, E)``, and its keys there are those read on from that token
    (none when it is ``E``). A reset or an emptying of the table is a record of its own, so it moves ``D`` past ``S``
    and is never vouched. No full, no mark for that floor (an older writer, a rebuild, a recovery), a floor not past
    ``S``, or another incarnation: nothing vouched, never "unchanged" without the writer's word for it.

    Reads, by name: the current full manifest once, in a worker that hands back each asked table's floor and mark
    alone (tens of bytes a table, nothing that grows with rows or the span). Rows touched: none.

    :param root: the delta files' root, which holds the fulls
    :ptype root: Path | str
    :param workers: the process workers the manifest is read in
    :ptype workers: ProcessWorkers
    :param spans: per table answered ``before_list``, its position's token and the token it reads up to
    :ptype spans: Mapping[str, tuple[str, str]]
    :return: per vouched table, the token it may stand at
    :rtype: dict[str, str]
    """
    names = tuple(spans)
    marks = await workers.run(full_data_marks, str(root), names)
    lifted: dict[str, str] = {}  # function-local
    for table, (floor, data) in zip(names, marks, strict=True):
        at, upto = spans[table]
        token = _vouched(at, upto, floor, data)
        if token is None:
            continue
        lifted[table] = token
        _QUIET_LIFTED.labels(table=table).inc()
        log.info(
            "moved keys: a table's position stood before its restarted list and the writer's data mark vouches its "
            "data unchanged since; lifted",
            extra={"extra_data": {"table": table, "position": at, "lifted": token, "floor": floor, "data": data}},
        )
    return lifted


def _vouched(at: str, upto: str, floor: str | None, data: str | None) -> str | None:
    """the token a position ``at`` may be lifted to by the full's ``floor`` and data mark ``data``
    (:func:`lifted_by_data_marks`); None when they do not vouch for it."""
    start, end = split_generation_token(at), split_generation_token(upto)
    full = None if floor is None else split_generation_token(floor)
    mark = None if data is None else split_generation_token(data)
    lift: str | None = None
    if (
        start is not None
        and end is not None
        and full is not None
        and mark is not None
        and start[0] == end[0] == full[0] == mark[0]
        and mark[1] <= start[1] < full[1]
    ):
        lift = upto if end[1] <= full[1] else floor
    return lift


async def _plan_reads(
    reader: EpochChangeReader,
    sources: Sequence[MovedSource],
    start: Mapping[str, str],
    upto: Mapping[str, str],
    root: Path | str,
    *,
    workers: ProcessWorkers,
    whole_on_reset: bool,
) -> tuple[dict[str, TableRead | TableWalk], tuple[JobCost, ...]]:
    """:func:`plan_reads` from the given positions, no table lifted. A table whose position is at or past the token it
    reads up to (:func:`_empty`) is known with no key, its list unread."""
    base = Path(root)
    planned: dict[str, TableRead | TableWalk] = {}
    asked: dict[str, tuple[DeltaListPosition, str]] = {}
    tables = [source.table for source in sources]
    read = [table for table in tables if not _apart(start, upto, table) and not _empty(start, upto, table)]
    places = await asyncio.gather(*(_placed(reader, base, table, start[table], workers) for table in read))
    costs = [cost for _at, costed, _detail in places for cost in costed]
    placed = iter((at, detail) for at, _costed, detail in places)
    for table in tables:
        end = upto[table]
        if _empty(start, upto, table):
            # WHY (cobalt dev 2026-12-16): quiet geography tables stood at the very token the copy holds them at
            # (945032), before their restarted lists; the span was empty, yet the list was asked and answered
            # ``before_list``, the data-mark lift went to that same token and was asked again: unknown forever, every
            # cut reading them failed at every move. Nothing moves in an empty span: known, no key, no list read
            planned[table] = _decided(end, None, listed_at(start[table])[1])
            continue
        if _apart(start, upto, table):
            # a new incarnation, and the cut records no list place to carry over: no range spans the two
            planned[table] = _decided(end, "incarnation")
            continue
        at, detail = next(placed)
        if isinstance(at, str) and at in PASSING_REASONS:
            # the cut's token cannot be placed yet (past the list's newest entry and the log cannot count to it yet, or
            # its list not begun): it waits as it stands
            planned[table] = _waiting(listed_at(start[table])[0], None, WaitReason(at), None)
        elif isinstance(at, str):
            planned[table] = _decided(end, at, detail=detail)
        else:
            asked[table] = (at, end)
    found: tuple[DeltaListRange, ...] = await delta_file_ranges_at(reader, base, asked, workers=workers)
    by_source = {source.table: source for source in sources}
    for listed in found:
        costs.extend(listed.costs)
        span = listed.span
        reason = span.reason or span.outcome
        if span.outcome != "complete" and reason in PASSING_REASONS:
            after = asked[span.table][0]
            missing = span.first_missing or span.upto
            # the part before the stop, already read with the range (3tears DeltaListRange.held): each block once
            held = listed.held
            if held is None or not held.span.records or held.reached is None:
                # nothing held past the cut: it waits where it stands
                planned[span.table] = _waiting(after.token, after, WaitReason(reason), missing, listed.blocks_read)
            else:
                planned[span.table] = TableRead(
                    source=by_source[span.table],
                    span=held.span,
                    start_at=after,
                    upto_at=held.reached,
                    blocks_read=listed.blocks_read + held.blocks_read,
                    waits=WaitReason(reason),
                    waits_at=missing,
                    whole_on_reset=whole_on_reset and _names_a_reset(held.span),
                )
        elif span.outcome != "complete":
            # the list can never give the range as things stand: its typed reason, never an age
            planned[span.table] = _decided(span.upto, reason, blocks=listed.blocks_read, detail=listed.detail)
        else:
            planned[span.table] = _planned(by_source[span.table], listed, asked[span.table][0], whole_on_reset)
    return planned, tuple(costs)


def _planned(
    source: MovedSource, listed: DeltaListRange, after: DeltaListPosition, whole_on_reset: bool
) -> TableRead | TableWalk:
    """a complete range: the worker's to walk, or decided when it holds no record."""
    span = listed.span
    if not span.records or listed.reached is None:
        return _decided(span.upto, None, listed.reached, listed.blocks_read)
    return TableRead(
        source=source,
        span=span,
        start_at=after,
        upto_at=listed.reached,
        blocks_read=listed.blocks_read,
        whole_on_reset=whole_on_reset and _names_a_reset(span),
    )


def _names_a_reset(span: DeltaFileRange) -> bool:
    """whether the list names a reset among the range's records (the entry's ``reset``, written at the fold from
    the record: ``delta_list._delta_list_entry``): read off the records the range read already holds, no file."""
    return any(record.reset for record in span.records)


def _empty(start: Mapping[str, str], upto: Mapping[str, str], table: str) -> bool:
    """whether a cut's position is at or past the token it reads up to, of one incarnation (``RecordedPosition.covers``:
    counts compare only within one): no record lies in the span, so no key can have moved. Positions of different
    incarnations are never empty here (:func:`_apart`, or 3tears' carry onto a restored log, decides them)."""
    return RecordedPosition.parse(start[table]).covers(RecordedPosition.parse(upto[table]))


def _apart(start: Mapping[str, str], upto: Mapping[str, str], table: str) -> bool:
    """whether a cut's position and the copy's are of different incarnations and the cut records a token alone: no
    range spans them. A cut that records its list place is given to 3tears, which carries it onto a log restored from
    its own once the restore's label vouches for it, answers ``log_restoring`` (a wait) while the restore runs, and
    ``incarnation`` (final) otherwise (``delta_list``, "Across a restore")."""
    held = RecordedPosition.parse(start[table])
    return held.place is None and not held.same_incarnation(RecordedPosition.parse(upto[table]))


# -- the worker's walk: each record's file read for its keys, each record judged by 3tears' rule ----------------------


def _read_file(
    root: Path, file: str, source: MovedSource, read: Callable[..., DeltaKeyRows] = read_delta_key_rows
) -> DeltaKeyRows | None:
    """one delta file's keys, scopes and delete flags (``read``: :func:`read_delta_key_rows`; or its words and prefixes
    alone, ``read_delta_file_facts``, which refuses the same files); None when it is gone or unreadable (3tears' rule
    then answers ``file_unread`` for its record: the range stops there and the file is asked for by name).

    :raises DeltaKeyMismatchError: (a ``ValueError``) when the file's key is not the table's declared key (a
        definition that does not match the writer: raised, never answered as unknown keys)
    """
    found: DeltaKeyRows | None = None
    try:
        found = read(root / file, state_column=source.scope_column, table=source.table)
    except (FileNotFoundError, DeltaFileUnreadableError) as exc:
        log.warning(
            "moved keys: a delta file in range could not be read; it is asked for, and read on the next pass",
            extra={"extra_data": {"table": source.table, "file": file, "error": f"{type(exc).__name__}: {exc}"}},
        )
    if found is not None and tuple(found.key) != tuple(source.key):
        raise DeltaKeyMismatchError(source.table, file, tuple(found.key), tuple(source.key))
    return found


def _with_unknown(read: DeltaKeyRows) -> pa.Table:
    """a file's key rows with 3tears' word on each row's scope beside them (:data:`_SCOPE_UNKNOWN`: a delete marker
    whose scope the file does not hold, ``DeltaKeyRows.state_unknown``); the rows alone when no scope column was
    read."""
    rows: pa.Table = read.rows
    if read.state_unknown is None:
        return rows
    return rows.append_column(pa.field(_SCOPE_UNKNOWN, pa.bool_(), nullable=False), read.state_unknown)


def _with_cuts(rows: pa.Table, source: MovedSource) -> pa.Table:
    """each moved key's cut, as a column: a shared table's every key under the shared cut; a row with no scope or
    one held under the unscoped cut's own value under the unscoped cut, except a delete marker whose scope the file does not hold
    (3tears' ``state_unknown``, :data:`_SCOPE_UNKNOWN`) under :data:`EVERY_SCOPE_CUT`; every other under its scope. A
    source filed under every cut (:attr:`MovedSource.every_cut`): every key under :data:`EVERY_CUT`, upserts and
    deletes alike. Arrow compute, no row visited."""
    if source.shared:
        cut = pa.repeat(pa.scalar(source.cuts.shared, pa.string()), rows.num_rows)
    elif source.every_cut:
        cut = pa.repeat(pa.scalar(EVERY_CUT, pa.string()), rows.num_rows)
    elif source.scope_column is None:
        cut = pa.repeat(pa.scalar(source.cuts.unscoped, pa.string()), rows.num_rows)
    else:
        scope = pc.cast(rows[source.scope_column], pa.string())
        unscoped = pc.or_kleene(pc.is_null(scope), pc.equal(scope, pa.scalar(source.cuts.unscoped, pa.string())))
        cut = pc.if_else(unscoped, pa.scalar(source.cuts.unscoped, pa.string()), scope)
        if _SCOPE_UNKNOWN in rows.column_names:
            cut = pc.if_else(rows[_SCOPE_UNKNOWN], pa.scalar(EVERY_SCOPE_CUT, pa.string()), cut)
    return rows.append_column(pa.field(CUT_COLUMN, pa.string(), nullable=False), cut)


def _grouped(source: MovedSource) -> list[str]:
    """the columns a moved key is one of: the key, and the scope column when it is not a key column."""
    grouped = list(source.key)
    if source.scope_column is not None and source.scope_column not in grouped:
        grouped.append(source.scope_column)
    return grouped


def _last_of_keys(rows: pa.Table, source: MovedSource) -> pa.Table:
    """one row a moved key and scope, in the order each first appears, its delete flag the key's last in ``rows``
    (files in commit order, a file's rows in the order written) and :data:`_SCOPE_UNKNOWN` (when read) whether any of
    its rows said so: the shape the rows came in, so it folds again with later rows to the same answer as all the rows
    at once ("last" and "any" are both kept by folding in order). Arrow compute over the key rows given, nothing else."""
    grouped = _grouped(source)
    carried = [DELETED_COLUMN, *([_SCOPE_UNKNOWN] if _SCOPE_UNKNOWN in rows.column_names else [])]
    # ordered: "last" needs the rows' order kept, so the group-by runs on one thread (the rows are the move's keys); a
    # key of unknown scope in any file of the range is of every scope. A null flag (a file that vouches for no flag,
    # :func:`_unvouched`) is a last word too: never skipped for an earlier one
    last = pa.TableGroupBy(rows, grouped, use_threads=False).aggregate(
        [
            (DELETED_COLUMN, "last", pc.ScalarAggregateOptions(skip_nulls=False)),
            *((_SCOPE_UNKNOWN, "any") for _ in carried[1:]),
        ]
    )
    held: pa.Table = last.rename_columns([*grouped, *carried]).select([*grouped, *carried])
    return held


def _distinct(rows: pa.Table, source: MovedSource) -> pa.Table:
    """one row a moved key and scope, its delete flag the key's last in the range (files in commit order, a file's
    rows in the order written), sorted by cut then key. Arrow compute over the key rows read (or the keys a walk
    folded them to, :func:`_last_of_keys`: the same answer), nothing else."""
    last = _one_scope_word(_last_of_keys(rows, source), source)
    cut = _with_cuts(last, source).select([*_grouped(source), DELETED_COLUMN, CUT_COLUMN])
    return cut.sort_by([(CUT_COLUMN, "ascending"), *((column, "ascending") for column in source.key)])


def _unvouched(rows: pa.Table, found: DeltaKeyRows) -> pa.Table:
    """a file's key rows with its delete flags null where the file vouches for none: a keys-only file (every row reads
    as written, no verdict), and one the writer wrote from L3 (recreated, or confirmed for a failed load request: its
    flags are L3's when it wrote them, which may be past the copy's position). A null flag is no word on whether the
    change wrote the key, so ``moved_rows`` never refuses an absent key by it (:class:`~threetears.core.collections.
    moved_rows.WrittenKeysAbsentError`). Arrow, the column replaced whole; the rows as they are for every other file."""
    vouched = rows
    if found.keys_only or found.recreated or found.confirmed:
        at = rows.schema.get_field_index(DELETED_COLUMN)
        vouched = rows.set_column(at, pa.field(DELETED_COLUMN, pa.bool_()), pa.nulls(rows.num_rows, pa.bool_()))
    return vouched


def _one_scope_word(rows: pa.Table, source: MovedSource) -> pa.Table:
    """the range's distinct keys (:func:`_last_of_keys`) with the delete flag null for a key of a table keyed without
    its scope that the range names under more than one scope (a scope of none, a delete marker's, among them). Such a
    key's last word under one scope says nothing of its word under another (the copy moved it to the scope it was last
    written in, and a later delete may name that scope alone), and the fold keeps no order across scopes, so no flag
    of it is a verdict. Every other table's flags as they are. Over the distinct keys: their codes
    (``arrow_keys.key_codes``), each code's count, one mask."""
    judged = rows
    if source.scope_column is not None and source.scope_column not in source.key and rows.num_rows:
        (codes,) = key_codes([rows], source.key)
        _distinct_codes, inverse, counts = np.unique(codes, return_inverse=True, return_counts=True)
        several = counts[inverse] > 1
        if several.any():
            flags = pc.if_else(pa.array(several), pa.nulls(rows.num_rows, pa.bool_()), rows[DELETED_COLUMN])
            at = rows.schema.get_field_index(DELETED_COLUMN)
            judged = rows.set_column(at, pa.field(DELETED_COLUMN, pa.bool_()), flags)
    return judged


def _walk_table(
    root: Path, read: TableRead, fold_rows: int = _FOLD_ROWS
) -> tuple[pa.Table | None, TableWalk, dict[str, pa.Table]]:
    """one table's range walked (:func:`_walk_range`) and its keys filed by its source's cuts (:func:`_filed_walk`):
    what one set's read of the range answers.

    :param root: the delta files' root
    :ptype root: Path
    :param read: the table and its range
    :ptype read: TableRead
    :param fold_rows: the key rows the walk lets wait before folding them
    :ptype fold_rows: int
    :return: its moved keys (None when unknown or none were taken), its walk, and its cleared prefixes' tables by
        their names in the walk (:attr:`TableWalk.clears`)
    :rtype: tuple[pyarrow.Table | None, TableWalk, dict[str, pyarrow.Table]]
    :raises DeltaKeyMismatchError: (a ``ValueError``) when a file's key is not the table's declared key
    """
    folded, walk = _walk_range(root, read, fold_rows)
    return _filed_walk(folded, walk, read.source)


def _stripped(found: DeltaKeyRows) -> DeltaKeyRows:
    """a file's read as 3tears' rule reads it (``delta_range_keys``: its flags and prefixes, never a row), its rows let
    go: what a walk keeps of a file once its rows are taken, so a later record naming the same file is judged as it
    was, and the walk holds no row of it."""
    return replace(found, rows=found.rows.schema.empty_table(), state_unknown=None)


def _walk_range(root: Path, read: TableRead, fold_rows: int = _FOLD_ROWS) -> tuple[pa.Table | None, TableWalk]:
    """one table's range walked (:func:`_walk_files`), each record's file read for its keys.

    **A reset written whole** (:attr:`TableRead.whole_on_reset`: the caller writes a reset whole and the list names a
    reset in the range). The files are read for their words alone first (``read_delta_file_facts``: the checksum,
    the metadata, no key column). When the files taken clear the whole table (:func:`_clears_whole`), no key is read
    (:attr:`TableWalk.keys_unread`): every cut the table's keys could name is named by the clear, and each is answered
    the reset or a table that cannot advance, neither of which reads a key (``cut_updates._read_and_write``).
    Otherwise (the walk stopped before the reset, or its clear is one scope's) the range is walked again reading the
    keys, as for any range: the answer a read of every key gives, at the cost of reading each file taken twice, in a
    range that names a reset alone. Whether the clear is whole is the source's filing (:func:`_clears_whole`), so
    such a walk is shared only with reads of the same source (:class:`_WalkKey`).
    WHY (dev replay, 2026-12-12): after a data reset each report set's one read decoded 15 to 17 million key rows of
    the range, about 45 s a pod a reset for each of 21 sets, and every cut was answered the reset.

    :param root: the delta files' root
    :ptype root: Path
    :param read: the table and its range
    :ptype read: TableRead
    :param fold_rows: the key rows the walk lets wait before folding them
    :ptype fold_rows: int
    :return: as :func:`_walk_files`; no keys (None) when they were left unread
    :rtype: tuple[pyarrow.Table | None, TableWalk]
    :raises DeltaKeyMismatchError: (a ``ValueError``) when a file's key is not the table's declared key
    """
    if read.whole_on_reset:
        _none, judged = _walk_files(root, read, fold_rows, read_delta_file_facts)
        if judged.why is None and _clears_whole(judged.prefixes, read.source):
            return None, replace(judged, keys_unread=True)
    return _walk_files(root, read, fold_rows, read_delta_key_rows)


def _walk_files(
    root: Path, read: TableRead, fold_rows: int, reader: Callable[..., DeltaKeyRows]
) -> tuple[pa.Table | None, TableWalk]:
    """one table's range walked oldest first: each record's file read for its keys alone (once, however many records
    name it), then the record judged by 3tears' rule (``delta_range_keys`` over that record alone: the rule's answer
    for a record depends on that record and its file's read, nothing before it), the first not known deciding. Known:
    the record's file is taken and the position reached is its. Wait: the range stops there (the design's partial
    progress, which the rule over the whole range cannot express). Unknown: the table's keys are unknown. A range the
    list cut short by a passing reason (:attr:`TableRead.waits`) that no record stopped stops at its end, the same way.

    The keys taken are folded as the walk goes (:func:`_last_of_keys`, module doc "Memory"): the rows waiting are
    folded into the distinct keys held once they reach ``fold_rows`` or the keys held, whichever is more. What
    this answers depends on the table, its key and scope column and the range alone, never on the set reading it, so
    one walk serves every set reading the same range (:class:`RangeWalks`); the cuts are :func:`_filed_walk`'s.

    :param root: the delta files' root
    :ptype root: Path
    :param read: the table and its range
    :ptype read: TableRead
    :param fold_rows: the key rows the walk lets wait before folding them
    :ptype fold_rows: int
    :param reader: each file's read: :func:`read_delta_key_rows`, or its words and prefixes alone
        (``read_delta_file_facts``, which refuses the same files and holds no row: no key is taken). 3tears' rule reads
        a file's words alone (confirmed, recreated, partial, its prefixes, a load's word and form), so either read
        judges every record alike
    :ptype reader: Callable[..., DeltaKeyRows]
    :return: the distinct keys taken, in the order each first appears, unsorted and filed under no cut
        (:func:`_last_of_keys`' shape; None when the keys are unknown or no file was taken), and the walk (its cleared
        prefixes, no cut, clear or count of a set's)
    :rtype: tuple[pyarrow.Table | None, TableWalk]
    :raises DeltaKeyMismatchError: (a ``ValueError``) when a file's key is not the table's declared key
    """
    source, span = read.source, read.span
    reads: dict[str, DeltaKeyRows] = {}
    tried: set[str] = set()
    taken: dict[str, None] = {}
    cleared: list[pa.Table] = []
    # the keys taken so far, folded, and the rows waiting to be folded into them (function-local, Arrow)
    held: pa.Table | None = None
    waiting: list[pa.Table] = []
    waiting_rows = 0
    held_most = 0
    key_rows = 0
    reached = span.after
    reached_at: DeltaListPosition | None = read.start_at
    stopped_by: str | None = None
    stopped_why: WaitReason | None = None
    unread: str | None = None
    why: str | None = None
    decided_by: str | None = None
    for record in span.records:
        skipped = record.superseded or record.cleanup
        found: DeltaKeyRows | None = None
        if record.file is not None and not skipped and record.file not in tried:
            tried.add(record.file)
            found = _read_file(root, record.file, source, reader)
            if found is not None:
                reads[record.file] = _stripped(found)
                key_rows += found.rows.num_rows
        answer = delta_range_keys(replace(span, records=(record,)), reads)
        if answer.outcome == "wait":
            # an owed file names its own reason (the owner writes it); every other wait is an unconfirmed record's
            stopped_why = WaitReason(answer.why) if answer.why in PASSING_REASONS else WaitReason.UNCONFIRMED
            stopped_by = record.token
            break
        if answer.outcome == "unknown" and answer.why == "file_unread" and record.file is not None:
            # asked for by name and read on the next pass (``moved_keys``): the range stops here, as at a wait
            stopped_by, stopped_why, unread = record.token, WaitReason.FILE_UNREAD, record.file
            break
        if answer.outcome == "unknown":
            why, decided_by = answer.why, answer.token
            break
        if record.file is not None and not skipped and record.file not in taken:
            # a file is taken at the record that read it: a known answer needs its read, and any other ends the walk
            assert found is not None, "a file is taken at the record that read it"
            taken[record.file] = None
            # the file's keys copied out as its distinct keys (the key columns alone), so its mapping, every column
            # of the file, is let go before the next file is read: a walk maps one file at a time
            piece = _last_of_keys(_unvouched(_with_unknown(found), found), source)
            waiting.append(piece)
            waiting_rows += piece.num_rows
            if found.prefixes.num_rows:
                cleared.append(found.prefixes)
            kept = 0 if held is None else held.num_rows
            held_most = max(held_most, kept + waiting_rows)
            if waiting_rows >= max(fold_rows, kept):
                held = _folded(held, waiting, source)
                waiting, waiting_rows = [], 0
        reached = record.token
        assert record.position is not None, "a record read from the durable list carries its position"
        reached_at = DeltaListPosition(token=record.token, position=record.position)
    if stopped_why is None:
        reached, reached_at = span.upto, read.upto_at
        if why is None and read.waits is not None:
            # the range was cut short at the list's last position by a passing reason: the cut reaches that far and
            # the next pass reads on from it
            stopped_by, stopped_why = read.waits_at, read.waits
    folded: pa.Table | None = None
    prefixes: pa.Table | None = None
    if why is None:
        folded = _folded(held, waiting, source) if taken else None
        prefixes = _distinct_prefixes(cleared)
    walk = TableWalk(
        reached=reached,
        stopped_by=stopped_by,
        files_read=len(reads),
        key_rows_read=key_rows,
        prefixes=prefixes,
        why=None if why is None else _unknown_reason(why),
        reached_at=reached_at if why is None else None,
        list_blocks_read=read.blocks_read,
        stopped_why=stopped_why,
        unread=unread,
        word=why,
        decided_by=decided_by,
        key_rows_held=held_most,
    )
    return folded, walk


def _clears_whole(prefixes: pa.Table | None, source: MovedSource) -> bool:
    """whether ``prefixes`` hold the empty prefix filed under every cut the table's keys can name: a shared table's
    under the shared cut, a table of no scope's under the unscoped cut, every other under :data:`EVERY_CUT` (every cut
    but the shared one, which holds no row of a table filed by scope). Such a clear names every cut a key of the table
    would (:func:`_with_cuts`: a key's own scope, the unscoped cut, :data:`EVERY_SCOPE_CUT`), so the keys name no cut
    more. An empty prefix its writer cleared in one scope (``arrow_keys.PREFIX_SCOPE``) is filed under that scope's cut
    alone and is not one. Arrow compute over the prefixes, a few a commit."""
    whole = False
    if prefixes is not None and prefixes.num_rows:
        cuts, _unplaced = _prefix_cuts(prefixes, source, None)
        if source.shared:
            every = source.cuts.shared
        elif source.scope_column is None and not source.every_cut:
            every = source.cuts.unscoped
        else:
            every = EVERY_CUT
        empty = pc.equal(prefixes[PREFIX_WIDTH], pa.scalar(0, pa.int32()))
        whole = bool(pc.any(pc.and_(empty, pc.equal(cuts, pa.scalar(every, pa.string())))).as_py())
    return whole


def _folded(held: pa.Table | None, waiting: Sequence[pa.Table], source: MovedSource) -> pa.Table:
    """the keys held and the rows waiting after them folded into one row a key and scope (:func:`_last_of_keys`); the
    keys held as they are when nothing waits."""
    if not waiting and held is not None:
        return held
    pieces = [*([] if held is None else [held]), *waiting]
    return _last_of_keys(pa.concat_tables(pieces, promote_options="default"), source)


def _filed_walk(
    folded: pa.Table | None, walk: TableWalk, source: MovedSource
) -> tuple[pa.Table | None, TableWalk, dict[str, pa.Table]]:
    """a range's walk (:func:`_walk_range`) filed by one set's source: its distinct keys under their cuts, sorted by
    cut then key, each cut's count, and its cleared prefixes filed by cut and width. Work over the range's distinct
    keys and prefixes alone, no file read: what each set sharing a walk does for itself (:func:`walked_keys_job`).

    :param folded: the walk's distinct keys (None when unknown or none were taken)
    :ptype folded: pyarrow.Table | None
    :param walk: the walk
    :ptype walk: TableWalk
    :param source: the set's source table
    :ptype source: MovedSource
    :return: its moved keys, its walk with its cuts and clears, and its cleared prefixes' tables by their names in the
        walk (:attr:`TableWalk.clears`)
    :rtype: tuple[pyarrow.Table | None, TableWalk, dict[str, pyarrow.Table]]
    """
    distinct = None if folded is None else _distinct(folded, source)
    filed = _filed_clears(walk.prefixes, source, distinct)
    made = replace(
        walk,
        cuts=None if distinct is None else _cut_counts(distinct),
        clears=filed.clears,
        prefix_cuts=filed.cuts,
        clears_unplaced=filed.unplaced,
    )
    return distinct, made, filed.tables


def _distinct_prefixes(cleared: Sequence[pa.Table]) -> pa.Table | None:
    """the files' cleared prefixes (3tears' typed tables, ``arrow_keys.prefix_table_schema``), each once, in the order
    each first appears (files in commit order): ``arrow_keys.distinct_keys`` over every column, the width among them
    (a null past a prefix's width is the same in every file). None for none."""
    if not cleared:
        return None
    held = pa.concat_tables(cleared, promote_options="default")
    return distinct_keys(held, held.column_names)


def read_moved_keys(
    root: str, reads: Sequence[TableRead], *, fold_rows: int = _FOLD_ROWS
) -> tuple[tuple[pa.Table | None, TableWalk, dict[str, pa.Table]], ...]:
    """each table's moved keys from its delta files: the pure walk the worker runs (and a test may run here).

    Blocking: IO and decode, in a worker process (:func:`moved_keys_job`).

    :param root: the delta files' root (3tears ``delta_files_root``)
    :ptype root: str
    :param reads: each table and its range
    :ptype reads: Sequence[TableRead]
    :param fold_rows: the key rows a walk lets wait before folding them (:data:`_FOLD_ROWS` unless a caller sizes it)
    :ptype fold_rows: int
    :return: per read, in order: its moved keys (None when unknown or none), its walk and its cleared prefixes' tables
    :rtype: tuple[tuple[pyarrow.Table | None, TableWalk, dict[str, pyarrow.Table]], ...]
    :raises DeltaKeyMismatchError: (a ``ValueError``) when a file's key is not the table's declared key
    """
    base = Path(root)
    return tuple(_walk_table(base, read, fold_rows) for read in reads)


def moved_keys_job(context: JobContext, root: str, reads: tuple[TableRead, ...]) -> tuple[TableWalk, ...]:
    """a worker's walk of each table's range for its moved keys (:func:`read_moved_keys`), the keys written to the
    job's result as Arrow, a table a cut (``t<i>k<n>``: the read's place, the cut's among its cut counts), and its
    cleared prefixes beside them (``t<i>c<n>``), never pickled; what comes back is each table's walk.

    A table a cut, so the next job is lent one cut's keys where they are (``MappedSegment.lend`` lends whole tables):
    the keyed read of a cut maps its own keys alone, never every cut's, and the serving process copies none of them
    (before, it sliced the cut's keys out and handed them to each read: every key byte copied once more). The rows are
    sorted by cut, so each cut's table is a slice, written as the whole was.

    :param context: the job's context, a result to write (no version mapped: only delta files are read)
    :ptype context: JobContext
    :param root: the delta files' root
    :ptype root: str
    :param reads: each table and its range
    :ptype reads: tuple[TableRead, ...]
    :return: per read, its walk
    :rtype: tuple[TableWalk, ...]
    """
    result = context.result
    assert result is not None, "the job is always run with a result to write"
    made = read_moved_keys(root, reads)
    written = _written(made)
    if written:
        # each table within a piece (``shared_arrow.in_pieces``: why, dev replay 17's 17,314,809-byte cut): a long
        # range is more pieces, never a file past one; read back, each is the one table it was
        result.write({name: in_pieces(rows, result) for name, rows in written.items()})
    return tuple(walk for _rows, walk, _clears in made)


def _cut_tables(named: str, rows: pa.Table, counts: pa.Table) -> dict[str, pa.Table]:
    """a table's moved keys, sorted by cut, as a table a cut (``<named>k<n>``, the ``n``-th of ``counts``): slices of
    the rows, no row visited."""
    sizes = np.asarray(counts.column(COUNT_COLUMN).to_numpy(), dtype=np.int64)
    starts = np.cumsum(sizes) - sizes
    return {
        f"{named}{_CUT_KEYS}{at}": rows.slice(int(start), int(size))
        for at, (start, size) in enumerate(zip(starts, sizes, strict=True))
    }


def _cut_names(named: str, counts: pa.Table | None) -> tuple[str, ...]:
    """the names :func:`_cut_tables` gives a table's cuts' keys, in ``counts``' order."""
    return () if counts is None else tuple(f"{named}{_CUT_KEYS}{at}" for at in range(counts.num_rows))


def _written(made: Sequence[tuple[pa.Table | None, TableWalk, dict[str, pa.Table]]]) -> dict[str, pa.Table]:
    """each read's filed keys as a table a cut (``t<i>k<n>``) and its cleared prefixes beside them (``t<i>c<n>``): what
    a set's read writes to its job's result."""
    written: dict[str, pa.Table] = {}
    for index, (rows, walk, clears) in enumerate(made):
        if rows is not None and walk.cuts is not None:
            written.update(_cut_tables(f"t{index}", rows, walk.cuts))
        written.update((f"t{index}{name}", prefixes) for name, prefixes in clears.items())
    return written


# -- one walk a pass, shared by every set's read (module doc, "One walk a pass") ---------------------------------------

#: a walked range's distinct keys' table in :func:`walked_keys_job`'s result: ``w<i>``, the walk's place
_WALKED: Final = "w"


@dataclass(frozen=True, slots=True)
class _WalkedRead:
    """one read of a set's in :func:`walked_keys_job` (pickled: names and the walk, no row): its range walked in the
    job, or already walked in the pass and its keys lent.

    :ivar walked: its place among the job's ranges to walk; -1 when its range was walked already in the pass
    :ivar lent: the place among the job's lent results of the one holding its range's distinct keys; -1 for none
    :ivar name: the keys' table there (``w<i>``); None when the walk took none, its keys are unknown, or it is walked
        in the job
    :ivar walk: the range's walk as this read counts it (a walk kept read nothing for it); None when walked in the job
    :ivar source: the set's source table: what the keys are filed by
    """

    walked: int
    lent: int
    name: str | None
    walk: TableWalk | None
    source: MovedSource


def walked_keys_job(
    context: JobContext,
    root: str,
    walking: tuple[TableRead, ...],
    lent: tuple[SegmentTables, ...],
    reads: tuple[_WalkedRead, ...],
) -> tuple[tuple[TableWalk, ...], tuple[TableWalk, ...]]:
    """one set's moved keys in one job, its ranges walked once a pass (:class:`RangeWalks`): each range in
    ``walking`` (none of the pass's sets walked it yet) walked (:func:`_walk_range`) and its distinct keys written to
    the result (``w<i>``, unsorted and filed under no cut) for the pass's later reads; then every read's keys, walked
    here or lent from an earlier walk where it wrote them, filed by the set's own source (:func:`_filed_walk`) and
    written as :func:`moved_keys_job` writes them (a table a cut, ``t<i>k<n>``, the cleared prefixes ``t<i>c<n>``).
    Never pickled: the keys are Arrow in the result; what comes back is each walk.

    WHY one job, not a walk and a filing (measured, the reports product's ``test_browser_files``' move line): two
    jobs for a set that walks paid one more pool round trip a move than the one job it replaces.

    :param context: the job's context, a result to write (no version mapped: only delta files are read)
    :ptype context: JobContext
    :param root: the delta files' root
    :ptype root: str
    :param walking: the ranges to walk here
    :ptype walking: tuple[TableRead, ...]
    :param lent: earlier walks' results' tables, lent (``MappedSegment.lend``)
    :ptype lent: tuple[SegmentTables, ...]
    :param reads: each of the set's reads: where its range is walked, the walk and the set's source
    :ptype reads: tuple[_WalkedRead, ...]
    :return: each range walked here, its walk (no set's cuts); and per read, its walk with its cuts and clears
    :rtype: tuple[tuple[TableWalk, ...], tuple[TableWalk, ...]]
    :raises DeltaKeyMismatchError: (a ``ValueError``) when a file's key is not the table's declared key
    :raises SegmentGoneError: when an earlier walk's result was closed before the worker mapped it
    """
    result = context.result
    assert result is not None, "the job is always run with a result to write"
    base = Path(root)
    done = [_walk_range(base, read) for read in walking]
    written = {f"{_WALKED}{index}": folded for index, (folded, _walk) in enumerate(done) if folded is not None}
    with ExitStack() as held:
        mapped = [held.enter_context(each.mapped()) for each in lent]
        made: list[tuple[pa.Table | None, TableWalk, dict[str, pa.Table]]] = []
        for read in reads:
            if read.walked >= 0:
                folded, walk = done[read.walked]
            else:
                assert read.walk is not None, "a read not walked here carries its walk"
                folded = None if read.name is None else mapped[read.lent].tables[read.name]
                walk = read.walk
            made.append(_filed_walk(folded, walk, read.source))
        written.update(_written(made))
        if written:
            # written while the earlier walks' tables are mapped: every table written is made here
            result.write({name: in_pieces(rows, result) for name, rows in written.items()})
    return tuple(walk for _folded, walk in done), tuple(walk for _rows, walk, _clears in made)


@dataclass(frozen=True, slots=True)
class _WalkKey:
    """what a range's walk depends on (:func:`_walk_range`): the table, its key and scope column, and the range as the
    list gave it, to the record. Two reads equal here walk the same files to the same answer.

    A read for a caller writing a reset whole (:attr:`TableRead.whole_on_reset`) may leave its keys unread, and whether
    it does is its source's filing of the clear (:func:`_clears_whole`: shared, every cut, the cut rule): such a walk
    is keyed by its source whole (``reset_filed``), so it is lent only to a read of the same source that also writes
    the reset whole, never to one that needs the keys. None for every other read."""

    table: str
    key: tuple[str, ...]
    scope_column: str | None
    span: DeltaFileRange
    start_at: DeltaListPosition
    upto_at: DeltaListPosition
    waits: WaitReason | None
    waits_at: str | None
    reset_filed: MovedSource | None = None

    @classmethod
    def of(cls, read: TableRead) -> _WalkKey:
        """the key of a read's walk."""
        source = read.source
        return cls(
            source.table,
            source.key,
            source.scope_column,
            read.span,
            read.start_at,
            read.upto_at,
            read.waits,
            read.waits_at,
            source if read.whole_on_reset else None,
        )


@dataclass(frozen=True, slots=True)
class _Walked:
    """one range walked in a pass: where its distinct keys are, and its walk."""

    key: _WalkKey
    segment: MappedSegment | None
    name: str | None
    walk: TableWalk


class RangeWalks:
    """one pass's walks of delta-file ranges, shared by every set's read in it (module doc, "One walk a pass"): a range
    is walked once (:func:`walked_keys_job`) and every read of the same range is lent its distinct keys where the walk
    wrote them. The caller makes one a pass, hands it to each set's read (``moved_keys(walks=)``,
    ``cut_updates.UpdatePass.walks``) and closes it once the pass's reads are done (:meth:`aclose`): it holds the
    walks' results (the ranges' distinct keys, in the shared store) until then, and nothing past the pass.

    A walk that stopped at a file it could not read is never shared: the next read asks for the file again, and the
    writer may have rebuilt it meanwhile. Use from the serving loop; its state is replaced whole, never changed in
    place.

    :ivar walked: ranges walked in a worker job
    :ivar shared: reads answered from a range already walked, reading no file
    """

    def __init__(self) -> None:
        self._walked: tuple[_Walked, ...] = ()
        self._segments: tuple[MappedSegment, ...] = ()
        self._closed = False
        self.walked = 0
        self.shared = 0

    def _found(self, key: _WalkKey) -> _Walked | None:
        """the walk of the same range kept in this pass; None for none (a row a table walked: a few)."""
        return next((walked for walked in self._walked if walked.key == key), None)

    async def keys(
        self, pool: JobPool, root: Path | str, reads: Sequence[TableRead]
    ) -> tuple[tuple[TableWalk, ...], MappedSegment | None, bool]:
        """one set's reads answered in one job (:func:`walked_keys_job`): the ranges not walked yet in this pass walked
        there and kept for the pass's later reads, every read's keys filed by its set's sources, those of a range kept
        lent where its walk wrote them. A read answered from a walk kept counts no file, key row or row held (it read
        none); its list blocks are its own.

        :param pool: the pod's worker pool
        :ptype pool: JobPool
        :param root: the delta files' root
        :ptype root: Path | str
        :param reads: the set's ranges to walk, each with its source
        :ptype reads: Sequence[TableRead]
        :return: per read, its walk; the set's result (its keys a table a cut, as :func:`moved_keys_job` writes them),
            None when it wrote nothing; and whether that result is kept by these walks (it holds a walk the pass's
            later reads are lent: closed by :meth:`aclose`, never by the caller)
        :rtype: tuple[tuple[TableWalk, ...], MappedSegment | None, bool]
        :raises ValueError: when the walks are closed
        :raises SharedArrowFullError: when the store has no room for the keys
        """
        if self._closed:
            raise ValueError("a pass's range walks were closed: no read can be answered from them")
        found = [self._found(_WalkKey.of(read)) for read in reads]
        walking = tuple(read for read, walked in zip(reads, found, strict=True) if walked is None)
        segments: list[MappedSegment] = []
        names: list[set[str]] = []
        specs: list[_WalkedRead] = []
        walked_at = 0
        for read, entry in zip(reads, found, strict=True):
            if entry is None:
                specs.append(_WalkedRead(walked_at, -1, None, None, read.source))
                walked_at += 1
                continue
            self.shared += 1
            walk = replace(
                entry.walk, list_blocks_read=read.blocks_read, files_read=0, key_rows_read=0, key_rows_held=0
            )
            place = -1
            if entry.segment is not None and entry.name is not None:
                place = next((n for n, kept in enumerate(segments) if kept is entry.segment), len(segments))
                if place == len(segments):
                    segments.append(entry.segment)
                    names.append(set())
                names[place].add(entry.name)
            specs.append(_WalkedRead(-1, place, entry.name if place >= 0 else None, walk, read.source))
        lent = tuple(segment.lend(held) for segment, held in zip(segments, names, strict=True))
        done = await pool.run(
            walked_keys_job, str(root), walking, lent, tuple(specs), read=False, result_pieces=_RESULT_PIECE_BYTES
        )
        walked, filed = done.value
        kept = bool(walking) and done.segment is not None
        if walking:
            self._kept(walking, walked, done.segment)
        # a walked read's list blocks are its own read's, as every read's
        return (
            tuple(replace(walk, list_blocks_read=read.blocks_read) for walk, read in zip(filed, reads, strict=True)),
            done.segment,
            kept,
        )

    def _kept(self, reads: Sequence[TableRead], walks: Sequence[TableWalk], segment: MappedSegment | None) -> None:
        """the walks a job made kept for the pass's later reads, its result held until :meth:`aclose`; each but one
        stopped at a file it could not read, and one of a range kept already (a read beside walked it meanwhile)."""
        if segment is not None:
            self._segments = (*self._segments, segment)
        held = {} if segment is None else segment.tables
        made = tuple(
            _Walked(_WalkKey.of(read), segment, name if (name := f"{_WALKED}{index}") in held else None, walk)
            for index, (read, walk) in enumerate(zip(reads, walks, strict=True))
        )
        self.walked += len(made)
        shareable = tuple(
            walked
            for walked in made
            if walked.walk.stopped_why is not WaitReason.FILE_UNREAD and self._found(walked.key) is None
        )
        self._walked = (*self._walked, *shareable)

    async def aclose(self) -> None:
        """let every walk's result go (on a thread, as every result is closed); no read is answered after. Harmless
        twice.

        :return: nothing
        :rtype: None
        """
        self._closed = True
        segments, self._segments, self._walked = self._segments, (), ()
        for segment in segments:
            await segment.aclose()

    async def __aenter__(self) -> RangeWalks:
        """the walks, closed on exit.

        :return: these walks
        :rtype: RangeWalks
        """
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """close the walks (:meth:`aclose`).

        :return: nothing
        :rtype: None
        """
        await self.aclose()


# -- the thin async caller ---------------------------------------------------------------------------------------------


async def moved_keys(
    pool: JobPool,
    reader: EpochChangeReader,
    sources: Sequence[MovedSource],
    start: Mapping[str, str],
    upto: Mapping[str, str],
    root: Path | str,
    *,
    list_workers: ProcessWorkers,
    asks: FileAsk,
    walks: RangeWalks | None = None,
    whole_on_reset: bool = False,
) -> MovedKeys:
    """what moved for a cut from ``start`` to ``upto``, per source table: the range read from the durable delta list by
    the cut's list position (:func:`plan_reads`), the ranges walked in one worker job (:func:`moved_keys_job`), the
    keys mapped back as the worker wrote them. Given the pass's ``walks``, a range already walked in the pass is not
    walked again: its distinct keys are lent to one job that files them by this read's sources, and a range not walked
    yet is walked once and kept for the pass's later reads (:class:`RangeWalks`).

    :param pool: the pod's worker pool
    :ptype pool: JobPool
    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param sources: the set's source tables
    :ptype sources: Sequence[MovedSource]
    :param start: each table's position the cut stands at, as it records it (``{incarnation}:{N}@{K}``, or a token
        alone)
    :ptype start: Mapping[str, str]
    :param upto: each table's position the pod's copy holds, a token
    :ptype upto: Mapping[str, str]
    :param root: the delta files' root (3tears ``delta_files_root``), which holds the lists
    :ptype root: Path | str
    :param list_workers: the pod's process workers the lists' blocks are read in (3tears ``ProcessWorkers``)
    :ptype list_workers: ProcessWorkers
    :param asks: what asks the writer for a file that could not be read (3tears ``DeltaRecreateRequester``)
    :ptype asks: FileAsk
    :param walks: the pass's walks, shared by every set's read in it; None walks this read's ranges for it alone
    :ptype walks: RangeWalks | None
    :param whole_on_reset: the caller writes a reset whole (``cut_updates.VersionChoice.whole_on_reset``): a table
        whose range clears the whole table is read for its files' words alone, no key
        (:attr:`MovedTable.keys_unread`); False reads every key, as before
    :ptype whole_on_reset: bool
    :return: each table's moves, the result segment (the caller's to close), and what reading the lists cost
    :rtype: MovedKeys
    :raises GenerationUnavailableError: when the log cannot be read
    :raises DeltaListMismatchError: when a list disagrees with the cut's position
    :raises SharedArrowFullError: when the store has no room for the keys
    :raises BrokenProcessPool: when the worker died
    :raises Exception: what the job raised (a file whose key is not the table's)
    """
    planned, list_costs = await plan_reads(
        reader, sources, start, upto, root, workers=list_workers, whole_on_reset=whole_on_reset
    )
    reads = tuple(read for source in sources if isinstance(read := planned[source.table], TableRead))
    walked: tuple[TableWalk, ...] = ()
    segment: MappedSegment | None = None
    kept = False
    if reads and walks is not None:
        walked, segment, kept = await walks.keys(pool, root, reads)
    elif reads:
        result = await pool.run(moved_keys_job, str(root), reads, read=False, result_pieces=_RESULT_PIECE_BYTES)
        walked, segment = result.value, result.segment
    tables = segment.tables if segment is not None else {}
    asked = await _asked(asks, reads, walked)
    placed = {read.source.table: (index, walked[index]) for index, read in enumerate(reads)}
    moved: dict[str, MovedTable] = {}
    for source in sources:
        decided = planned[source.table]
        index, walk = placed.get(source.table, (-1, decided))
        assert isinstance(walk, TableWalk), "a table not walked by the job was decided from the list"
        text, answer = asked.get(source.table, (None, None))
        reason, why = walk.why, walk.word
        decided_by = walk.decided_by
        if answer is not None and answer.outcome in _NEVER_REBUILT:
            reason, why = UnknownReason.FILE_UNREAD, f"{STOPPED_FILE_UNREAD}: {text}"
            decided_by = walk.stopped_by
        if reason is not None:
            _UNKNOWN.labels(table=source.table, reason=reason.value).inc()
        elif walk.stopped_why is not None:
            _WAITS.labels(table=source.table, reason=walk.stopped_why.value).inc()
        named = f"t{index}"
        cut_names = _cut_names(named, walk.cuts) if reason is None and index >= 0 else ()
        # the cuts' tables laid end to end: the moved keys as the walk sorted them, no copy
        rows = pa.concat_tables([tables[name] for name in cut_names]) if cut_names else None
        moved[source.table] = MovedTable(
            source=source,
            verdict=KeysVerdict.KNOWN if reason is None else KeysVerdict.UNKNOWN,
            why=why,
            start=start[source.table],
            upto=upto[source.table],
            reached=upto[source.table] if reason is not None else walk.reached,
            stopped_by=walk.stopped_by if reason is None else None,
            rows=rows,
            prefixes=walk.prefixes if reason is None else None,
            files_read=walk.files_read,
            key_rows_read=walk.key_rows_read,
            cut_names=cut_names,
            reached_at=walk.reached_at if reason is None else None,
            list_blocks_read=walk.list_blocks_read,
            stopped_why=walk.stopped_why if reason is None else None,
            asked=text,
            answered=answer,
            reason=reason,
            cut_counts=walk.cuts if rows is not None else None,
            clears=walk.clears if reason is None else None,
            clears_named=named if reason is None and walk.clears is not None else None,
            prefix_cuts=walk.prefix_cuts if reason is None else None,
            clears_unplaced=walk.clears_unplaced if reason is None else 0,
            decided_by=decided_by if reason is not None else None,
            detail=walk.detail if reason is not None else None,
            keys_unread=walk.keys_unread and reason is None,
        )
    return MovedKeys(tables=moved, segment=segment, list_costs=list_costs, kept=kept)


async def _asked(
    asks: FileAsk, reads: Sequence[TableRead], walks: Sequence[TableWalk]
) -> dict[str, tuple[str, RecreateAnswer]]:
    """each file a walk could not read asked for by name, side by side (3tears ``DeltaRecreateRequester.named_file``:
    the writer rebuilds it from L3 by key; nothing here reads L3), and the writer's answer, by table: its text, and
    the text read once into its typed outcome (``recreate_answers.recreate_answer``), what every reader here goes by."""
    unread = [
        (read.source.table, walk.unread, walk.stopped_by)
        for read, walk in zip(reads, walks, strict=True)
        if walk.unread is not None and walk.stopped_by is not None
    ]
    answers = await asyncio.gather(*(asks.named_file(table, file, token) for table, file, token in unread))
    read = [recreate_answer(answer) for answer in answers]
    for (table, file, token), answer, typed in zip(unread, answers, read, strict=True):
        _FILE_ASKS.labels(table=table, answer=typed.outcome.value).inc()
        log.warning(
            "moved keys: a delta file in range could not be read; the writer was asked for it",
            extra={"extra_data": {"table": table, "file": file, "token": token, "answer": answer}},
        )
    return {table: (answer, typed) for (table, _file, _token), answer, typed in zip(unread, answers, read, strict=True)}
