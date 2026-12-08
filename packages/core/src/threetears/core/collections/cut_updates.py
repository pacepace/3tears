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
a lease, built for the pass alone.

**What it costs, counted** (``cut_update_costs``): one tally per cut written: delta files and key rows read, list
blocks, parts mapped, values compared and rows taken, files, bytes and rows written, the L3 requests sent while it ran
(0), and every worker job's CPU and added memory by stage.

**One read per set** (:func:`update_set`, the owner's decision of 2026-12-03). A pass over a whole set keeps one
position for the set, meaning "every cut is at least this far", in a NATS key changed only by compare-and-set
(:func:`set_position_key`). It reads the set's position by key (one KV read), reads the new changes' keys ONCE for the
set from there (one ``moved_keys`` read, its costs :attr:`SetUpdate.read_costs`), names the cuts those keys and
cleared prefixes are filed under through the sources' ``CutRule`` (a delete of no scope every scope cut, a prefix of no
scope every cut but the shared one), and claims and writes those cuts alone, each under its lease as above. A cut the
changes did not name is not claimed, its listing not read: nothing of the range is its, so it holds nothing back.

*Each named cut's version is the caller's* (``update_set(choices=)``): the :class:`VersionChoice` a caller gives
:func:`write_cut_update` for one cut (its number, its time, a reset written whole, its computed tables), asked per cut
under its claim with the cut's live record (read once there, and the version numbered from it), so a caller can pass a whole set with what it passed cut by cut. A cut answered :attr:`Wrote.RESET`
holds the set's position, as a failed cut does: its full is the caller's, written after the pass.

*Each cut's own listed position stays the truth.* A named cut whose listing stands at or before the set's position
takes its keys from the set's one read (nothing between named it, or the set's position would not have passed it),
and its version starts from its own listing. A cut already past the set's position on some table (it advanced while
another cut held the set back) skips what it already has: it reads its own range from where it stands, per table
(:attr:`CutWrite.own_read`, counted). A cut at or past the copy's position is current and does nothing.

*The set's position advances by compare-and-set* to the lowest position every named cut reached, per table: a cut
another process holds, one whose work failed or was lost, one that cannot advance by its keys and one with no file
hold it at the position the pass read; a table whose keys are unknown stays where it was; a table whose range stopped
short reaches its stop. A position is never lowered: when the compare-and-set finds another process's position, the
two are merged by the higher position per table (each is a true "at least" on its own), and written again.

*A lost set position is re-derived* from the cuts' own listings (``FileSetWriter.live_positions``: one ``live.json``
read a cut, no data file opened), the lowest per table, written with create-only, and counted
(``file_set_position_rederived_total``, and :attr:`SetUpdate.rederived`). A cut stands at or past every change its
files hold, so nothing is missed; a cut past the re-derived position skips what it has, so nothing is applied twice.

Nothing here knows who reads a page: work is caused by a data change, never by a page load.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import pyarrow as pa
import pyarrow.compute as pc

from threetears.core.arrow_keys import PREFIX_WIDTH
from threetears.core.collections.cut_claims import (
    CUT_LEASE_PREFIX,
    CutClaims,
    CutKey,
    CutOutcome,
    CutPosition,
    CutStanding,
    Outcome,
    Recorded,
    reaches,
    standing_of,
)
from threetears.core.collections.cut_update_costs import CutUpdateCosts, Making, making
from threetears.core.collections.delta_list import RecordedPosition
from threetears.core.collections.epoch_change import EpochChangeReader
from threetears.core.collections.file_sets import FileSetSpec, FileSetVersion, FileSetWriter, SegmentRows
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
from threetears.core.coordination import KVLease
from threetears.core.frozen_state import EMPTY, frozen
from threetears.core.process_workers import ProcessWorkers
from threetears.nats.kv import KvBucketLike
from threetears.observe import get_logger
from threetears.observe.metrics import counter

__all__ = [
    "SET_POSITION_PREFIX",
    "CannotAdvance",
    "CannotAdvanceKind",
    "ComputedTables",
    "CutUpdate",
    "CutWrite",
    "SetUpdate",
    "UpdatePass",
    "VersionChoice",
    "VersionChoices",
    "Wrote",
    "set_position_key",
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
    "table cannot advance by its keys, nothing written; no_file: the cut needs its first full)",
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
    #: nothing moved for the cut in the commits read: no file, no version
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
    :ivar why: the reason as text for the log, as the stage that found it says it (``MovedTable.why``, or the keyed
        read's refusal); never read for the reason
    :ivar upto: the copy's position for the table (``MovedTable.upto``), for the log line
    :ivar reason: the reason, typed where the stage decided it (``moved_rows.CannotAdvanceReason``: ``MovedTable.reason``
        or ``CutTableRows.reason``): what ``CutUpdateCosts.cannot_advance`` counts by
    """

    cut: CutKey
    table: str
    kind: CannotAdvanceKind
    why: str
    upto: str
    reason: CannotAdvanceReason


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
        unmoved: what a set's pass, :func:`update_set`, advances the set's position by); None otherwise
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
    """

    outcome: CutOutcome
    write: CutWrite | None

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
            why=table.why or table.reason,
            upto=table.upto,
            reason=table.reason,
        )
        for table in moved.tables.values()
        if table.reason is not None
    )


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
    )
    return record, reached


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
) -> CutWrite:
    """the reads and the write, inside one tally (``making``), so the L3 requests of all of them are counted. With
    ``shared`` (a set's one read, :func:`update_set`) the cut's keys are taken from it and it is not closed here;
    otherwise the cut's own range is read from ``start`` (the listing's, by default) and closed with the pass. ``choice``
    is the cut's own (:class:`VersionChoice`), the same on either path; None for the defaults. ``live`` is the cut's
    live record when the caller already read it under the claim (the write takes its number from it, no read again);
    None reads it at the write."""
    owned = shared is None
    moved = shared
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
        )
    counted = moved if owned else _unread(moved)
    chosen = VersionChoice() if choice is None else choice
    rows: MovedRows | None = None
    try:
        answer = CutWrite(cut, Wrote.CANNOT_ADVANCE, _NO_COSTS, cannot_advance=_unknown(cut, moved))
        if not answer.cannot_advance and chosen.whole_on_reset and _resets(moved):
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
        computed: ComputedTables | None = None
        if chosen.computed is not None and answer.wrote in (Wrote.WRITTEN, Wrote.NOTHING_MOVED):
            # asked once the source rows are known and nothing stops the version: a caller's failure raises, and
            # nothing is written for the cut
            computed = await chosen.computed(moved)
            if computed.rows or computed.cleared:
                answer = replace(answer, wrote=Wrote.WRITTEN)
        if answer.wrote is Wrote.WRITTEN and rows is not None:
            record, reached = await _write(at, writer, spec, standing, moved, rows, chosen, computed, live)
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
        elif answer.wrote is not Wrote.RESET:
            nothing_moved = answer.wrote is Wrote.NOTHING_MOVED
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
        # set's one read is the set's to close, once every cut has read from it
        if rows is not None:
            rows.close()
        if owned and moved.segment is not None:
            moved.segment.close()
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
        below the listing's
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
                        f"{stuck.table} ({stuck.kind.value}): {stuck.why}; held back from {stuck.upto}"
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
    cut = CutKey(spec.set_name, spec.cut)
    answer = CutWrite(cut, Wrote.NO_FILE, _NO_COSTS)
    if isinstance(standing, Recorded):
        async with making(at.pool) as made:
            answer = await _pass(at, writer, spec, cut, standing, made, choice=choice)
    return _logged(answer)


def _advanced_to(written: CutWrite) -> CutPosition | None:
    """what a cut's pass answers its claim: the positions its version reached, or None when it listed nothing."""
    return written.reached if written.wrote is Wrote.WRITTEN else None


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

    async def advance(cut: CutKey, standing: CutStanding) -> CutPosition | None:
        written = await write_cut_update(at, writer, specs[cut], standing)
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
#: bucket it is kept in
SET_POSITION_PREFIX: Final = "file-set-position"

#: how many times a pass writes the set's position again after a compare-and-set lost to another process's: each loss
#: is another process's newer position, merged in, so a second try nearly always lands; past this many the position
#: stays as the other processes left it (each a true "at least") and the next pass, a data change's, moves it
_POSITION_TRIES: Final = 8

#: set positions found absent from their key and re-derived from the cuts' own listings (one ``live.json`` a cut)
_REDERIVED = counter(
    "file_set_position_rederived_total",
    description="file sets whose position (every cut at least this far) was absent from its NATS key and was "
    "re-derived from the cuts' own listings, one live.json read a cut, no data read",
)


def set_position_key(set_name: str, prefix: str = SET_POSITION_PREFIX) -> str:
    """the NATS key holding a set's position: ``<prefix>.<set segments>`` (the set's ``/`` as the key's ``.``).

    :param set_name: the file set's name (``/``-separated plain segments)
    :ptype set_name: str
    :param prefix: the key's leading token (:data:`SET_POSITION_PREFIX`)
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
        process's, or another process's); None with :attr:`start`
    :ivar advanced: this pass moved the set's key
    :ivar read_costs: the set's one read of the changes' keys (``moved_keys``: list blocks, delta files and key rows);
        no read when the set was already at the copy's position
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


def _encoded(position: CutPosition) -> bytes:
    return json.dumps(dict(sorted(position.items())), separators=(",", ":")).encode()


async def _read_position(
    positions: KvBucketLike, key: str, tables: Sequence[str]
) -> tuple[CutPosition | None, int | None]:
    """the set's position by its key (one KV read) and the entry's revision; the position None when the key is absent
    or names no position for a table of the pass (a source table added to the set), the revision None when absent."""
    entry = await positions.get_entry(key=key)
    if entry is None:
        return None, None
    value, revision = entry
    held = json.loads(value)
    if not all(isinstance(held.get(table), str) for table in tables):
        return None, revision
    return frozen({table: held[table] for table in tables}), revision


async def _rederived(
    writer: FileSetWriter, set_name: str, specs: Mapping[str, FileSetSpec], at: UpdatePass
) -> tuple[CutPosition | None, int]:
    """the set's position from the cuts' own listings (``live.json`` alone, a cut): per table, the lowest any cut
    records. A cut with no file is left out (its first file is a full, made from the copy at its own time); None when
    no cut has one."""
    listed: list[CutPosition] = []
    for cut in specs:
        standing = standing_of(await writer.live_positions(set_name, cut))
        if isinstance(standing, Recorded):
            listed.append(standing.reached)
    tables = tuple(at.wanted)
    lowest = _lowest(listed, tables, at.wanted)
    return (frozen(lowest) if listed and len(lowest) == len(tables) else None), len(specs)


def _named(moved: MovedKeys, specs: Mapping[str, FileSetSpec], rule: CutRule, every: bool) -> tuple[str, ...]:
    """the set's cuts the read's keys and cleared prefixes are filed under, in the set's order: a key's own cut, every
    scope cut for a delete of no scope (``EVERY_SCOPE_CUT``), every cut but the shared one for a prefix of no scope
    (``EVERY_CUT``); every cut for a set cut whole. Read off each table's cut counts and filed clears (a row a cut,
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


def _held_at(position: CutPosition, moved: MovedKeys, updates: Sequence[CutUpdate], wanted: CutPosition) -> CutPosition:
    """the set's position after the pass: per table, the lowest of what the read reached (where the table stays put
    when its keys are unknown) and where each named cut stands in content. A cut advanced stands at its version's
    reach, one with nothing moved at its read's, a current one holds nothing back; a cut held elsewhere, lost, failed,
    that cannot advance, that has no file or that was answered :attr:`Wrote.RESET` holds the table at the position the
    pass read. Never below it."""
    stands: list[CutPosition] = [
        {
            name: position[name] if table.verdict is KeysVerdict.UNKNOWN else table.recorded
            for name, table in moved.tables.items()
            if name in position
        }
    ]
    for update in updates:
        outcome = update.outcome.outcome
        if outcome is Outcome.CURRENT:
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
            and write.wrote is not Wrote.RESET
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
) -> tuple[CutPosition, bool]:
    """the set's position written by compare-and-set at the revision the pass read (create-only when the key was
    absent); on a loss, merged with the position found by the higher per table and written again, until it lands or
    the position found already holds it. The position as the key now holds it, and whether this pass wrote it."""
    value, at = dict(reached), revision
    if value == dict(start):
        return start, False
    for _ in range(_POSITION_TRIES):
        if at is None:
            landed = await positions.create(key=key, value=_encoded(value))
        else:
            landed = await positions.update(key=key, value=_encoded(value), revision=at)
        if landed is not None:
            return frozen(value), True
        found, at = await _read_position(positions, key, tuple(value))
        if found is not None:
            merged = _highest(value, found, wanted)
            if merged == dict(found):
                return found, False
            value = merged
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
) -> tuple[CutPosition | None, int | None, bool, int]:
    """the set's position the pass reads from and its key's revision: its key's (one KV read), or, absent, re-derived
    from the cuts' listings and created (another process's, when it created the key first). Whether it was
    re-derived, and the listings read."""
    tables = tuple(at.wanted)
    position, revision = await _read_position(positions, key, tables)
    if position is not None:
        return position, revision, False, 0
    position, listings = await _rederived(writer, set_name, specs, at)
    _REDERIVED.inc()
    log.warning(
        "file set: the set's position was absent from its key; re-derived from the cuts' own listings",
        extra={"extra_data": {"set": set_name, "key": key, "listings_read": listings, "position": position}},
    )
    if position is None:
        return None, revision, True, listings
    if revision is None:
        created = await positions.create(key=key, value=_encoded(position))
    else:
        created = await positions.update(key=key, value=_encoded(position), revision=revision)
    if created is None:
        # another process wrote the key first: its position is as true, and its revision the one to advance from
        found, revision = await _read_position(positions, key, tables)
        return (position if found is None else found), revision, True, listings
    return position, created, True, listings


async def update_set(
    positions: KvBucketLike,
    lease: KVLease | None,
    writer: FileSetWriter,
    at: UpdatePass,
    cuts: Sequence[FileSetSpec],
    *,
    concurrency: int,
    key_prefix: str | None = None,
    position_prefix: str = SET_POSITION_PREFIX,
    choices: VersionChoices | None = None,
    claims: CutClaims | None = None,
) -> SetUpdate:
    """one pass over a whole set: the set's position read by key, the new changes' keys read ONCE from it, the cuts
    they name claimed and written (each under its lease, at most ``concurrency`` at once, each from its own listing),
    and the set's position advanced by compare-and-set to the lowest every named cut reached.

    The key's bucket is the caller's, declared as the repo's buckets are: memory storage, replicated (R3), no TTL.
    Nothing else is kept: the cuts' listings stay the truth, and a lost key is re-derived from them.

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
    :param position_prefix: the set position's key's leading token (:func:`set_position_key`)
    :ptype position_prefix: str
    :param choices: each named cut's version choice (its number, time, reset rule and computed tables), asked with the
        cut and its live record under its claim (:data:`VersionChoices`); None for the defaults
        (:class:`VersionChoice`), every cut alike, and the record read at the write as before
    :ptype choices: VersionChoices | None
    :param claims: the caller's long-lived claims, announcing to its landed notes and pushing skips to its follow;
        None builds claims over ``lease``
    :ptype claims: CutClaims | None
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
    key = set_position_key(set_name, position_prefix)
    position, revision, rederived, listings = await _start_of(positions, key, writer, set_name, specs, at)
    nothing = SetUpdate(set_name, position, rederived, listings, (), (), position, False, _NO_COSTS)
    if position is None or reaches(Recorded(reached=position), at.wanted):
        return nothing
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
        )
    try:
        read_costs = made.costs(moved, [])
        named = _named(moved, specs, rule, at.every)
        done: dict[CutKey, CutWrite] = {}

        async def advance(cut: CutKey, standing: CutStanding) -> CutPosition | None:
            written = CutWrite(cut, Wrote.NO_FILE, _NO_COSTS)
            if isinstance(standing, Recorded):
                start = _own_start(standing.reached, position)
                async with making(at.pool) as tally:
                    shared = moved if start is None else None
                    # the cut's own choice, asked inside its tally (whatever the caller runs to make it is the cut's
                    # cost) and only now: held, behind and with a file, so a cut this pass never writes asks nothing.
                    # Asked with the cut's live record, read here once and handed on to the write, which numbers the
                    # version from it instead of reading it again. None keeps the defaults and the read at the write
                    # (a cut that writes nothing then reads no record), the same path as a caller giving no choices
                    live = None if choices is None else await _live_of(writer, set_name, cut.cut)
                    choice = None if live is None or choices is None else await choices(cut, live)
                    written = await _pass(at, writer, specs[cut.cut], cut, standing, tally, shared, start, choice, live)
            done[cut] = _logged(written)
            return _advanced_to(written)

        outcomes = await held.advance_behind(
            [(CutKey(set_name, cut), at.wanted) for cut in named], concurrency=concurrency, advance=advance
        )
    finally:
        if moved.segment is not None:
            moved.segment.close()
    updates = tuple(CutUpdate(outcome, done.get(outcome.cut)) for outcome in outcomes)
    reached, advanced = await _stored(
        positions, key, revision, position, _held_at(position, moved, updates, at.wanted), at.wanted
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
            }
        },
    )
    return SetUpdate(set_name, position, rederived, listings, named, updates, reached, advanced, read_costs)
