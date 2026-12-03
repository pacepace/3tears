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
cannot be said exactly in the file-set table's key (``moved_rows.PREFIX_UNSAYABLE``) makes its table one that cannot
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
``concurrency`` held by this process at once. Nothing is held between passes.

**What it costs, counted** (``cut_update_costs``): one tally per cut written: delta files and key rows read, list
blocks, parts mapped, values compared and rows taken, files, bytes and rows written, the L3 requests sent while it ran
(0), and every worker job's CPU and added memory by stage.

Nothing here knows who reads a page: work is caused by a data change, never by a page load.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Final

import pyarrow as pa

from threetears.core.collections.cut_claims import (
    CUT_LEASE_PREFIX,
    CutClaims,
    CutKey,
    CutOutcome,
    CutPosition,
    CutStanding,
    Recorded,
)
from threetears.core.collections.cut_update_costs import CutUpdateCosts, Making, making
from threetears.core.collections.epoch_change import EpochChangeReader
from threetears.core.collections.file_sets import FileSetSpec, FileSetVersion, FileSetWriter, SegmentRows
from threetears.core.collections.moved_keys import (
    FileAsk,
    JobPool,
    KeysVerdict,
    MovedKeys,
    MovedSource,
    moved_keys,
)
from threetears.core.collections.moved_rows import PREFIX_UNSAYABLE, CopyAt, MovedRows, RowsVerdict, moved_rows
from threetears.core.coordination import KVLease
from threetears.core.frozen_state import EMPTY, frozen
from threetears.core.process_workers import ProcessWorkers
from threetears.observe import get_logger

__all__ = [
    "CannotAdvance",
    "CannotAdvanceKind",
    "CutUpdate",
    "CutWrite",
    "UpdatePass",
    "Wrote",
    "update_cut",
    "update_cuts",
    "write_cut_update",
]

log = get_logger(__name__)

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


class CannotAdvanceKind(StrEnum):
    """which stage found that a table cannot be advanced by its keys."""

    #: its moved keys are unknown (``KeysVerdict.UNKNOWN``: ``MovedTable.why``), found before the copy is read
    KEYS_UNKNOWN = "keys unknown"
    #: the copy refused the keyed read (``RowsVerdict.CANNOT_ADVANCE`` with its keys known: ``PartNotInKeyOrderError``,
    #: ``MisshapenTableError``); the next pass reads the same keys again
    COPY_REFUSED = "the copy refused the keyed read"
    #: a key prefix the change cleared cannot be said exactly in the file-set table's key (``moved_rows.PREFIX_UNSAYABLE``),
    #: found before the copy is read
    PREFIX_UNSAYABLE = "a cleared prefix the file-set key cannot say"


@dataclass(frozen=True, slots=True)
class CannotAdvance:
    """one table of one cut that this pass cannot advance by its keys, and why: a typed result with nothing behind it.
    Nothing republishes, rebuilds or replaces the table or the cut; the cut stands where its listing stands, and the
    pass counts it (``CutUpdateCosts.cannot_advance``).

    :ivar cut: the cut
    :ivar table: the table
    :ivar kind: which stage found it
    :ivar why: the reason, as the stage that found it says it (``MovedTable.why``, or the keyed read's refusal)
    :ivar upto: the copy's position for the table (``MovedTable.upto``), for the log line
    """

    cut: CutKey
    table: str
    kind: CannotAdvanceKind
    why: str
    upto: str


@dataclass(frozen=True, slots=True)
class CutWrite:
    """one cut's pass, as it ended.

    :ivar cut: the cut
    :ivar wrote: what it wrote
    :ivar costs: what it cost (zero reads for :attr:`Wrote.NO_FILE`; on a set's pass, :func:`update_set`, the shared
        read of the changes' keys is the set's, :attr:`SetUpdate.read_costs`, never a cut's)
    :ivar version: the version's record, for :attr:`Wrote.WRITTEN`; None otherwise
    :ivar start: the positions the file starts from (the listing's), for :attr:`Wrote.WRITTEN`
    :ivar reached: the positions it reaches, for :attr:`Wrote.WRITTEN`: what the next pass starts from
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
        when the pass wrote nothing, ``HELD_ELSEWHERE`` with nothing read, ``CURRENT``, ``LOST``, ``FAILED``)
    :ivar write: the pass; None when none ran (held elsewhere, current) or it failed
    """

    outcome: CutOutcome
    write: CutWrite | None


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
            why=table.why or table.verdict.value,
            upto=table.upto,
        )
        for table in moved.tables.values()
        if table.verdict is KeysVerdict.UNKNOWN
    )


def _refused(cut: CutKey, rows: MovedRows) -> tuple[CannotAdvance, ...]:
    """each table the copy refused to read by key, or whose cleared prefix its file-set key cannot say."""
    stuck: list[CannotAdvance] = []
    for table in rows.tables.values():
        if table.verdict is RowsVerdict.CANNOT_ADVANCE:
            why = table.why or table.verdict.value
            unsayable = why.partition(":")[0] == PREFIX_UNSAYABLE
            stuck.append(
                CannotAdvance(
                    cut=cut,
                    table=table.table,
                    kind=CannotAdvanceKind.PREFIX_UNSAYABLE if unsayable else CannotAdvanceKind.COPY_REFUSED,
                    why=why,
                    upto=table.moved.upto,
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
) -> tuple[FileSetVersion, CutPosition]:
    """the cut's next version: its rows lent to the writer, its positions the listing's and the moved keys'.

    :raises LookupError: when the cut's listing went between the claim's read and this one
    """
    live = await writer.live(spec.set_name, spec.cut)
    if live is None:
        raise LookupError(f"file set {spec.set_name}/{spec.cut}: its listing went while the cut was claimed")
    reached = {name: table.recorded for name, table in moved.tables.items()}
    # the listing's own position for every table the file reaches: the range each table's keys were read from (on a
    # set's pass, a cut standing before the set's position starts from its own: nothing between named it)
    start = {name: standing.reached[name] for name in reached}
    upserts, deletes, cleared = _changes(rows)
    record = await writer.write_version(
        spec,
        int(live["version"]) + 1,
        upserts,
        deletes,
        data_time=at.data_time,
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
) -> CutWrite:
    """the reads and the write, inside one tally (``making``), so the L3 requests of all of them are counted. With
    ``shared`` (a set's one read, :func:`update_set`) the cut's keys are taken from it and it is not closed here;
    otherwise the cut's own range is read from ``start`` (the listing's, by default) and closed with the pass."""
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
    rows: MovedRows | None = None
    try:
        answer = CutWrite(cut, Wrote.CANNOT_ADVANCE, _NO_COSTS, cannot_advance=_unknown(cut, moved))
        if not answer.cannot_advance:
            rows = await moved_rows(made.pool, moved, spec, at.copy, every=at.every)
            answer = _decided(cut, rows)
        if answer.wrote is Wrote.WRITTEN and rows is not None:
            record, reached = await _write(at, writer, spec, standing, moved, rows)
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
        else:
            answer = CutWrite(
                cut,
                answer.wrote,
                made.costs(counted, [] if rows is None else [rows]),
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
    """a pass that wrote nothing, said in the log with why."""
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


async def write_cut_update(at: UpdatePass, writer: FileSetWriter, spec: FileSetSpec, standing: CutStanding) -> CutWrite:
    """one claimed cut's next file, for one pass: what moved since its listing, the copy's rows of it, written as its
    next version; or nothing, and why (:class:`Wrote`). Run under the cut's claim (:func:`update_cuts`).

    :param at: what the pass reads from
    :ptype at: UpdatePass
    :param writer: the file-set writer over the volume
    :ptype writer: FileSetWriter
    :param spec: the cut's files, as the caller's definition makes them
    :ptype spec: FileSetSpec
    :param standing: where the cut's listing stands, read under the claim
    :ptype standing: CutStanding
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
            answer = await _pass(at, writer, spec, cut, standing, made)
    return _logged(answer)


def _advanced_to(written: CutWrite) -> CutPosition | None:
    """what a cut's pass answers its claim: the positions its version reached, or None when it listed nothing."""
    return written.reached if written.wrote is Wrote.WRITTEN else None


async def update_cuts(
    lease: KVLease,
    writer: FileSetWriter,
    at: UpdatePass,
    cuts: Sequence[FileSetSpec],
    *,
    concurrency: int,
    key_prefix: str = CUT_LEASE_PREFIX,
) -> tuple[CutUpdate, ...]:
    """one pass over cuts: each claimed (``cut_claims.CutClaims``, a lease a cut), its next file written by
    :func:`write_cut_update` when this process holds it and its listing is behind ``at.wanted``; at most
    ``concurrency`` held at once. A cut another process holds is skipped with nothing read.

    :param lease: the process's lease over its leases bucket
    :ptype lease: KVLease
    :param writer: the file-set writer over the volume (where each cut stands is read through it)
    :ptype writer: FileSetWriter
    :param at: what the pass reads from
    :ptype at: UpdatePass
    :param cuts: each cut's files, in the order to try them
    :ptype cuts: Sequence[FileSetSpec]
    :param concurrency: the most cuts this process works on at once
    :ptype concurrency: int
    :param key_prefix: the claims' lease keys' leading token (``CutClaims(key_prefix=)``), the caller's, so a cut's
        claim is never another lease's key in a shared leases bucket
    :ptype key_prefix: str
    :return: each cut's claim and pass, in the order given
    :rtype: tuple[CutUpdate, ...]
    :raises ValueError: when ``concurrency`` is below one
    """
    specs = {CutKey(spec.set_name, spec.cut): spec for spec in cuts}
    # this pass's answers, by cut: dropped with the pass (nothing is held between passes)
    done: dict[CutKey, CutWrite] = {}

    async def advance(cut: CutKey, standing: CutStanding) -> CutPosition | None:
        written = await write_cut_update(at, writer, specs[cut], standing)
        done[cut] = written
        return _advanced_to(written)

    claims = CutClaims(lease, listing=writer, advance=advance, key_prefix=key_prefix)
    outcomes = await claims.advance_behind([(cut, at.wanted) for cut in specs], concurrency=concurrency)
    return tuple(CutUpdate(outcome, done.get(outcome.cut)) for outcome in outcomes)


async def update_cut(
    lease: KVLease, writer: FileSetWriter, at: UpdatePass, spec: FileSetSpec, *, key_prefix: str = CUT_LEASE_PREFIX
) -> CutUpdate:
    """one cut's claim and pass (:func:`update_cuts` of one).

    :param lease: the process's lease over its leases bucket
    :ptype lease: KVLease
    :param writer: the file-set writer over the volume
    :ptype writer: FileSetWriter
    :param at: what the pass reads from
    :ptype at: UpdatePass
    :param spec: the cut's files
    :ptype spec: FileSetSpec
    :param key_prefix: the claims' lease keys' leading token
    :ptype key_prefix: str
    :return: its claim and pass
    :rtype: CutUpdate
    """
    (one,) = await update_cuts(lease, writer, at, [spec], concurrency=1, key_prefix=key_prefix)
    return one
