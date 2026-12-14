"""the worker's half of a cut's full: the cut's rows of each copy table, read from the copy's own parts of the cut's
scope, into a result slot (:meth:`~threetears.core.collections.file_sets.FileSetWriter.write_cut_full` is the serving
half, and writes them).

**Why here** (the reports owner's ruling, 2026-12-11 22:33Z, "3tears owns the whole full write of a file set"). A
cut's full (its one true no-data cold start, or the rewrite after a reset's clear) is every row of the cut, so it is
read whole by definition. The reports pod read it itself (``browser_files.browser_changes_job``: its own walk of the
version's files, its own state filter, its own newest time) and handed the rows back to
:meth:`~threetears.core.collections.file_sets.FileSetWriter.write_full`. The read is the store's layout and the write
is the file set's, so both are here, and a consumer says only which tables, which scope and which columns.

**Read by its scope, a table at a time.** A table split by the cut's scope column (its version's recorded rule,
``copy_parts.recorded_rule_of``) is read from its parts of that scope and its parts of many (a pack, a hashed name,
the whole), never another scope's part; a table held otherwise is read part by part and filtered to the scope. A
table declared with no scope column (a shared lookup) is read whole: it ships whole in every cut. Each table's rows of
the cut are written into the result slot before the next table is read, so the worker holds one table's rows of one
cut at a time (:attr:`CutFullRead.most_rows_held`); the parts are mapped (their pages the store's) and only the cut's
rows are copied.

**What it answers.** The rows' names in the slot, the rows the mapped parts held (read), the cut's rows written
into the slot (what a consumer counts as written), the newest instant among the
declared time columns of the cut's rows (as seconds, rounded to the microsecond half to even, so a version's data time
is the same whichever writer made it), and the distinct values of a declared group column the cut's rows name (a
consumer's derived tables are recomputed for them): plain data, a few hundred names at most.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from threetears.core.arrow_distinct import distinct_scopes
from threetears.core.arrow_keys import instant_seconds
from threetears.core.collections.copy_parts import WHOLE_PART, part_scope, recorded_rule_of
from threetears.core.few_values import few_values
from threetears.core.process_workers import JobCost
from threetears.core.shared_arrow import PiecedSlot, SegmentSlot, TablePartFiles, VersionFile, version_parts

if TYPE_CHECKING:
    # the record's type only: ``file_sets`` imports this module, so this names it for the checker alone
    from threetears.core.collections.file_sets import FileSetVersion

__all__ = ["CutFull", "CutFullRead", "CutFullSpent", "cut_full_rows_job", "cut_own_bytes", "read_columns"]

#: a cut table as it crosses to the worker: its name, the columns read (the copy's order), the columns written (the
#: file set's order), and the column the cut slices it by (None: shipped whole in every cut)
CutTablePlain = tuple[str, tuple[str, ...], tuple[str, ...], str | None]

#: the name a table's rows take in the result slot: ``r<n>``, ``n`` its place among the tables asked
_ROWS: Final = "r"
#: a microsecond in seconds' terms
_MICROS: Final = 1_000_000


@dataclass(frozen=True, slots=True)
class CutFullRead:
    """what :func:`cut_full_rows_job` answered, as the serving process reads it (:meth:`of`).

    :ivar entries: each table that holds a row of the cut and its rows' name in the result slot
    :ivar rows_read: the rows the parts it mapped held (before the cut's filter)
    :ivar rows_written: the cut's rows it wrote into the result slot, every table's (after the cut's filter): the
        copy rows the full holds
    :ivar newest_micros: the newest instant among the declared time columns of the cut's rows, in microseconds since
        the epoch; None when no row names one
    :ivar groups: the distinct values of the declared group column the cut's rows name, as text, sorted
    :ivar parts_mapped: the part files it mapped
    :ivar most_rows_held: the most rows of the cut it held at once: the largest table's rows of the cut
    """

    entries: tuple[tuple[str, str], ...]
    rows_read: int
    rows_written: int
    newest_micros: int | None
    groups: tuple[str, ...]
    parts_mapped: int
    most_rows_held: int

    @classmethod
    def of(cls, answer: tuple[Any, ...]) -> CutFullRead:
        """the job's answer, a plain tuple of these fields in order (a worker hands back plain data only).

        :param answer: the job's answer
        :ptype answer: tuple
        :return: it, read
        :rtype: CutFullRead
        """
        entries, rows_read, rows_written, newest, groups, mapped, most = answer
        return cls(
            tuple((str(t), str(n)) for t, n in entries),
            int(rows_read),
            int(rows_written),
            None if newest is None else int(newest),
            tuple(groups),
            int(mapped),
            int(most),
        )


@dataclass(frozen=True, slots=True)
class CutFull:
    """what :meth:`~threetears.core.collections.file_sets.FileSetWriter.write_cut_full` answers.

    :ivar record: the version's record as the write answered it (``FileSetVersion``: its live chain, its time index,
        whether another writer had listed it already, what the write job cost)
    :ivar read: what the read of the cut's rows answered (:class:`CutFullRead`)
    :ivar read_cost: what the read job cost, measured in its worker (``process_workers.JobCost``)
    :ivar data_time: the version's data time as written: its rows' newest, never before the cut's last; the last with
        none; the write's own moment with neither
    :ivar reserved_bytes: the most bytes the read's result held of the store's room as it was written (its first piece,
        sized to the cut's own parts, :func:`cut_own_bytes`, and each piece it grew by: ``MappedSegment.
        reserved_bytes``); 0 when the read wrote nothing
    :ivar written_bytes: the bytes the read's result holds: the cut's rows as the full is written from them
    """

    record: FileSetVersion
    read: CutFullRead
    read_cost: JobCost
    data_time: datetime
    reserved_bytes: int = 0
    written_bytes: int = 0


@dataclass(frozen=True, slots=True)
class CutFullSpent:
    """the read a refused full had done, carried on the refusal: when
    :meth:`~threetears.core.collections.file_sets.FileSetWriter.write_cut_full`'s write is refused because the version
    is listed already or overtaken (``file_set_files.VersionOvertakenError``, ``VersionListedOtherwiseError``), the
    error raised is the write's own, and this rides on it (:meth:`on`), so its caller still counts the work the read
    did. WHY on the error, not an answer: the refusal is the write's outcome, caught by its type as before; a second
    return path for the same outcome would make every caller handle both.

    :ivar read: what the read of the cut's rows answered
    :ivar read_cost: what the read job cost, measured in its worker
    """

    read: CutFullRead
    read_cost: JobCost

    #: the attribute it rides on the refusal under
    ATTRIBUTE: ClassVar[str] = "cut_full_spent"

    def onto(self, error: BaseException) -> None:
        """carry this on a refusal (its attributes, so it crosses a pickle whole, ``errors.PicklesWhole``).

        :param error: the refusal raised
        :ptype error: BaseException
        """
        vars(error)[self.ATTRIBUTE] = self

    @classmethod
    def on(cls, error: BaseException) -> CutFullSpent | None:
        """the read a refused full had done, as its refusal carries it; None for an error that carries none.

        :param error: the refusal caught
        :ptype error: BaseException
        :return: what the read answered and cost, or None
        :rtype: CutFullSpent | None
        """
        held = getattr(error, cls.ATTRIBUTE, None)
        return held if isinstance(held, cls) else None


def _split_by(files: TablePartFiles, scope_column: str | None) -> bool:
    """whether a table's parts are cut a part per value of ``scope_column``, as its version recorded the rule its parts
    were cut by (its columns file's footer: one small read, no part mapped). A table recording none is read part by
    part and filtered, as one cut otherwise is."""
    split = False
    if scope_column is not None and files.columns is not None:
        with pa.memory_map(str(files.columns.path), "r") as source:
            rule = recorded_rule_of(ipc.open_file(source).schema)
        split = rule is not None and rule.split and rule.scope_column == scope_column
    return split


def _wanted(files: TablePartFiles, scope: str | None, split: bool) -> list[tuple[VersionFile, bool]]:
    """the files that may hold a row of the scope (every file for every scope), in part-name order (the table written
    whole under :data:`WHOLE_PART`), each with whether its rows are the scope's alone (no filter wanted)."""
    named: dict[str, VersionFile] = dict(files.parts)
    if files.whole is not None:
        named[WHOLE_PART] = files.whole
    wanted: list[tuple[VersionFile, bool]] = []
    for part in sorted(named):
        held = part_scope(part) if split else None
        if scope is None or held is None or held == scope:
            wanted.append((named[part], split and held is not None))
    return wanted


def _cut_rows(
    wanted: Sequence[tuple[VersionFile, bool]], read: Sequence[str], scope_column: str | None, scope: str | None
) -> tuple[Any, int]:
    """a table's rows of the cut (its read columns), from the files wanted, and the rows the files held; None for no
    file. Each file mapped (its pages the store's); a file of many scopes filtered to the cut's, by its scope column."""
    pieces = []
    held = 0
    for file, own in wanted:
        with pa.memory_map(str(file.path), "r") as source:
            rows = ipc.open_file(source).read_all()
        held += rows.num_rows
        rows = rows.select(list(read)).replace_schema_metadata(None)
        if scope_column is not None and scope is not None and not own:
            kind = rows.schema.field(scope_column).type
            rows = rows.filter(pc.equal(rows[scope_column], pa.scalar(scope, kind)))
        pieces.append(rows)
    return (pa.concat_tables(pieces) if pieces else None), held


def _newest_seconds(rows: Any, time_columns: Sequence[str]) -> list[pa.Array]:
    """the newest instant of each of the declared time columns the rows hold, as seconds (``arrow_keys.
    instant_seconds``: a timestamp, a number of seconds, or ISO text), one value an array; none for a column holding
    no instant."""
    found: list[pa.Array] = []
    for column in time_columns:
        if column in rows.column_names and rows.num_rows:
            found.append(pa.repeat(pc.max(instant_seconds(rows.column(column)), skip_nulls=True), 1))
    return found


def _newest_micros(seconds: Sequence[pa.Array]) -> int | None:
    """the newest of some instants in seconds, to the microsecond, rounded half to even (as Python's ``round`` and
    numpy's round a float): the one time a job answers, made Python through 3tears' capped door. None for none."""
    joined = pc.drop_null(pa.concat_arrays([pa.array([], pa.float64()), *seconds]))
    newest: int | None = None
    if len(joined):
        value: list[float] = few_values(pa.repeat(pc.max(joined), 1), at_most=1)
        newest = int(np.round(value[0] * _MICROS))
    return newest


def cut_own_bytes(store_root: str, version: str, tables: Sequence[tuple[str, str | None]], scope: str | None) -> int:
    """the bytes of the part files that hold the cut's rows alone, for the tables a full reads: what its read writes,
    known before it reads (blocking: the version's manifest, and each split table's columns file's footer, one small
    read). A table's parts of the cut's own scope (split by it, :func:`_split_by`); every file of a table shipped whole
    in every cut (no scope column) and every file of a cut of every scope (``scope`` None), which are the cut's. A part
    of many scopes (a pack), and a table not split by the scope, count nothing: the cut's share of them is known only
    once read, and the result grows for it as it is written (:class:`~threetears.core.shared_arrow.PiecedSlot`).

    **Why** (reports, dev 2026-12-14, after the 2026.11.03 history load): the read's result was reserved at every
    file of its tables (``atables_bytes``), every scope's, though it writes one scope's rows. Race detail's cut asked a
    4,152,008,156-byte slot of an 8,589,934,592-byte store holding two versions (about 4.6 GB), and every one of its
    102 cuts was refused every move. This is the first piece's size; the read writes about it, and grows past it only
    by what it writes.

    :param store_root: the copy's store
    :ptype store_root: str
    :param version: the copy's version, held by the caller
    :ptype version: str
    :param tables: each table read and the column the cut slices it by (None: shipped whole)
    :ptype tables: Sequence[tuple[str, str | None]]
    :param scope: the cut's scope value; None for a cut of every scope
    :ptype scope: str | None
    :return: bytes
    :rtype: int
    :raises FileNotFoundError: when the version is gone
    """
    parts = version_parts(store_root, version)
    own = 0
    for name, scope_column in tables:
        files = parts.get(name)
        if files is None:
            continue
        whole = scope is None or scope_column is None
        split = not whole and _split_by(files, scope_column)
        own += sum(file.nbytes for file, alone in _wanted(files, scope, split) if whole or alone)
    return own


def _slot_of(plain: tuple[str, str, int] | tuple[str, str, int, int, str, bytes, int]) -> SegmentSlot | PiecedSlot:
    """the result's slot again, in the worker, from :func:`cut_full_rows_job`'s plain ``slot``."""
    if len(plain) == 3:
        root, slot_id, max_bytes = plain
        return SegmentSlot(root=root, slot_id=slot_id, max_bytes=max_bytes)
    return PiecedSlot.of_plain(plain)


def cut_full_rows_job(
    store_root: str,
    version: str,
    tables: tuple[CutTablePlain, ...],
    scope: str | None,
    time_columns: tuple[str, ...],
    group_column: str | None,
    slot: tuple[str, str, int] | tuple[str, str, int, int, str, bytes, int],
) -> tuple[Any, ...]:
    """in a worker: a cut's every row of each table at ``version`` of the copy (a full), written into the slot a
    table at a time (the module's docstring).

    Key: the cut's scope, a table's parts of it named by the version's manifest (``shared_arrow.version_parts``); rows
    touched: the cut's rows of each table, and the rows of any part of many scopes it shares (a pack). Never another
    scope's part of a table split by the scope. A table with no scope column, and every table of a cut of every scope
    (``scope`` None), is read whole: that is its cut.

    :param store_root: the copy's store
    :ptype store_root: str
    :param version: the copy's version, leased by the caller
    :ptype version: str
    :param tables: each table: name, the columns read (the copy's order), the columns written, its scope column
    :ptype tables: tuple
    :param scope: the cut's scope value (a state's code); None for a cut of every scope
    :ptype scope: str | None
    :param time_columns: the columns whose newest instant is the rows' data time (each read where a table holds it)
    :ptype time_columns: tuple[str, ...]
    :param group_column: the column whose distinct values the answer names; None for none
    :ptype group_column: str | None
    :param slot: the result's slot as plain data (``process_workers`` hands nothing else): a slot in pieces'
        (:meth:`~threetears.core.shared_arrow.PiecedSlot.plain`, as :meth:`~threetears.core.collections.file_sets.
        FileSetWriter.write_cut_full` reserves it), or one slot's root, id and bytes
    :ptype slot: tuple
    :return: :class:`CutFullRead`'s fields as a plain tuple: the rows' names, the rows read, the rows written, the
        newest instant, the groups, and what it mapped and held
    :rtype: tuple
    """
    parts = version_parts(store_root, version)
    entries: list[tuple[str, str]] = []
    seconds: list[pa.Array] = []
    groups: list[pa.Array] = []
    read = written_rows = mapped = most = 0
    with _slot_of(slot).writing() as step:
        for index, (name, columns, written, scope_column) in enumerate(tables):
            files = parts.get(name)
            if files is None:
                continue
            wanted = _wanted(files, scope, _split_by(files, scope_column))
            rows, held = _cut_rows(wanted, columns, scope_column, scope)
            read += held
            mapped += len(wanted)
            if rows is None:
                continue
            most = max(most, rows.num_rows)
            seconds += _newest_seconds(rows, time_columns)
            if group_column is not None and group_column in rows.column_names:
                groups.append(pc.unique(rows.column(group_column)).cast(pa.string()))
            if rows.num_rows:
                rows_name = f"{_ROWS}{index}"
                step({rows_name: rows.select(list(written))})
                entries.append((name, rows_name))
                written_rows += rows.num_rows
            # the table's rows are in the slot now: let go before the next table is read
            del rows
    # the groups cross back as the few hundred names they are, made distinct in Arrow by the shared helper
    named = distinct_scopes(pc.drop_null(pa.concat_arrays(groups)), "") if groups else ()
    return (tuple(entries), read, written_rows, _newest_micros(seconds), tuple(named), mapped, most)


def read_columns(
    columns: Sequence[str], source: Any, scope_column: str | None, time_columns: Sequence[str]
) -> tuple[str, ...]:
    """the columns a cut table is read by: the columns its file set declares, the time columns it holds and its scope
    column, in the copy's order (the columns the full's rows, newest time and filter need, and no other).

    :param columns: the columns the file set declares for it
    :ptype columns: Sequence[str]
    :param source: the copy table's schema
    :ptype source: pyarrow.Schema
    :param scope_column: the column the cut slices it by, or None
    :ptype scope_column: str | None
    :param time_columns: the declared time columns
    :ptype time_columns: Sequence[str]
    :return: the columns, in the copy's order
    :rtype: tuple[str, ...]
    """
    wanted = {*columns, *(c for c in time_columns if c in source.names)}
    if scope_column is not None:
        wanted.add(scope_column)
    return tuple(c for c in source.names if c in wanted)
