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
word in the range, and nothing here depends on it.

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
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Protocol

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from threetears.core.arrow_keys import PREFIX_SCOPE, PREFIX_WIDTH, distinct_keys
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
    LIST_NOT_STARTED,
    LOG_RESTORING,
    OWED_WAIT,
    UNCONFIRMED_WAIT,
    DeltaFileRange,
    EpochChangeReader,
    delta_range_keys,
)
from threetears.core.collections.recreate_answers import RecreateAnswer, RecreateOutcome, recreate_answer
from threetears.core.process_workers import JobCost, ProcessWorkers
from threetears.core.shared_arrow import JobContext, JobResult, MappedSegment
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
    "UnknownReason",
    "WaitReason",
    "clears_of_cut",
    "moved_keys",
    "moved_keys_job",
    "position_text",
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
#: this flag's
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
#: (3tears ``delta_list``, "No list yet")
PASSING_REASONS: Final = frozenset({"record_missing", STOPPED_OWED, LOG_RESTORING, LIST_NOT_STARTED})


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
    "(unconfirmed, owed, file_unread, record_missing, log_restoring, list_not_started); the next pass reads on",
    label_names=("table", "reason"),
)

#: the pieces the job's result is written in: *assumed* 16 MiB, as other worker jobs' results. A move's keys are a few
#: thousand rows of a few columns; a night's catch-up across every table is more pieces, not a bigger one
_RESULT_PIECE_BYTES: Final = 16 << 20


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
    """

    tables: Mapping[str, MovedTable]
    segment: MappedSegment | None
    list_costs: tuple[JobCost, ...] = ()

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
    the list can never give, by its final reason; a range of no record; a wait where the cut stands).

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
    base = Path(root)
    planned: dict[str, TableRead | TableWalk] = {}
    asked: dict[str, tuple[DeltaListPosition, str]] = {}
    tables = [source.table for source in sources]
    places = await asyncio.gather(
        *(_placed(reader, base, table, start[table], workers) for table in tables if not _apart(start, upto, table))
    )
    costs = [cost for _at, costed, _detail in places for cost in costed]
    placed = iter((at, detail) for at, _costed, detail in places)
    for table in tables:
        end = upto[table]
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
    the record: ``delta_list.delta_list_entry``): read off the records the range read already holds, no file."""
    return any(record.reset for record in span.records)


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


def _distinct(rows: pa.Table, source: MovedSource) -> pa.Table:
    """one row a moved key and scope, its delete flag the key's last in the range (files in commit order, a file's
    rows in the order written), sorted by cut then key. Arrow compute over the key rows read, nothing else."""
    grouped = list(source.key)
    if source.scope_column is not None and source.scope_column not in grouped:
        grouped.append(source.scope_column)
    carried = [DELETED_COLUMN, *([_SCOPE_UNKNOWN] if _SCOPE_UNKNOWN in rows.column_names else [])]
    # ordered: "last" needs the rows' order kept, so the group-by runs on one thread (the rows are the move's keys); a
    # key of unknown scope in any file of the range is of every scope
    last = pa.TableGroupBy(rows, grouped, use_threads=False).aggregate(
        [(DELETED_COLUMN, "last"), *((_SCOPE_UNKNOWN, "any") for _ in carried[1:])]
    )
    last = last.rename_columns([*grouped, *carried]).select([*grouped, *carried])
    cut = _with_cuts(last, source).select([*grouped, DELETED_COLUMN, CUT_COLUMN])
    return cut.sort_by([(CUT_COLUMN, "ascending"), *((column, "ascending") for column in source.key)])


@dataclass(frozen=True, slots=True)
class _Judged:
    """one table's range judged record by record (:func:`_judged`): what each file read said, the files taken, and
    where and why the walk stopped. Worker-local, never crossing a boundary."""

    reads: Mapping[str, DeltaKeyRows]
    taken: tuple[str, ...]
    key_rows: int
    reached: str
    reached_at: DeltaListPosition | None
    stopped_by: str | None
    stopped_why: WaitReason | None
    unread: str | None
    why: str | None
    decided_by: str | None


def _judged(root: Path, read: TableRead, reader: Callable[..., DeltaKeyRows]) -> _Judged:
    """the range walked oldest first: each record's file read once by ``reader`` (however many records name it),
    then the record judged by 3tears' rule (``delta_range_keys`` over that record alone: the rule's answer for a record
    depends on that record and its file's read, nothing before it), the first not known deciding. Known: the record's
    file is taken and the position reached is its. Wait: the range stops there (the design's partial progress, which
    the rule over the whole range cannot express). Unknown: the table's keys are unknown. A range the list cut short by
    a passing reason (:attr:`TableRead.waits`) that no record stopped stops at its end, the same way. The rule reads a
    file's words alone (confirmed, recreated, partial, its prefixes, a load's word and form), so a read of the words
    (``read_delta_file_facts``) judges every record as a read of the keys does."""
    source, span = read.source, read.span
    reads: dict[str, DeltaKeyRows] = {}
    tried: set[str] = set()
    taken: dict[str, None] = {}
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
        if record.file is not None and not skipped and record.file not in tried:
            tried.add(record.file)
            found = _read_file(root, record.file, source, reader)
            if found is not None:
                reads[record.file] = found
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
        if record.file is not None and not skipped:
            taken[record.file] = None
        reached = record.token
        assert record.position is not None, "a record read from the durable list carries its position"
        reached_at = DeltaListPosition(token=record.token, position=record.position)
    if stopped_why is None:
        reached, reached_at = span.upto, read.upto_at
        if why is None and read.waits is not None:
            # the range was cut short at the list's last position by a passing reason: the cut reaches that far and
            # the next pass reads on from it
            stopped_by, stopped_why = read.waits_at, read.waits
    return _Judged(
        reads=reads,
        taken=tuple(taken),
        key_rows=key_rows,
        reached=reached,
        reached_at=reached_at,
        stopped_by=stopped_by,
        stopped_why=stopped_why,
        unread=unread,
        why=why,
        decided_by=decided_by,
    )


def _taken_prefixes(judged: _Judged) -> pa.Table | None:
    """the prefixes the files taken clear, each once (:func:`_distinct_prefixes`); None for none, or when the keys
    are unknown."""
    cleared = (
        []
        if judged.why is not None
        else [judged.reads[file].prefixes for file in judged.taken if judged.reads[file].prefixes.num_rows]
    )
    return _distinct_prefixes(cleared)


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


def _walk_table(root: Path, read: TableRead) -> tuple[pa.Table | None, TableWalk, dict[str, pa.Table]]:
    """one table's range walked (:func:`_judged`), each record's file read for its keys alone, and the keys taken
    made distinct and filed by cut.

    **A reset written whole** (:attr:`TableRead.whole_on_reset`: the caller writes a reset whole and the list names a
    reset in the range). The files are read for their words alone first (``read_delta_file_facts``: the checksum,
    the metadata, no key column). When the files taken clear the whole table (:func:`_clears_whole`), no key is read:
    every cut the table's keys could name is named by the clear, and each is answered the reset or a table that
    cannot advance, neither of which reads a key (``cut_updates._read_and_write``). Otherwise (the walk stopped before
    the reset, or its clear is one scope's) the range is walked again reading the keys, as for any range: the answer
    a read of every key gives, at the cost of reading each file taken twice, in a range that names a reset alone.
    WHY (dev replay, 2026-12-12): after a data reset each report set's one read decoded 15 to 17 million key rows of
    the range, about 45 s a pod a reset for each of 21 sets, and every cut was answered the reset.

    :param root: the delta files' root
    :ptype root: Path
    :param read: the table and its range
    :ptype read: TableRead
    :return: its moved keys (None when unknown, unread or none were taken), its walk, and its cleared prefixes'
        tables by their names in the walk (:attr:`TableWalk.clears`)
    :rtype: tuple[pyarrow.Table | None, TableWalk, dict[str, pyarrow.Table]]
    :raises DeltaKeyMismatchError: (a ``ValueError``) when a file's key is not the table's declared key
    """
    source = read.source
    judged = _judged(root, read, read_delta_file_facts if read.whole_on_reset else read_delta_key_rows)
    prefixes = _taken_prefixes(judged)
    unread_keys = read.whole_on_reset and judged.why is None and _clears_whole(prefixes, source)
    if read.whole_on_reset and judged.why is None and not unread_keys:
        judged = _judged(root, read, read_delta_key_rows)
        prefixes = _taken_prefixes(judged)
    pieces = (
        [] if judged.why is not None or unread_keys else [_with_unknown(judged.reads[file]) for file in judged.taken]
    )
    distinct = None
    if pieces:
        distinct = _distinct(pa.concat_tables(pieces, promote_options="default"), source)
    filed = _filed_clears(prefixes, source, distinct)
    walk = TableWalk(
        reached=judged.reached,
        stopped_by=judged.stopped_by,
        files_read=len(judged.reads),
        key_rows_read=judged.key_rows,
        prefixes=prefixes,
        why=None if judged.why is None else _unknown_reason(judged.why),
        cuts=None if distinct is None else _cut_counts(distinct),
        reached_at=judged.reached_at if judged.why is None else None,
        list_blocks_read=read.blocks_read,
        stopped_why=judged.stopped_why,
        unread=judged.unread,
        clears=filed.clears,
        prefix_cuts=filed.cuts,
        clears_unplaced=filed.unplaced,
        word=judged.why,
        decided_by=judged.decided_by,
        keys_unread=unread_keys,
    )
    return distinct, walk, filed.tables


def _distinct_prefixes(cleared: Sequence[pa.Table]) -> pa.Table | None:
    """the files' cleared prefixes (3tears' typed tables, ``arrow_keys.prefix_table_schema``), each once, in the order
    each first appears (files in commit order): ``arrow_keys.distinct_keys`` over every column, the width among them
    (a null past a prefix's width is the same in every file). None for none."""
    if not cleared:
        return None
    held = pa.concat_tables(cleared, promote_options="default")
    return distinct_keys(held, held.column_names)


def read_moved_keys(
    root: str, reads: Sequence[TableRead]
) -> tuple[tuple[pa.Table | None, TableWalk, dict[str, pa.Table]], ...]:
    """each table's moved keys from its delta files: the pure walk the worker runs (and a test may run here).

    Blocking: IO and decode, in a worker process (:func:`moved_keys_job`).

    :param root: the delta files' root (3tears ``delta_files_root``)
    :ptype root: str
    :param reads: each table and its range
    :ptype reads: Sequence[TableRead]
    :return: per read, in order: its moved keys (None when unknown or none), its walk and its cleared prefixes' tables
    :rtype: tuple[tuple[pyarrow.Table | None, TableWalk, dict[str, pyarrow.Table]], ...]
    :raises DeltaKeyMismatchError: (a ``ValueError``) when a file's key is not the table's declared key
    """
    base = Path(root)
    return tuple(_walk_table(base, read) for read in reads)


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
    written: dict[str, pa.Table] = {}
    for index, (rows, walk, clears) in enumerate(made):
        if rows is not None and walk.cuts is not None:
            written.update(_cut_tables(f"t{index}", rows, walk.cuts))
        written.update((f"t{index}{name}", prefixes) for name, prefixes in clears.items())
    if written:
        result.write(written)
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
    whole_on_reset: bool = False,
) -> MovedKeys:
    """what moved for a cut from ``start`` to ``upto``, per source table: the range read from the durable delta list by
    the cut's list position (:func:`plan_reads`), the ranges walked in one worker job (:func:`moved_keys_job`), the
    keys mapped back as the worker wrote them.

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
    walks: tuple[TableWalk, ...] = ()
    segment: MappedSegment | None = None
    if reads:
        result = await pool.run(moved_keys_job, str(root), reads, read=False, result_pieces=_RESULT_PIECE_BYTES)
        walks, segment = result.value, result.segment
    tables = segment.tables if segment is not None else {}
    asked = await _asked(asks, reads, walks)
    placed = {read.source.table: (index, walks[index]) for index, read in enumerate(reads)}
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
    return MovedKeys(tables=moved, segment=segment, list_costs=list_costs)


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
