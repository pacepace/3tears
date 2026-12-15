"""A cut's rows for its file set's next version: each moved key looked up in the copy by key. The second stage of
"file sets that follow a copy".

Why: the keys that moved for a cut come from the delta files (:mod:`~threetears.core.collections.moved_keys`); what
the rows are now comes from the copy at the position reached, by key. A delta row may carry only the columns its write
set, so the values are the copy's, which has folded them. Whether a key is an upsert or a delete is whether the copy
holds it, never the delta file's flag (a recreated file's flags are L3's at recreate time): found, an upsert; absent,
a delete.

**Absent though written: refused, never a delete** (the owner's ruling). A key whose last word in the range is
written, vouched for by its file, that the copy does not hold while the range reaches the copy's position, is no
delete: the copy is past every change of the range, so it holds what the range wrote unless the change and the read
disagree on the key (reports' ``test_full_after_keys_unknown_reload``: a timestamp key spelled one way in the change
file and another in the copy; every written row went out as a delete and a page showed zero rows as current). The
advance raises :class:`WrittenKeysAbsentError` and writes nothing for the cut; late and loud, never wrong. How it is
told, by key, with no read more: the step (:func:`_written_absent`) matches each read's absent keys with the moved keys
it asked by (lent, the delete flag beside each), in the worker; the serving process takes out keys under a prefix the
range cleared (:func:`_past_clears`, over those keys alone, none in a healthy pass). Never refused: a key the range deleted, one no
file vouches for or named under two scopes (``moved_keys.DELETED_COLUMN`` null), one also asked as a delete naming no
scope, one under a cleared prefix, one the copy holds in another cut (that is found, a delete here as ever), any key of
a range that stopped short of the copy.

**The one read of the copy** is the keyed read in a worker (:func:`cut_rows_job`, over ``shared_copy.keyed_reads_job``,
``keyed_version_rows`` and ``keyed_parts.keyed_rows``), ONE job for the cut's tables: each key's part is named from
the key itself, only those parts are mapped, each is searched by binary search over its key columns, and only the
columns the file-set table holds are taken. Each table is one ``KeyedRead`` (two for a scope's cut taking every-scope
deletes too); its keys are the moved keys' own tables of the cut (``MovedTable.names_of_cut``), lent where they are
(``MappedSegment.lend``): the serving process copies none of them. The cut's rows come back in the job's result and
are lent to the file-set writer from there (``file_sets.SegmentRows``). Its cost is counted per table, never timed:
keys asked, parts mapped, key values compared, rows taken, rows emitted.

**Each table is read by the rule its version recorded** for its parts (``shared_copy.recorded_rule``, read in the
worker: the version's manifest once and each table's columns file footer, no part), never the copy's backend's rule of
the moment (``CopyAt.rules``), which is ahead of the parts between a re-rule and the table's next change. The key
coverage and whether the read's answer is the cut's as it stands are decided by that rule, in the same worker
(:func:`_reads_of`). A table whose version records no rule cannot advance, the refusal named.

**Around the read**: a part the read refuses (``PartNotInKeyOrderError``) or a table not in the shape its rule names
(``MisshapenTableError``) makes that table one that cannot advance by its keys (:attr:`RowsVerdict.CANNOT_ADVANCE`),
the refusal named, and the other tables of the cut are still read (never answered absent: absent means delete). The
per-cut step (:func:`cut_rows_step`, the job's ``KeyedStep``, in the same worker) lays each table's reads end to end
and, where the read's answer is not the cut's as it stands, trims it: a table keyed without its scope, whose found row
may be held under another scope (a delete here), whose key may be asked twice, or a read whose keys or types are not
the file-set table's.

**The transform** is a column select in the file-set table's order, typed as the file set declares it
(``FileSetSpec.tables``). Nothing is held between calls: each call reads the moved keys it is lent and the copy at the
version it is given, and compares with nothing from before.

**What is not a delta:** a table whose moved keys are unknown (``KeysVerdict.UNKNOWN``) is returned untouched, as one
that cannot advance by its keys; so is a table the read refuses. It is never read another way, and nothing here or
after writes the table whole in its place.

**A table keyed without its scope** (``PartRule.locator``) finds each key's part through its locator: a part a
scope, each in value order and saying so, searched by binary search part by part, never hashed whole. Its cost is the
bound ``keys * sum(ceil(log2(rows + 1)) + 1)`` over the locator's parts, counted in :attr:`TableCounts.located`.

**Prefix clears** pass through per table, as ``moved_keys`` filed them (``moved_keys.clears_of_cut``): a prefix naming
the cut's scope goes to the cut, one naming another scope does not, one naming a located value goes to the scope the
range's keys give it, and one that names neither goes to every cut of the table, the unscoped cut too
(:attr:`CutTableRows.unsplit`). Each reaches the writer as Arrow where the moved keys' job wrote it
(:attr:`CutTableRows.cleared`, lent). A prefix is said in the file-set table's key or not at all: a prefix whose
columns are not a leading slice of the file-set key, or that names a key column the copy holds as text compared by
value (``CopyAt.casts``: its rows' spelling is the copy's canonical one, which the prefix's text need not be), makes
the table one that cannot advance (:attr:`RowsReason.PREFIX_UNSAYABLE`), never widened or narrowed.

**Where it runs:** one job in a worker process (a ``SharedArrowPool``), every table of the cut in it; the rows and
deletes are in the job's result as shared Arrow, so the file-set writer takes them with no further copy.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from threetears.core.arrow_keys import CANONICAL_CASTS, PREFIX_WIDTH, rows_named, rows_not_named
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.file_sets import FileSetSpec, SegmentRows
from threetears.core.collections.shared_copy import (
    KEYED_READ_TABLES,
    KeyedAnswer,
    KeyedRead,
    KeyedReads,
    KeyedRefusal,
    KeyedStep,
    file_name,
    keyed_reads_job,
    keyed_refusal,
    recorded_rule,
)
from threetears.core.frozen_state import EMPTY
from threetears.core.shared_arrow import JobContext, MappedSegment, SegmentTables, version_files
from threetears.interfaces.errors import sendable_error
from threetears.observe import get_logger
from threetears.observe.metrics import counter

from threetears.core.collections.moved_keys import (
    CLEARED_COLUMNS,
    COUNT_COLUMN,
    DELETED_COLUMN,
    EVERY_CUT,
    JobPool,
    KeysVerdict,
    MovedKeys,
    MovedTable,
    UnknownReason,
    clears_of_cut,
)

__all__ = [
    "CannotAdvanceReason",
    "CopyAt",
    "CutTableRows",
    "MovedRows",
    "RowsReason",
    "RowsVerdict",
    "TableCounts",
    "WrittenKeysAbsentError",
    "cut_rows_job",
    "cut_rows_step",
    "moved_rows",
]

log = get_logger(__name__)

#: the pieces a job's result is written in: *assumed* 16 MiB, as the moved keys' job. A move's rows are a few
#: thousand of a few columns; a night's catch-up is more pieces, not a bigger one
_RESULT_PIECE_BYTES: Final = 16 << 20
#: a keyed read's asked keys as the step is given them (every column of the moved keys' table, its delete flag among
#: them), and its answer's tables (rows found, absent keys), as 3tears names them after the read (``{read}.rows``)
_ASKED, _ROWS, _ABSENT = KEYED_READ_TABLES
#: a table's upserts and deletes as :func:`cut_rows_step` names them in the job's result, after the table's name there,
#: and its written keys the copy does not hold (:class:`WrittenKeysAbsentError`)
_UPSERTS: Final = "u"
_DELETES: Final = "d"
_WRITTEN_ABSENT: Final = "w"
#: the row numbers a trim keeps each key's first row by: function-local to :func:`_first_of_each`
_ROW_NUMBER: Final = "_row"


class RowsReason(StrEnum):
    """why a table whose moved keys are known cannot advance, found before the copy is read (beside the copy's
    refusals, ``shared_copy.KeyedRefusal``)."""

    #: a prefix its change cleared cannot be said exactly in the file-set table's key (:func:`_unsayable`)
    PREFIX_UNSAYABLE = "prefix_unsayable"


#: why a table cannot advance by its keys (:attr:`CutTableRows.reason`), typed where it is decided: its moved keys are
#: unknown (``moved_keys.UnknownReason``), the copy refused its keyed read (``shared_copy.KeyedRefusal``, by the
#: refusal's type), or a cleared prefix the file-set key cannot say (:class:`RowsReason`). What every count and label
#: of such a table is by; its text (:attr:`CutTableRows.why`) is for the log alone
type CannotAdvanceReason = UnknownReason | KeyedRefusal | RowsReason

#: each table of a cut whose moved keys are known and that still cannot advance, by table and reason (the
#: ``KeyedRefusal`` or :class:`RowsReason` of :attr:`CutTableRows.reason`): the copy refused its keyed read, or a prefix its change cleared cannot be said in
#: its file-set key. Nothing is written for it or in its place; the next pass reads the same keys again. Counted where
#: :func:`_answer` decides it, in the serving process (a table whose keys are unknown is ``moved_keys_unknown_total``)
_CANNOT_ADVANCE = counter(
    "moved_rows_cannot_advance_total",
    description="tables of a file-set cut whose moved keys are known and that cannot advance, by table and reason "
    "(part_not_in_key_order, misshapen_table, unrecorded_rule, key_prefix: the copy refused the keyed read; "
    "prefix_unsayable: a cleared prefix the file-set key cannot say; lookup, unrecognised: any other refusal); nothing "
    "is written in its place",
    label_names=("table", "reason"),
)
#: each refusal of a cut's advance because keys its change wrote are absent from the copy past it, by table
#: (:class:`WrittenKeysAbsentError`): nothing is written for the cut. Counted where :func:`moved_rows` decides it
_WRITTEN_ABSENT_REFUSED = counter(
    "moved_rows_written_absent_total",
    description="file-set cut advances refused because keys the change wrote are absent from the copy that is past "
    "it (the keyed read and the change disagree on the keys: a delete would be wrong), by table; nothing is written",
    label_names=("table",),
)


class WrittenKeysAbsentError(RuntimeError):
    """a cut's advance refused: keys the range's change files say were WRITTEN (their last word in the range, vouched
    for by the file) are absent from the copy, whose position the range reaches. Written as deletes they would empty
    the cut of rows the copy holds (reports' ``test_full_after_keys_unknown_reload``: a timestamp key spelled one way
    in the change file and another in the copy, every written row shipped as a delete and the page showed zero rows
    as current). Late and loud, never
    wrong: nothing is written for the cut, which keeps its last good files and their true as-of positions.

    Never raised for a key whose absence is legitimate: one the range deleted (its flag), one no file vouches for (a
    keys-only file, one recreated or confirmed from L3: ``moved_keys._unvouched``), a key of a table keyed without its
    scope named under two scopes (``moved_keys._one_scope_word``), one also asked as a delete naming no scope, one under
    a prefix the range cleared, one the copy holds under another cut (a delete there, never absent), or any key of a
    range that stopped short of the copy (a later change the cut has not read may have deleted it).

    WHY not a ``ValueError`` or ``LookupError``: callers read both from :func:`moved_rows` as other answers (a
    definition the copy does not match; a table the version does not hold).

    :ivar table: the table
    :ivar cut: the cut
    :ivar start: the position the range starts after (``MovedTable.start``)
    :ivar upto: the copy's position the range reaches (``MovedTable.upto``)
    :ivar absent: how many written keys the copy does not hold (never their values: no key or row is said)
    """

    def __init__(self, table: str, cut: str, start: str, upto: str, absent: int) -> None:
        self.table = table
        self.cut = cut
        self.start = start
        self.upto = upto
        self.absent = absent
        super().__init__(
            f"file-set cut {cut!r}: {absent} key(s) of {table!r} that the change files from {start} to {upto} WROTE "
            "are absent from the copy at that position; nothing is written for the cut (written as deletes they would "
            "drop rows the copy holds). How to fix: the change files and the copy spell the key differently, or the "
            "copy did not apply the change. Compare the key columns' types and spelling in the table's delta files "
            "with the copy's (a timestamp's zone or precision, a NUMERIC's scale, a UUID's case: the copy's casts, "
            "CopyAt.casts), and check the copy holds the change at its position. Fix the writer or the copy; the cut "
            "advances once they agree. Never delete the cut's files to get past this."
        )

    def __reduce__(self) -> tuple[Any, ...]:
        """how the error pickles: rebuilt from its fields, so it crosses a process as itself.

        :return: the reduction
        :rtype: tuple
        """
        return type(self), (self.table, self.cut, self.start, self.upto, self.absent)


#: the SQL type of a key column held as text that the copy stores as a canonical instant (3tears ``_compared``)
_INSTANT_CAST: Final = "timestamptz"
#: the empty prefix as the writer takes it: a table of no column (every row of the table cleared)
_EMPTY_PREFIX: Final = pa.table({})


@dataclass(frozen=True, slots=True)
class _Declared:
    """one table of the cut as the set declares it: its file-set key (``FileSetTable.key``) and how its keys are
    filed under cuts (``MovedSource``).

    :ivar table: the table
    :ivar key: the file-set table's key
    :ivar scope_column: the column naming a row's scope; None for a table of no scope
    :ivar shared: a shared table
    :ivar every_cut: a table every cut reads whatever its rows' scope (``MovedSource.every_cut``): a cut keeps every
        row of it the copy holds, never trimmed by scope
    """

    table: str
    key: tuple[str, ...]
    scope_column: str | None
    shared: bool
    every_cut: bool = False


class RowsVerdict(StrEnum):
    """what a table's rows for the cut are: a delta (its upserts and deletes below), or a table that cannot advance
    by its keys this pass (its keys unknown, or the copy refused the keyed read: :attr:`CutTableRows.why`), for which
    nothing is written, by key or whole."""

    DELTA = "delta"
    CANNOT_ADVANCE = "cannot advance by its keys"


@dataclass(frozen=True, slots=True)
class CopyAt:
    """the pod's copy at the position the moved keys reach: a version of its shared store, which the caller holds a
    lease on while the jobs run, and what the store says of each table.

    :ivar root: the copy's store's directory
    :ivar version: the version, leased by the caller
    :ivar rules: each copy table's rule as the copy's backend holds it now (``SharedCopyBackend.rules``), read for one
        thing alone: which key column of a table keyed without its scope names one scope (``PartRule.locator``), the
        column a pass files a cleared locator value by (``cut_updates.UpdatePass.sources``). **Never what a part is
        read by**: a read of the version takes the rule the version recorded for the table's parts
        (``shared_copy.recorded_rule``), which the backend's may be ahead of until the table's next change re-cuts it
    :ivar schemas: each copy table's columns
    :ivar casts: per table, each key column's SQL type, for a column the copy holds as text compared by value
        (``keyed_parts.keyed_rows``' ``casts``); none for most
    """

    root: str
    version: str
    rules: Mapping[str, PartRule]
    schemas: Mapping[str, pa.Schema]
    casts: Mapping[str, Mapping[str, str]] = EMPTY


@dataclass(frozen=True, slots=True)
class TableCounts:
    """what one table's rows for the cut cost, counted (never timed).

    :ivar keys_asked: the cut's moved keys looked up, each once
    :ivar parts_mapped: the copy's part files mapped: the asked keys' alone (a locator's parts not among them)
    :ivar compared: the key values compared by the binary searches
    :ivar taken: the copy's rows taken
    :ivar upserts: the rows emitted as upserts
    :ivar deletes: the keys emitted as deletes
    :ivar located: the locator values compared finding the keys' parts (``keyed_parts.KeyedCounts.located``), for a
        table keyed without its scope; 0 for every other
    """

    keys_asked: int = 0
    parts_mapped: int = 0
    compared: int = 0
    taken: int = 0
    upserts: int = 0
    deletes: int = 0
    located: int = 0

    @property
    def emitted(self) -> int:
        """the rows emitted: upserts and deletes.

        :return: the count
        :rtype: int
        """
        return self.upserts + self.deletes


@dataclass(frozen=True, slots=True)
class CutTableRows:
    """one set table's rows for the cut.

    :ivar table: the table
    :ivar verdict: a delta, or it cannot advance by its keys
    :ivar why: why it cannot advance, as text for the log: the moved keys' own (``MovedTable.why``), the keyed read's
        refusal (``PartNotInKeyOrderError: ...``, ``MisshapenTableError: ...``) or the prefix it cannot say; None for a
        delta. Never read for the reason: that is :attr:`reason`
    :ivar moved: the table's moved keys as they were given (untouched)
    :ivar upserts: the rows the copy holds of the cut's moved keys, in the file-set table's schema; None for none
    :ivar deletes: the cut's moved keys the copy does not hold in the cut, the key columns alone; None for none
    :ivar prefixes: the prefix clears filed under a cut, rows of ``MovedTable.prefixes`` (typed,
        ``arrow_keys.prefix_table_schema``): the cut's own (its scope, or the unscoped or shared cut); for a cut taking
        every key, every one filed under some cut. None for none
    :ivar unsplit: the prefix clears that name no scope, rows of ``MovedTable.prefixes``: every cut of the table takes
        them. None for none
    :ivar counts: what it cost
    :ivar cleared: :attr:`prefixes` and :attr:`unsplit` as the writer takes them (``write_version``'s ``cleared``):
        each shape's prefixes lent where the moved keys' job wrote them, the empty prefix a table of no column; none
        when the table cannot advance
    :ivar prefixes_cleared: the prefixes :attr:`cleared` holds (the groups' counts; the empty prefix one)
    :ivar reason: why it cannot advance, typed where it is decided (:data:`CannotAdvanceReason`): the moved keys'
        ``MovedTable.reason``, the refusal's ``KeyedRefusal``, or :attr:`RowsReason.PREFIX_UNSAYABLE`. Set exactly when
        :attr:`verdict` is cannot-advance
    :raises ValueError: when :attr:`reason` is set for a delta, or missing for a table that cannot advance
    """

    table: str
    verdict: RowsVerdict
    why: str | None
    moved: MovedTable
    upserts: SegmentRows | None
    deletes: SegmentRows | None
    prefixes: pa.Table | None
    unsplit: pa.Table | None
    counts: TableCounts
    cleared: tuple[SegmentRows | pa.Table, ...] = ()
    prefixes_cleared: int = 0
    reason: CannotAdvanceReason | None = None

    def __post_init__(self) -> None:
        """refuse a reason that does not match the verdict: a table that cannot advance always carries its typed reason.

        :return: nothing
        :rtype: None
        :raises ValueError: when :attr:`reason` is set for a delta, or missing for a table that cannot advance
        """
        if (self.reason is None) != (self.verdict is RowsVerdict.DELTA):
            raise ValueError(f"{self.table}: {self.verdict.value} with reason {self.reason!r}")


@dataclass(frozen=True, slots=True)
class MovedRows:
    """a cut's rows, every table of the set, and the jobs' results they are mapped from.

    The caller keeps :attr:`segments` open until the file-set writer has taken the rows (``SegmentRows``), then closes
    them (:meth:`close`), on a thread, as every segment is closed.

    :ivar cut: the cut
    :ivar tables: each set table's rows, by its name, in the file set's order
    :ivar segments: the results the rows are mapped from, one a table read; empty when no job ran
    """

    cut: str
    tables: Mapping[str, CutTableRows]
    segments: tuple[MappedSegment, ...]

    def _sum(self, field: str) -> int:
        return sum(int(getattr(rows.counts, field)) for rows in self.tables.values())

    @property
    def keys_asked(self) -> int:
        """keys looked up across the tables.

        :return: the count
        :rtype: int
        """
        return self._sum("keys_asked")

    @property
    def parts_mapped(self) -> int:
        """part files mapped across the tables.

        :return: the count
        :rtype: int
        """
        return self._sum("parts_mapped")

    @property
    def compared(self) -> int:
        """key values compared across the tables.

        :return: the count
        :rtype: int
        """
        return self._sum("compared")

    @property
    def taken(self) -> int:
        """the copy's rows taken across the tables.

        :return: the count
        :rtype: int
        """
        return self._sum("taken")

    @property
    def emitted(self) -> int:
        """rows emitted across the tables, upserts and deletes.

        :return: the count
        :rtype: int
        """
        return sum(rows.counts.emitted for rows in self.tables.values())

    @property
    def prefixes_cleared(self) -> int:
        """prefixes cleared across the tables (:attr:`CutTableRows.prefixes_cleared`).

        :return: the count
        :rtype: int
        """
        return sum(rows.prefixes_cleared for rows in self.tables.values())

    def close(self) -> None:
        """close every result the rows are mapped from. Blocking (a close sweeps the store's directory): on a thread;
        from the event loop, :meth:`aclose`.

        :return: nothing
        :rtype: None
        """
        for segment in self.segments:
            segment.close()

    async def aclose(self) -> None:
        """:meth:`close` from the event loop: each result let go off the loop (``MappedSegment.aclose``), handed the
        loop's turns while its tables are freed.

        WHY (cobalt dev, two reports pods, 30 minutes of a replayed night): a cut's pass closing its results on the
        loop thread was 228 of the 283 loop stalls, 23.7 of 27.4 stalled seconds (longest 0.27 s): the frees' turns
        were sleeps on the loop itself.

        Every result's let-go is started even when one before it fails or the caller is cancelled (the stack runs each
        callback whatever the one before it raised), as the synchronous close of a ``finally`` would reach them all.

        :return: nothing
        :rtype: None
        """
        async with contextlib.AsyncExitStack() as closing:
            # the stack runs its callbacks last pushed first: pushed in reverse, the results close in order
            for segment in reversed(self.segments):
                closing.push_async_callback(segment.aclose)


@dataclass(frozen=True, slots=True)
class _Trim:
    """what a table's read answer needs before it is the cut's (a step argument, pickled to the worker: names and a
    schema, no rows).

    :ivar schema: the file-set table's schema
    :ivar key: the file-set table's key: the deletes' columns
    :ivar asked: the key the read was asked by (the copy's rule's): a key asked twice is kept once by it
    :ivar scope_column: the column a found row's scope is read from, to keep a row the copy holds in another cut out
        of this one; None when every row found is the cut's
    :ivar unscoped: the cut a row of no scope is the cut of (``CutRule.unscoped``)
    """

    schema: pa.Schema
    key: tuple[str, ...]
    asked: tuple[str, ...]
    scope_column: str | None
    unscoped: str


@dataclass(frozen=True, slots=True)
class _StepTable:
    """one table's answer as the step makes it (a step argument: names, and the trim's schema).

    :ivar named: what its answer's tables are named after in the job's result (``<named>u``, ``<named>d``)
    :ivar reads: its reads' names, one a lent table of its keys (the cut's own, and a scope cut's every-scope keys)
    :ivar trim: what its reads' answers need before they are the cut's; None when they are the cut's as 3tears read
        them (one key once, typed as the file-set table: laid end to end alone)
    :ivar guard: the key its reads ask by, when its range reaches the copy's position, so a key its change wrote that
        the copy does not hold is answered apart (``<named>w``, :func:`_written_absent`); None when the range stopped
        short (a later change may have deleted the key)
    """

    named: str
    reads: tuple[str, ...]
    trim: _Trim | None
    guard: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class _TablePlan:
    """one table's lookup as the serving process asks it (a job argument, pickled to the worker: names and schemas, no
    rows): the cut's keys' tables in the moved keys' result (lent to the read where they are, never copied), and what
    the read is asked. Its rule is not here: the worker reads it from the version read (:func:`_reads_of`).

    :ivar table: the table
    :ivar named: what its answer's tables are named after in the job's result (:attr:`_StepTable.named`)
    :ivar reads: its reads' names, one a table of :attr:`keys`
    :ivar keys: the moved keys' tables the cut takes (``MovedTable.names_of_cut``)
    :ivar key: the file-set table's key
    :ivar scope_column: the column a found row's scope is read from, to keep a row the copy holds in another cut out
        of this one; None when every row found is the cut's (a cut taking every key, a shared table, a table every cut
        reads)
    :ivar unscoped: the cut a row of no scope is the cut of (``CutRule.unscoped``)
    :ivar schema: the file-set table's schema: the columns asked of the copy, in order, and their types
    :ivar keys_schema: the moved keys' schema
    :ivar copy_schema: the copy table's columns (``CopyAt.schemas``)
    :ivar casts: each key column's SQL type, as ``keyed_rows`` takes them
    :ivar guarded: its range reaches the copy's position (``MovedTable.stopped_why`` None): a key its change wrote
        that the copy does not hold is refused (:class:`WrittenKeysAbsentError`)
    """

    table: str
    named: str
    reads: tuple[str, ...]
    keys: tuple[str, ...]
    key: tuple[str, ...]
    scope_column: str | None
    unscoped: str
    schema: pa.Schema
    keys_schema: pa.Schema
    copy_schema: pa.Schema
    casts: tuple[tuple[str, str], ...]
    guarded: bool = False


@dataclass(frozen=True, slots=True)
class _TableDone:
    """one table's lookup done.

    :ivar refused: the keyed read's refusal, as text for the log; None when read
    :ivar refusal: :attr:`refused`'s reason, by the error's type (``shared_copy.keyed_refusal``); None when read
    :ivar counts: what it cost
    :ivar upserts: its upserts' name in the job's result; None for none
    :ivar deletes: its deletes' name in the job's result; None for none
    :ivar written_absent: the name in the job's result of its keys the change wrote that the copy does not hold
        (:func:`_written_absent`); None for none
    """

    refused: str | None
    counts: TableCounts
    upserts: str | None = None
    deletes: str | None = None
    refusal: KeyedRefusal | None = None
    written_absent: str | None = None


# -- the worker's half: the cut's trim, run as the keyed read's step --------------------------------------------------


def _row_cuts(rows: pa.Table, scope_column: str, unscoped: str) -> pa.Array:
    """each found row's cut by its own scope, as ``moved_keys`` files a key: a row of no scope or held under ``US``
    under the unscoped cut, every other under its scope. Arrow compute over the rows found alone."""
    scope = pc.cast(rows[scope_column], pa.string())
    no_scope = pc.or_kleene(pc.is_null(scope), pc.equal(scope, pa.scalar(unscoped, pa.string())))
    placed: pa.Array = pc.if_else(no_scope, pa.scalar(unscoped, pa.string()), scope)
    return placed


def _first_of_each(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    """each key's first row of ``rows``, in their order: a key asked twice was answered twice. Arrow compute over the
    read's answer alone."""
    if not rows.num_rows:
        return rows
    numbered = rows.select(list(key)).append_column(_ROW_NUMBER, pa.array(np.arange(rows.num_rows), pa.int64()))
    firsts = pa.TableGroupBy(numbered, list(key), use_threads=False).aggregate([(_ROW_NUMBER, "min")])
    kept = pc.sort_indices(firsts[f"{_ROW_NUMBER}_min"])
    return rows.take(pc.take(firsts[f"{_ROW_NUMBER}_min"], kept))


def _trimmed(cut: str, found: pa.Table, absent: pa.Table, trim: _Trim) -> tuple[pa.Table, pa.Table]:
    """a read's answer made the cut's: each key once, typed as the file-set table, a row the copy holds under another
    cut a delete here. Arrow compute over the answer alone."""
    found = _first_of_each(found, trim.asked)
    absent = _first_of_each(absent, trim.asked)
    found = found.cast(trim.schema)
    key_schema = pa.schema([trim.schema.field(column) for column in trim.key])
    gone = [absent.select(list(trim.key)).cast(key_schema)]
    if trim.scope_column is not None and found.num_rows:
        # a key the copy holds in another cut (a locator value-keyed row now under another scope) is gone from this one
        mine = pc.equal(_row_cuts(found, trim.scope_column, trim.unscoped), pa.scalar(cut, pa.string()))
        gone.append(found.filter(pc.invert(mine)).select(list(trim.key)))
        found = found.filter(mine)
    return found, pa.concat_tables(gone)


def _written_absent(tables: Mapping[str, pa.Table], reads: Sequence[str], key: Sequence[str]) -> pa.Table | None:
    """a table's keys its change wrote that the copy does not hold, each once (the key columns as asked), from its
    reads' absent keys and the moved keys they asked by (``{read}.__keyed_keys``, lent where the moved keys' job wrote
    them): an absent key whose last word in the range is ``False`` (written, vouched for by its file:
    ``moved_keys.DELETED_COLUMN``), and that no read of the table asks with any other word (a delete naming no scope,
    asked beside its scope's own keys, is the key's later delete). None for none. Arrow over the reads' keys and
    absent keys alone, the keys already asked, matched by Arrow's hash kernels (``arrow_keys.rows_named``): nothing
    else read."""
    suspects: list[pa.Table] = []
    doubted: list[pa.Table] = []
    unsaid = False
    for read in reads:
        asked = tables.get(f"{read}.{_ASKED}")
        absent = tables.get(f"{read}.{_ABSENT}")
        if asked is None or absent is None or DELETED_COLUMN not in asked.column_names:
            # no word on a read's keys (a refused read, keys asked without their flag): none is refused
            unsaid = True
            break
        said = pc.fill_null(pc.equal(asked[DELETED_COLUMN], pa.scalar(False, pa.bool_())), False)
        doubted.append(asked.filter(pc.invert(said)).select(list(key)))
        if absent.num_rows:
            suspects.append(absent.take(pa.array(rows_named(absent, asked.filter(said), key), pa.int64())))
    found: pa.Table | None = None
    if suspects and not unsaid:
        found = pa.concat_tables(suspects)
        found = found.take(rows_not_named(found, pa.concat_tables(doubted), key))
        found = _first_of_each(found, key) if found.num_rows else None
    return found


def cut_rows_step(tables: Mapping[str, pa.Table], cut: str, wanted: tuple[_StepTable, ...]) -> Mapping[str, pa.Table]:
    """in the keyed read's worker, as its step (3tears ``KeyedStep``): each table's reads' answers made the cut's
    upserts and deletes (``<named>u``, ``<named>d``), which are then the job's result; a table with nothing to say
    writes nothing. Work sized to the rows given: Arrow over the reads' answers, nothing else read.

    A table whose read was refused (its answer has no tables: 3tears ``KeyedAnswer.refused``) answers nothing here;
    the serving process names its refusal. A guarded table (:attr:`_StepTable.guard`) also answers its written keys
    the copy does not hold (``<named>w``, :func:`_written_absent`), which the serving process refuses. A table of several reads (a scope cut's own keys and the every-scope keys)
    is laid end to end, then trimmed: a key asked by both is kept once.

    :param tables: the reads' answers by their result names (``{read}.rows``, ``{read}.absent``), read-only
    :ptype tables: Mapping[str, pyarrow.Table]
    :param cut: the cut
    :ptype cut: str
    :param wanted: each table's reads and trim
    :ptype wanted: tuple[_StepTable, ...]
    :return: the cut's upserts and deletes, by name
    :rtype: Mapping[str, pyarrow.Table]
    """
    answered: dict[str, pa.Table] = {}
    for table in wanted:
        found = [tables.get(f"{read}.{_ROWS}") for read in table.reads]
        gone = [tables.get(f"{read}.{_ABSENT}") for read in table.reads]
        if any(each is None for each in (*found, *gone)):
            continue
        written = None if table.guard is None else _written_absent(tables, table.reads, table.guard)
        if written is not None:
            answered[f"{table.named}{_WRITTEN_ABSENT}"] = written
        rows = pa.concat_tables([each for each in found if each is not None])
        absent = pa.concat_tables([each for each in gone if each is not None])
        if table.trim is not None:
            rows, absent = _trimmed(cut, rows, absent, table.trim)
        if rows.num_rows:
            answered[f"{table.named}{_UPSERTS}"] = rows
        if absent.num_rows:
            answered[f"{table.named}{_DELETES}"] = absent
    return answered


def _reads_of(plan: _TablePlan, rule: PartRule) -> tuple[list[KeyedRead], _StepTable]:
    """one table's reads and the step's word on them, by ``rule``: the rule the version's parts of it were cut by.
    Over the plan's names and schemas alone: no key is visited here.

    :raises ValueError: when the copy's key for the table lacks a column of the file-set table's key (a definition the
        copy does not match: raised, never answered as a table that cannot advance)
    """
    missing = sorted(set(plan.key) - set(rule.key))
    if missing:
        raise ValueError(f"{plan.table}: the copy keys it by {list(rule.key)}, without {missing} of its key")
    # a table keyed without its scope: a found row may be held under another scope (a delete here), and a key may be
    # filed twice (under its scope and as a delete naming none, ``moved_keys.EVERY_SCOPE_CUT``; or under two scopes, for
    # a cut taking every key)
    unkeyed_state = rule.scope_column is not None and rule.scope_column not in rule.key
    copy_key = pa.schema([plan.copy_schema.field(column) for column in rule.key])
    as_is = (
        not unkeyed_state
        and (plan.scope_column is None or plan.scope_column in rule.key)
        and plan.key == tuple(rule.key)
        and pa.schema([plan.keys_schema.field(column) for column in rule.key]).equals(copy_key)
    )
    trim = (
        None
        if as_is
        else _Trim(
            schema=plan.schema,
            key=plan.key,
            asked=tuple(rule.key),
            scope_column=plan.scope_column,
            unscoped=plan.unscoped,
        )
    )
    reads = [
        KeyedRead(
            name=read,
            rule=rule,
            keys=given,
            columns=tuple(plan.schema.names),
            casts=plan.casts,
            key_columns=tuple(rule.key),
        )
        for read, given in zip(plan.reads, plan.keys, strict=True)
    ]
    guard = tuple(rule.key) if plan.guarded else None
    return reads, _StepTable(named=plan.named, reads=plan.reads, trim=trim, guard=guard)


def cut_rows_job(
    context: JobContext,
    root: str,
    version: str,
    plans: tuple[_TablePlan, ...],
    lent: tuple[SegmentTables, ...],
    cut: str,
) -> KeyedReads:
    """the cut's tables read from the copy in a worker (:func:`moved_rows`' one job, run by it on the pod's pool; public
    so a pool measuring a files update names its stage, ``cut_update_costs``): each table's rule the one ``version``
    recorded for its parts (``shared_copy.recorded_rule``), never the copy's backend's rule of the moment, then 3tears'
    many-table keyed read (``keyed_reads_job``) by it, the cut's trim its step (:func:`cut_rows_step`).

    **Why the version's rule** (2026-12-03): the backend changes a table's rule (``SharedCopyBackend.use_rules``, its
    re-tiering) before the next change to the table re-cuts its parts; a read by the rule of the moment found parts of
    another shape and the table could not advance (``MisshapenTableError``), the change that would re-cut it read the
    same way. **Its cost**: the version's manifest read once (``shared_arrow.version_files``) and, a table, its columns
    file's footer (``{table}@.arrow``: the table's schema, no row), no part mapped. A table holding parts whose version
    records no rule (published whole, not by a copy's writer) is that table's refusal, the copy lookup's own
    (``shared_copy._UnrecordedRuleError``, a ``LookupError``), the cut's other tables read on; one holding no part and
    recording no rule (a consumer's first version) is read as held whole by its file-set key, every moved key absent,
    no part mapped, as a ruled empty table is read (``shared_copy.recorded_rule``'s ``asked``).

    :param context: the job's result slot (the keys are lent, ``lent``)
    :ptype context: JobContext
    :param root: the copy's store's directory
    :ptype root: str
    :param version: the version, leased by the caller
    :ptype version: str
    :param plans: the cut's tables, as the serving process asks them
    :ptype plans: tuple[_TablePlan, ...]
    :param lent: the moved keys' result's tables the reads ask by, lent (``MappedSegment.lend``)
    :ptype lent: tuple[SegmentTables, ...]
    :param cut: the cut
    :ptype cut: str
    :return: each read's answer (a refused table's reads answered refused), and the step's counts
    :rtype: KeyedReads
    :raises LookupError: for a table the version does not hold in parts
    :raises ValueError: when the copy's key for a table lacks a column of its file-set key
    """
    files = version_files(root, version)
    reads: list[KeyedRead] = []
    wanted: list[_StepTable] = []
    refused: list[KeyedAnswer] = []
    for plan in plans:
        try:
            rule = recorded_rule(files, plan.table, asked=plan.key)
        except LookupError as unread:
            if file_name(plan.table, "") not in files:
                raise
            # NOSILENT: the table's verdict, its refusal named to the caller; the cut's other tables read on
            refused.extend(KeyedAnswer(read, None, refused=sendable_error(unread)) for read in plan.reads)
            continue
        asked, step = _reads_of(plan, rule)
        reads.extend(asked)
        wanted.append(step)
    if not reads:
        return KeyedReads(tuple(refused))
    done = keyed_reads_job(context, root, version, tuple(reads), lent, KeyedStep.of(cut_rows_step, cut, tuple(wanted)))
    return KeyedReads((*done.answers, *refused), done.step)


# -- the serving process's half: what to look up, and the answer mapped back ------------------------------------------


@dataclass(frozen=True, slots=True)
class _CutClears:
    """one table's cleared prefixes the cut takes, as ``moved_keys`` filed them (``MovedTable.clears``).

    :ivar groups: the groups the cut takes (:data:`~threetears.core.collections.moved_keys.CUT_COLUMN`,
        :data:`~threetears.core.collections.moved_keys.CLEARED_COLUMNS`, :data:`~threetears.core.collections.moved_keys.COUNT_COLUMN`)
    :ivar places: each one's place among the table's groups: its prefixes' name in the moved keys' result
    :ivar named: what those names start with (``MovedTable.clears_named``)
    """

    groups: pa.Table
    places: npt.NDArray[np.int64]
    named: str


def _cut_clears(held: MovedTable, cut: str, every: bool) -> _CutClears | None:
    """the groups of a table's cleared prefixes the cut takes (``moved_keys.clears_of_cut``); None for none."""
    if held.clears is None or held.clears_named is None:
        return None
    places = clears_of_cut(held.clears, cut, held.source.cuts, every=every)
    if not len(places):
        return None
    return _CutClears(groups=held.clears.take(pa.array(places)), places=places, named=held.clears_named)


def _flags(values: pa.Array | pa.ChunkedArray) -> npt.NDArray[np.bool_]:
    """an Arrow boolean column as numpy, a value a group."""
    return np.asarray(values.to_numpy(zero_copy_only=False), dtype=bool)


def _unsayable(
    definition: _Declared, clears: _CutClears | None, copy: CopyAt, said: tuple[pa.Table | None, pa.Table | None]
) -> str | None:
    """why a cut's cleared prefixes cannot be said exactly in the file-set table's key (its key is the file set's), or
    None when each can: a prefix's columns a leading slice of that key, none a column
    the copy holds as text compared by value (whose rows the copy spells canonically, which a prefix's text need not
    be). Arrow compute over the groups' column names alone (a row a group), no prefix's row; ``said`` is the prefixes
    the cut takes (:func:`_prefixes_of`), named in the reason."""
    if clears is None:
        return None
    key = tuple(definition.key)
    spelled = clears.groups.column(CLEARED_COLUMNS)
    leading = pa.array([",".join(key[:width]) for width in range(len(key) + 1)], pa.string())
    # the columns held as text whose spelling the copy makes canonical as it stores them (3tears ``_compared``: a
    # NUMERIC's ``1.50`` is ``1.5``, a UUID lower-cased, an instant respelled): a prefix's text is the change record's
    # spelling, so it may not match the rows a reader holds
    texts = sorted(
        column
        for column, cast in copy.casts.get(definition.table, EMPTY).items()
        if cast in CANONICAL_CASTS or cast == _INSTANT_CAST
    )
    why: str | None = None
    if not _flags(pc.is_in(spelled, value_set=leading)).all():
        why = "not a leading slice of"
    elif texts and _flags(pc.match_substring_regex(spelled, f"(^|,)({'|'.join(map(re.escape, texts))})(,|$)")).any():
        why = f"over a key column held as text compared by value ({texts}) in"
    if why is None:
        return None
    # the reason's text alone: the prefixes as their rows say them (a few, made into the string here and dropped)
    named = [prefix for table in said if table is not None for prefix in table.to_pylist()]
    unsayable = RowsReason.PREFIX_UNSAYABLE.value
    return f"{unsayable}: {definition.table} cleared prefixes {named}, {why} its file-set key {list(key)}"


def _cleared(clears: _CutClears | None, segment: MappedSegment | None) -> tuple[SegmentRows | pa.Table, ...]:
    """a cut's filed prefixes as the writer takes them: each group's table lent where the moved keys' job wrote it,
    the empty prefix's a table of no column."""
    if clears is None:
        return ()
    empty = _flags(pc.equal(clears.groups.column(CLEARED_COLUMNS), pa.scalar("", pa.string())))
    cleared: list[SegmentRows | pa.Table] = []
    for place, whole in zip(clears.places, empty, strict=True):
        if whole:
            cleared.append(_EMPTY_PREFIX)
        else:
            assert segment is not None, "a group of prefixes was written to the moved keys' result"
            cleared.append(SegmentRows(segment, f"{clears.named}c{int(place)}"))
    return tuple(cleared)


def _prefixes_of(held: MovedTable, cut: str, every: bool) -> tuple[pa.Table | None, pa.Table | None]:
    """a table's prefix clears split to the cut as ``moved_keys`` filed them (``MovedTable.prefix_cuts``, for the
    answer's :attr:`CutTableRows.prefixes` and :attr:`~CutTableRows.unsplit`, and the log): those filed under the cut
    (its scope, a locator value's placed there by the range's keys, the unscoped or the shared cut's own), and those filed under
    every cut (``moved_keys.EVERY_CUT``: every scope's cut's and the unscoped cut's, never the shared cut's), as
    ``moved_keys.clears_of_cut`` takes the groups; each a filter of the typed prefixes, None for none. A cut taking
    every key takes every one. A few a commit."""
    if held.prefixes is None:
        return None, None
    if every:
        return held.prefixes, None
    if held.prefix_cuts is None:
        return None, None
    named = held.prefixes.filter(pc.equal(held.prefix_cuts, pa.scalar(cut, pa.string())))
    if cut == held.source.cuts.shared:
        return named if named.num_rows else None, None
    everywhere = held.prefixes.filter(pc.equal(held.prefix_cuts, pa.scalar(EVERY_CUT, pa.string())))
    return named if named.num_rows else None, everywhere if everywhere.num_rows else None


def _plan(
    definition: _Declared, moved: MovedTable, copy: CopyAt, schema: pa.Schema, cut: str, every: bool, named: str
) -> _TablePlan | None:
    """one table's lookup; None when no key of the table moved in the cut (nothing to read). Over the cut counts and
    the keys' schemas alone: no key is visited here, and no rule: the worker reads the rule the version's parts were
    cut by (:func:`cut_rows_job`), and decides the read and its trim by it (:func:`_reads_of`)."""
    assert moved.rows is not None and moved.cut_counts is not None, "a table looked up has moved keys"
    filed = moved.names_of_cut(cut, every=every)
    if not filed:
        return None
    return _TablePlan(
        table=definition.table,
        named=named,
        reads=tuple(f"{named}k{piece}" for piece in range(len(filed))),
        keys=filed,
        key=tuple(definition.key),
        # a row of a table every cut reads (``MovedSource.every_cut``) is the cut's whatever its scope: trimmed by scope,
        # a ``US`` row asked by a state's cut would be written there as a delete
        scope_column=None if every or definition.shared or definition.every_cut else definition.scope_column,
        unscoped=moved.source.cuts.unscoped,
        schema=schema,
        keys_schema=moved.rows.schema,
        copy_schema=copy.schemas[definition.table],
        casts=tuple(sorted(copy.casts.get(definition.table, EMPTY).items())),
        # the copy is past every change of the range only when the range reached the copy's position: one stopped
        # short leaves changes unread that may have deleted a key it wrote
        guarded=moved.stopped_why is None and moved.stopped_by is None,
    )


def _refusal(refused: BaseException) -> str:
    """a table's refusal as its verdict says it: ``<error type>: <message>``. 3tears sends an error that does not
    survive a pickle round trip (``MisshapenTableError``) as a ``RuntimeError`` already so spelled
    (``errors.sendable_error``)."""
    if type(refused) is RuntimeError:
        return str(refused)
    return f"{type(refused).__name__}: {refused}"


async def _looked_up(
    pool: JobPool, copy: CopyAt, cut: str, plans: Sequence[_TablePlan], keys: MappedSegment
) -> tuple[dict[str, _TableDone], MappedSegment | None]:
    """the cut's tables read from the copy in ONE job (:func:`cut_rows_job`: each table's rule the version's own,
    then 3tears ``keyed_reads_job``): each table's keys lent from the moved keys' result where they are (never handed:
    the serving process copies none), each table one or two ``KeyedRead`` (its own cut's keys, and a scope cut's
    every-scope keys), a table the copy refuses that table's verdict alone, and the cut's trim run as the job's step in
    the same worker (:func:`cut_rows_step`).

    **Why one job** (measured, the reports product's ``test_update_files``): one job a table, and one more a trimmed table, paid a pool round
    trip, a hand-off of the keys (every key byte copied by the serving process) and a result slot each; a trimmed
    table's found rows were written to one result and lent to a second job. One job: one round trip, no hand-off, one
    result, the trim where the rows are.

    **Lifetime** (3tears ``keyed_reads_job``): the moved keys' result (``keys``, the lender) stays open until this
    job has returned; its caller closes it after the writer has its rows (``cut_updates``). Nothing in this
    job's result refers to it.

    :return: each table's answer by its name, and the job's result (None when it wrote nothing)
    :raises SharedArrowFullError: when the store has no room for the rows
    :raises SegmentGoneError: when the moved keys' result was closed before the worker mapped it
    :raises BrokenProcessPool: when a worker died
    """
    lent = keys.lend({name for plan in plans for name in plan.keys})
    done = await pool.run(
        cut_rows_job,
        copy.root,
        copy.version,
        tuple(plans),
        (lent,),
        cut,
        read=False,
        result_pieces=_RESULT_PIECE_BYTES,
    )
    answer: KeyedReads = done.value
    segment = done.segment
    held = {} if segment is None else segment.tables
    answers = {each.name: each for each in answer.answers}
    by_table: dict[str, _TableDone] = {}
    for plan in plans:
        mine = [answers[read] for read in plan.reads]
        refused = next((each.refused for each in mine if each.refused is not None), None)
        if refused is not None:
            by_table[plan.table] = _TableDone(
                refused=_refusal(refused), counts=TableCounts(), refusal=keyed_refusal(refused)
            )
            continue
        upserts, deletes = f"{plan.named}{_UPSERTS}", f"{plan.named}{_DELETES}"
        written_absent = f"{plan.named}{_WRITTEN_ABSENT}"
        found = held[upserts].num_rows if upserts in held else 0
        gone = held[deletes].num_rows if deletes in held else 0
        spent = [each.counts for each in mine if each.counts is not None]
        by_table[plan.table] = _TableDone(
            refused=None,
            counts=TableCounts(
                # each key once: the step keeps a key asked twice once, and answers each as an upsert or a delete
                keys_asked=found + gone,
                parts_mapped=sum(each.parts_mapped for each in spent),
                compared=sum(each.compared for each in spent),
                taken=sum(each.taken for each in spent),
                upserts=found,
                deletes=gone,
                located=sum(each.located for each in spent),
            ),
            upserts=upserts if found else None,
            deletes=deletes if gone else None,
            written_absent=written_absent if written_absent in held else None,
        )
    return by_table, segment


def _past_clears(suspects: pa.Table, prefixes: pa.Table | None, key: Sequence[str]) -> int:
    """how many of a table's written keys the copy does not hold (:func:`_written_absent`) no prefix its range cleared
    covers: a key under a clear may be gone by the clear, whichever came first in the range (the fold keeps no order
    between a key and a clear), so it is never refused. Over those keys and the range's prefixes alone (none in a
    healthy pass: nothing here runs then), the keys no prefix of a width names kept (``arrow_keys.rows_not_named``); a
    prefix naming a column the keys do not hold, or the empty prefix, covers them all."""
    left = suspects
    widths = np.empty(0, dtype=np.int64) if prefixes is None else np.unique(prefixes[PREFIX_WIDTH].to_numpy())
    for width in widths:
        columns = list(key[: int(width)])
        if not columns or not set(columns) <= set(left.column_names):
            # the empty prefix, or one the keys cannot be matched by: it may cover any of them
            left = left.slice(0, 0)
            break
        assert prefixes is not None, "a width is read off the prefixes"
        named = prefixes.filter(pc.equal(prefixes[PREFIX_WIDTH], pa.scalar(int(width), pa.int32())))
        left = left.take(rows_not_named(left, named, columns))
    return int(left.num_rows)


def _refused_absent(
    by_table: Mapping[str, _TableDone], moved: MovedKeys, cut: str, segment: MappedSegment | None
) -> WrittenKeysAbsentError | None:
    """the cut's refusal, when a table's change wrote keys the copy past it does not hold (:class:`
    WrittenKeysAbsentError`, the first such table's; each such table counted and logged); None when none did. Reads the
    step's answer alone (``<named>w``: empty in a healthy pass, so nothing more runs)."""
    refusal: WrittenKeysAbsentError | None = None
    for table, done in by_table.items():
        if done.written_absent is None or segment is None:
            continue
        held = moved.tables[table]
        absent = _past_clears(segment.tables[done.written_absent], held.prefixes, held.source.key)
        if not absent:
            continue
        _WRITTEN_ABSENT_REFUSED.labels(table=table).inc()
        error = WrittenKeysAbsentError(table, cut, held.start, held.upto, absent)
        log.error(
            "file-set delta: keys the change wrote are absent from the copy past it; the cut's advance is refused and "
            "nothing is written",
            extra={
                "extra_data": {"table": table, "cut": cut, "start": held.start, "upto": held.upto, "absent": absent}
            },
        )
        refusal = error if refusal is None else refusal
    return refusal


async def moved_rows(
    pool: JobPool, moved: MovedKeys, spec: FileSetSpec, copy: CopyAt, *, every: bool = False
) -> MovedRows:
    """a cut's file-set delta rows for the set's copy tables: each table's moved keys of the cut read from the copy
    by key in ONE 3tears job for the cut (:func:`_looked_up`: ``keyed_reads_job``, the keys lent from the moved keys'
    result as the worker wrote them, the cut's trim its step).

    :param pool: the pod's worker pool (``ComputeWorkers.pool``)
    :ptype pool: JobPool
    :param moved: the moved keys (``moved_keys.moved_keys``), their segment open until this returns (it is lent to the
        read, and stays the caller's to close)
    :ptype moved: MovedKeys
    :param spec: the cut's files (``FileSetSpec``): its cut (a scope's value, or a :class:`CutRule`'s unscoped or
        shared cut), and each table's file-set schema (the columns asked of the copy, in order, typed as the files
        hold them) and key, in the order the tables are answered; each table's moved keys are ``moved``'s
    :ptype spec: FileSetSpec
    :param copy: the copy at the position the keys reach, its version leased by the caller until this returns
    :ptype copy: CopyAt
    :param every: the cut takes every key of every table (a set cut whole, one cut)
    :ptype every: bool
    :return: each table's rows, and the result they are mapped from (the caller's to close)
    :rtype: MovedRows
    :raises KeyError: for a table the moved keys or ``copy.schemas`` do not hold
    :raises LookupError: for a table read whose version holds it in no parts (a table it holds in parts but records no
        rule for is that table's verdict, :attr:`RowsVerdict.CANNOT_ADVANCE`, never raised)
    :raises ValueError: when the rule the version recorded for a table keys it without a column of its definition's
        key, or the moved keys' result is closed
    :raises SharedArrowFullError: when the store has no room for the rows
    :raises SegmentGoneError: when the moved keys' result was closed before the worker mapped it
    :raises BrokenProcessPool: when a worker died
    :raises WrittenKeysAbsentError: when keys a table's change wrote are absent from the copy its range reaches
        (nothing answered, the rows let go)
    """
    cut = spec.cut
    schemas = spec.tables
    declared = tuple(
        _Declared(
            table=name,
            key=tuple(table.key),
            scope_column=moved.tables[name].source.scope_column,
            shared=moved.tables[name].source.shared,
            every_cut=moved.tables[name].source.every_cut,
        )
        for name, table in spec.tables.items()
    )
    plans: list[_TablePlan] = []
    # each table's cleared prefixes the cut takes, and why they cannot be said, if they cannot: decided before the copy
    # is read, so such a table is not read
    clears = {table.table: _cut_clears(moved.tables[table.table], cut, every) for table in declared}
    said = {table.table: _prefixes_of(moved.tables[table.table], cut, every) for table in declared}
    unsayable = {table.table: _unsayable(table, clears[table.table], copy, said[table.table]) for table in declared}
    for table in declared:
        held = moved.tables[table.table]
        if held.verdict is KeysVerdict.KNOWN and held.rows is not None and unsayable[table.table] is None:
            plan = _plan(table, held, copy, schemas[table.table].schema, cut, every, f"r{len(plans)}")
            if plan is not None:
                plans.append(plan)
    by_table: dict[str, _TableDone] = {}
    segment: MappedSegment | None = None
    if plans:
        assert moved.segment is not None, "a table with moved keys has them in the moved keys' result"
        by_table, segment = await _looked_up(pool, copy, cut, plans, moved.segment)
    refusal = _refused_absent(by_table, moved, cut, segment)
    if refusal is not None:
        # nothing is written for the cut: its rows are let go here, and the refusal raised to the advance
        if segment is not None:
            await segment.aclose()
        raise refusal
    tables: dict[str, CutTableRows] = {}
    for table in declared:
        held = moved.tables[table.table]
        tables[table.table] = _answer(
            table,
            held,
            (by_table.get(table.table), segment),
            cut,
            (clears[table.table], said[table.table], unsayable[table.table]),
            moved.segment,
        )
    return MovedRows(cut=cut, tables=tables, segments=() if segment is None else (segment,))


def _answer(
    definition: _Declared,
    held: MovedTable,
    read: tuple[_TableDone | None, MappedSegment | None],
    cut: str,
    taken: tuple[_CutClears | None, tuple[pa.Table | None, pa.Table | None], str | None],
    keys: MappedSegment | None,
) -> CutTableRows:
    """one table's rows for the cut, from its moved keys, the prefixes the cut takes (``taken``: its groups, their
    rows split as named and unsplit, and why they cannot be said, if they cannot), and its read's answer (None when it
    was not read: its keys unknown, a prefix it cannot say, or none moved in the cut)."""
    clears, (said, every_cut), unsayable = taken
    done, segment = read
    refused = None if done is None else done.refused
    reason: CannotAdvanceReason | None = held.reason
    if reason is None and unsayable is not None:
        reason = RowsReason.PREFIX_UNSAYABLE
    elif reason is None and done is not None and done.refusal is not None:
        reason = done.refusal
    why = held.why if held.verdict is KeysVerdict.UNKNOWN else (unsayable or refused)
    named: pa.Table | None = None
    unsplit: pa.Table | None = None
    cleared: tuple[SegmentRows | pa.Table, ...] = ()
    count = 0
    upserts = deletes = None
    if reason is not None:
        if held.verdict is KeysVerdict.KNOWN:
            _CANNOT_ADVANCE.labels(table=definition.table, reason=reason.value).inc()
            log.warning(
                "file-set delta: a table cannot advance by its keys (the keyed read refused it, or a prefix its change "
                "cleared cannot be said in its file-set key); nothing is written",
                extra={"extra_data": {"table": definition.table, "cut": cut, "why": why}},
            )
    else:
        named, unsplit = said, every_cut
        cleared = _cleared(clears, keys)
        count = 0 if clears is None else int(np.sum(clears.groups.column(COUNT_COLUMN).to_numpy()))
        if done is not None and segment is not None:
            upserts = None if done.upserts is None else SegmentRows(segment, done.upserts)
            deletes = None if done.deletes is None else SegmentRows(segment, done.deletes)
    return CutTableRows(
        table=definition.table,
        verdict=RowsVerdict.DELTA if reason is None else RowsVerdict.CANNOT_ADVANCE,
        why=why,
        moved=held,
        upserts=upserts,
        deletes=deletes,
        prefixes=named,
        unsplit=unsplit,
        counts=TableCounts() if done is None else done.counts,
        cleared=cleared,
        prefixes_cleared=count,
        reason=reason,
    )
