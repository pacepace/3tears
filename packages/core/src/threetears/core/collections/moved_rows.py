"""A cut's rows for its file set's next version: each moved key looked up in the copy by key. The second stage of
"file sets that follow a copy".

Why: the keys that moved for a cut come from the delta files (:mod:`~threetears.core.collections.moved_keys`); what
the rows are now comes from the copy at the position reached, by key. A delta row may carry only the columns its write
set, so the values are the copy's, which has folded them. Whether a key is an upsert or a delete is whether the copy
holds it, never the delta file's flag (a recreated file's flags are L3's at recreate time): found, an upsert; absent,
a delete.

**The one read of the copy** is the keyed read in a worker (``shared_copy.keyed_reads_job``, over
``keyed_version_rows`` and ``keyed_parts.keyed_rows``), ONE job for the cut's tables: each key's part is named from
the key itself, only those parts are mapped, each is searched by binary search over its key columns, and only the
columns the file-set table holds are taken. Each table is one ``KeyedRead`` (two for a scope's cut taking every-scope
deletes too); its keys are the moved keys' own tables of the cut (``MovedTable.names_of_cut``), lent where they are
(``MappedSegment.lend``): the serving process copies none of them. The cut's rows come back in the job's result and
are lent to the file-set writer from there (``file_sets.SegmentRows``). Its cost is counted per table, never timed:
keys asked, parts mapped, key values compared, rows taken, rows emitted.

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
the table one that cannot advance (:data:`PREFIX_UNSAYABLE`), never widened or narrowed.

**Where it runs:** one job in a worker process (a ``SharedArrowPool``), every table of the cut in it; the rows and
deletes are in the job's result as shared Arrow, so the file-set writer takes them with no further copy.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from threetears.core.arrow_keys import CANONICAL_CASTS
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.file_sets import FileSetSpec, SegmentRows
from threetears.core.collections.shared_copy import (
    KEYED_READ_TABLES,
    KeyedRead,
    KeyedReads,
    KeyedStep,
    keyed_reads_job,
)
from threetears.core.frozen_state import EMPTY
from threetears.core.shared_arrow import MappedSegment
from threetears.observe import get_logger

from threetears.core.collections.moved_keys import (
    CLEARED_COLUMNS,
    COUNT_COLUMN,
    EVERY_CUT,
    JobPool,
    KeysVerdict,
    MovedKeys,
    MovedTable,
    clears_of_cut,
)

__all__ = [
    "PREFIX_UNSAYABLE",
    "CopyAt",
    "CutTableRows",
    "MovedRows",
    "RowsVerdict",
    "TableCounts",
    "cut_rows_step",
    "moved_rows",
]

log = get_logger(__name__)

#: the pieces a job's result is written in: *assumed* 16 MiB, as the moved keys' job. A move's rows are a few
#: thousand of a few columns; a night's catch-up is more pieces, not a bigger one
_RESULT_PIECE_BYTES: Final = 16 << 20
#: a keyed read's answer's tables (rows found, absent keys), as 3tears names them after the read (``{read}.rows``)
_ROWS, _ABSENT = KEYED_READ_TABLES[1], KEYED_READ_TABLES[2]
#: a table's upserts and deletes as :func:`cut_rows_step` names them in the job's result, after the table's name there
_UPSERTS: Final = "u"
_DELETES: Final = "d"
#: the row numbers a trim keeps each key's first row by: function-local to :func:`_first_of_each`
_ROW_NUMBER: Final = "_row"
#: why a table cannot advance when a prefix its change cleared cannot be said exactly in the file-set table's key (the
#: reason's head, as a refusal's error type heads its: ``UpdateCosts.cannot_advance`` counts by it)
PREFIX_UNSAYABLE: Final = "prefix_unsayable"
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
    """

    table: str
    key: tuple[str, ...]
    scope_column: str | None
    shared: bool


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
    :ivar rules: each copy table's parts (``SharedCopyBackend.rules``)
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
    :ivar why: why it cannot advance: the moved keys' own reason (``MovedTable.why``), or the keyed read's refusal
        (``PartNotInKeyOrderError: ...``, ``MisshapenTableError: ...``); None for a delta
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
        """close every result the rows are mapped from. Blocking (a close sweeps the store's directory): on a thread.

        :return: nothing
        :rtype: None
        """
        for segment in self.segments:
            segment.close()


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
    """

    named: str
    reads: tuple[str, ...]
    trim: _Trim | None


@dataclass(frozen=True, slots=True)
class _TablePlan:
    """one table's lookup, held in the serving process: the cut's keys' tables in the moved keys' result (lent to the
    read where they are, never copied), and what the read is asked.

    :ivar table: the table
    :ivar keys: the moved keys' tables the cut takes (``MovedTable.names_of_cut``)
    :ivar rule: its parts in the copy
    :ivar schema: the file-set table's schema: the columns asked of the copy, in order, and their types
    :ivar casts: each key column's SQL type, as ``keyed_rows`` takes them
    :ivar trim: what the read's answer needs before it is the cut's; None when it is the cut's as 3tears writes it
    """

    table: str
    keys: tuple[str, ...]
    rule: PartRule
    schema: pa.Schema
    casts: tuple[tuple[str, str], ...]
    trim: _Trim | None


@dataclass(frozen=True, slots=True)
class _TableDone:
    """one table's lookup done.

    :ivar refused: the keyed read's refusal; None when read
    :ivar counts: what it cost
    :ivar upserts: its upserts' name in the job's result; None for none
    :ivar deletes: its deletes' name in the job's result; None for none
    """

    refused: str | None
    counts: TableCounts
    upserts: str | None = None
    deletes: str | None = None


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


def cut_rows_step(tables: Mapping[str, pa.Table], cut: str, wanted: tuple[_StepTable, ...]) -> Mapping[str, pa.Table]:
    """in the keyed read's worker, as its step (3tears ``KeyedStep``): each table's reads' answers made the cut's
    upserts and deletes (``<named>u``, ``<named>d``), which are then the job's result; a table with nothing to say
    writes nothing. Work sized to the rows given: Arrow over the reads' answers, nothing else read.

    A table whose read was refused (its answer has no tables: 3tears ``KeyedAnswer.refused``) answers nothing here;
    the serving process names its refusal. A table of several reads (a scope cut's own keys and the every-scope keys)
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
        rows = pa.concat_tables([each for each in found if each is not None])
        absent = pa.concat_tables([each for each in gone if each is not None])
        if table.trim is not None:
            rows, absent = _trimmed(cut, rows, absent, table.trim)
        if rows.num_rows:
            answered[f"{table.named}{_UPSERTS}"] = rows
        if absent.num_rows:
            answered[f"{table.named}{_DELETES}"] = absent
    return answered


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
    return f"{PREFIX_UNSAYABLE}: {definition.table} cleared prefixes {named}, {why} its file-set key {list(key)}"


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
    definition: _Declared, moved: MovedTable, copy: CopyAt, schema: pa.Schema, cut: str, every: bool
) -> _TablePlan | None:
    """one table's lookup; None when no key of the table moved in the cut (nothing to read). Over the cut counts and
    the keys' schemas alone: no key is visited here.

    :raises ValueError: when the copy's key for the table lacks a column of the definition's key (a definition the
        copy does not match: raised, never answered as a table that cannot advance)
    """
    rule = copy.rules[definition.table]
    missing = sorted(set(definition.key) - set(rule.key))
    if missing:
        raise ValueError(f"{definition.table}: the copy keys it by {list(rule.key)}, without {missing} of its key")
    assert moved.rows is not None and moved.cut_counts is not None, "a table looked up has moved keys"
    filed = moved.names_of_cut(cut, every=every)
    if not filed:
        return None
    scope = None if every or definition.shared else definition.scope_column
    # a table keyed without its scope: a found row may be held under another scope (a delete here), and a key may be
    # filed twice (under its scope and as a delete naming none, ``moved_keys.EVERY_SCOPE_CUT``; or under two scopes, for
    # a cut taking every key)
    unkeyed_state = rule.scope_column is not None and rule.scope_column not in rule.key
    copy_key = pa.schema([copy.schemas[definition.table].field(column) for column in rule.key])
    keys_schema = moved.rows.schema
    as_is = (
        not unkeyed_state
        and (scope is None or scope in rule.key)
        and tuple(definition.key) == tuple(rule.key)
        and pa.schema([keys_schema.field(column) for column in rule.key]).equals(copy_key)
    )
    trim = (
        None
        if as_is
        else _Trim(
            schema=schema,
            key=tuple(definition.key),
            asked=tuple(rule.key),
            scope_column=scope,
            unscoped=moved.source.cuts.unscoped,
        )
    )
    return _TablePlan(
        table=definition.table,
        keys=filed,
        rule=rule,
        schema=schema,
        casts=tuple(sorted(copy.casts.get(definition.table, EMPTY).items())),
        trim=trim,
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
    """the cut's tables read from the copy in ONE job (3tears ``keyed_reads_job``): each table's keys lent from the
    moved keys' result where they are (never handed: the serving process copies none), each table one or two
    ``KeyedRead`` (its own cut's keys, and a scope cut's every-scope keys), a table the copy refuses that table's
    verdict alone, and the cut's trim run as the job's step in the same worker (:func:`cut_rows_step`).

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
    reads: list[KeyedRead] = []
    wanted: list[_StepTable] = []
    for at, plan in enumerate(plans):
        named = f"r{at}"
        asked = tuple(f"{named}k{piece}" for piece in range(len(plan.keys)))
        for read, given in zip(asked, plan.keys, strict=True):
            reads.append(
                KeyedRead(
                    name=read,
                    rule=plan.rule,
                    keys=given,
                    columns=tuple(plan.schema.names),
                    casts=plan.casts,
                    key_columns=tuple(plan.rule.key),
                )
            )
        wanted.append(_StepTable(named=named, reads=asked, trim=plan.trim))
    lent = keys.lend({name for plan in plans for name in plan.keys})
    step = KeyedStep.of(cut_rows_step, cut, tuple(wanted))
    done = await pool.run(
        keyed_reads_job,
        copy.root,
        copy.version,
        tuple(reads),
        (lent,),
        step,
        read=False,
        result_pieces=_RESULT_PIECE_BYTES,
    )
    answer: KeyedReads = done.value
    segment = done.segment
    held = {} if segment is None else segment.tables
    answers = {each.name: each for each in answer.answers}
    by_table: dict[str, _TableDone] = {}
    for plan, table in zip(plans, wanted, strict=True):
        mine = [answers[read] for read in table.reads]
        refused = next((each.refused for each in mine if each.refused is not None), None)
        if refused is not None:
            by_table[plan.table] = _TableDone(refused=_refusal(refused), counts=TableCounts())
            continue
        upserts, deletes = f"{table.named}{_UPSERTS}", f"{table.named}{_DELETES}"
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
        )
    return by_table, segment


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
    :raises KeyError: for a table the moved keys or the copy do not hold
    :raises ValueError: when the copy's key for a table lacks a column of its definition's, or the moved keys' result
        is closed
    :raises SharedArrowFullError: when the store has no room for the rows
    :raises SegmentGoneError: when the moved keys' result was closed before the worker mapped it
    :raises BrokenProcessPool: when a worker died
    """
    cut = spec.cut
    schemas = spec.tables
    declared = tuple(
        _Declared(
            table=name,
            key=tuple(table.key),
            scope_column=moved.tables[name].source.scope_column,
            shared=moved.tables[name].source.shared,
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
            plan = _plan(table, held, copy, schemas[table.table].schema, cut, every)
            if plan is not None:
                plans.append(plan)
    by_table: dict[str, _TableDone] = {}
    segment: MappedSegment | None = None
    if plans:
        assert moved.segment is not None, "a table with moved keys has them in the moved keys' result"
        by_table, segment = await _looked_up(pool, copy, cut, plans, moved.segment)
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
    stuck = held.verdict is KeysVerdict.UNKNOWN or unsayable is not None or refused is not None
    why = held.why if held.verdict is KeysVerdict.UNKNOWN else (unsayable or refused)
    named: pa.Table | None = None
    unsplit: pa.Table | None = None
    cleared: tuple[SegmentRows | pa.Table, ...] = ()
    count = 0
    upserts = deletes = None
    if stuck:
        if held.verdict is KeysVerdict.KNOWN:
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
        verdict=RowsVerdict.CANNOT_ADVANCE if stuck else RowsVerdict.DELTA,
        why=why,
        moved=held,
        upserts=upserts,
        deletes=deletes,
        prefixes=named,
        unsplit=unsplit,
        counts=TableCounts() if done is None else done.counts,
        cleared=cleared,
        prefixes_cleared=count,
    )
