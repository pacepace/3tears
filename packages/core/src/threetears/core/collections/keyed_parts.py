"""A copied table's rows of a few asked keys, read from the parts that hold them alone, each searched by key.

**Why** (the reports browser's delta, 2026-12-02). A data change moves a handful of keys, and the pages they show must
look them up in a night-size copy. :meth:`~threetears.core.collections.copy_queries.CopyQueries.lookup` hashed every
row of every part (``arrow_keys.rows_found``): 5 keys at 1M rows read 1M (it reads here since 2026-12-03: 1 part
mapped, 234 key values compared). The copy's apply by key
(``arrow_keys.rows_named``) hashes every row of the part a key lands in: ~19,600 rows of one state's part for 5 keys.
Here each key's part is named from the key itself (``copy_parts.parts_of_keys``; a per-run table's tier by the key's
run, ``copy_parts.tier_of``; a packed scope's pack by the packs index; a table keyed without its scope column by
its locator), only those parts are mapped, and each is searched by binary search over its key columns
(``arrow_keys.rows_at_keys``): the work is the asked keys', about ``log2`` of a part's rows a key, and a column not
asked for is never touched.

**The locator is searched, never hashed** (2026-12-02). A table keyed without its scope column names each key's part
through its locator: a part a scope, each holding that scope's locator values (``shared_copy._write_locator``), so a
value's part is the part of the locator that holds it. Hashing the whole locator to find 5 values read every value
the copy holds (1,000,000 at a night of 1,000,000 rows keyed by a unique ``geo_id``). Each locator part is written in
value order and marked (``shared_copy._Result.write``), so the values are found by binary search over each part in
turn, a value no longer asked once found: at most ``asked * sum(ceil(log2(rows + 1)) + 1)`` over the locator's parts
(4,080 for 5 keys over 51 parts of ~19,600 values), counted in :attr:`KeyedCounts.located`.

**The order is the writer's word.** A part is searched only when its schema says it is in its key's order
(``arrow_keys.KEY_ORDER_MARK``): the copy's writers set it where they find the rows so (``shared_copy``'s part
writes and merges), and a part without it is refused (``arrow_keys.PartNotInKeyOrderError``), never sorted here.

**A table in another shape is refused, never answered absent** (2026-12-02). A key's part is named from the rule, so a
table left in another shape after a rule change (still one whole part, tiered or not by run, cut by another column,
its locator missing or naming a part it does not hold) holds no part of that name, and its keys were answered absent;
the reports browser's delta deletes an absent key's row, so good rows were deleted. The read now proves the shape
before it answers: the part names against the rule (``copy_parts.shape_mismatch``), the rule's columns against the
table's, and each part it maps by its first row (its scope value names that part; a tier's run is in its runs), with
one held part's first row read when no asked key's part is held (:attr:`KeyedCounts.sampled`). Any mismatch raises
:class:`MisshapenTableError`.

**Every row of a group** (:func:`keyed_prefix_rows`, 2026-12-02). A stage computing over groups (every row whose key
starts with given values for the key's first columns) filtered whole views, as nothing else could answer it. A part
in key order holds a group's rows as one run, so the same parts are found the same way and each is searched at both
ends of the run (``arrow_keys.rows_at_prefixes``), the run taken as a zero-copy slice. A prefix without the scope
column (nor the locator) names no part: every part is searched by binary search, never read.

**Blocking and CPU**: run it in a worker process (``shared_copy.keyed_rows_job``,
``shared_copy.keyed_prefix_rows_job``), never on an event loop or a thread. Rows and keys are Arrow throughout; Python
objects here are one a part (a run, for a group), never one a key or a row.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from threetears.core.arrow_keys import (
    KeyPlaces,
    KeysAt,
    key_places,
    PrefixesAt,
    checked_prefixes,
    prefix_rows,
    rows_at_keys,
    rows_at_prefixes,
    rows_found_by_hash,
    rows_taken,
    states_key_order,
)
from threetears.core.collections.copy_parts import (
    LOCATED_PREFIX,
    PACKED_PREFIX,
    WHOLE_PART,
    Locator,
    PartRule,
    is_pack,
    part_name,
    parts_of_keys,
    recorded_rule_of,
    shape_mismatch,
    tier_of,
    tier_scope,
)
from threetears.core.frozen_state import EMPTY
from threetears.core.shared_arrow import TableParts
from threetears.interfaces.errors import PicklesWhole

__all__ = [
    "KeyedCounts",
    "KeyedRows",
    "LocatedValues",
    "MisshapenTableError",
    "PrefixRows",
    "keyed_prefix_rows",
    "keyed_rows",
    "located_values",
    "mapped_keyed_prefix_rows",
    "mapped_keyed_rows",
]


@dataclass(frozen=True, slots=True)
class KeyedCounts:
    """what a keyed read cost, counted (never timed).

    :ivar parts_mapped: the part files mapped: the asked keys' parts, no other
    :ivar compared: the key values compared (``arrow_keys.KeysAt.compared``, over every part searched)
    :ivar taken: the rows taken
    :ivar located: the locator values compared finding a key's part, for a table keyed without its scope column
        (``arrow_keys.KeysAt.compared`` over the locator's parts); 0 otherwise
    :ivar sampled: parts mapped only to read their first row, proving the table is cut as its rule says when no asked
        key's part is held (one at most); 0 otherwise
    :ivar entries: the locator entries taken answering a locator read (``shared_copy.KeyedRead``'s ``located``): one
        a value the copy holds, never a data row; 0 for every other read
    :ivar probes: the record keys a read of a copy's record of recent deletes searched for
        (``shared_copy.record_version_entries``: each pass key's depths in each bucket the record holds); 0 for every
        other read
    :ivar unordered: parts searched that do not say they are in key order, each probed whole by one hash
        (:func:`keyed_rows`' ``by_hash_unordered``); 0 for every other read
    :ivar unordered_rows: the rows of those parts, every one probed
    :ivar buckets: the minute buckets a read of a copy's record of recent deletes probed
        (``shared_copy.record_version_entries``); 0 for every other read
    """

    parts_mapped: int
    compared: int
    taken: int
    located: int = 0
    sampled: int = 0
    entries: int = 0
    probes: int = 0
    unordered: int = 0
    unordered_rows: int = 0
    buckets: int = 0


class MisshapenTableError(PicklesWhole, ValueError):
    """a keyed read asked of a table whose parts are not the shape its rule names (a rule change the copy has not
    re-cut it to, say): its keys cannot be answered, and are never answered absent.

    :ivar table: the table
    :ivar rule: the rule the read was given
    :ivar found: the shape found, in words
    """

    def __init__(self, rule: PartRule, found: str) -> None:
        super().__init__(
            f"{rule.table}: its parts are not the shape its rule names, so its keys are refused, never answered "
            f"absent: found {found}; rule: scope {rule.scope_column!r}, run {rule.run_column!r}, locator "
            f"{rule.locator!r}"
        )
        self.table = rule.table
        self.rule = rule
        self.found = found


@dataclass(frozen=True, slots=True)
class KeyedRows:
    """a keyed read's answer (:func:`keyed_rows`).

    :ivar rows: the rows found, of the columns asked, a part's rows in its key order, parts in name order
    :ivar absent: the asked keys not held (the key's columns, as asked): each key's part, named by the rule over a
        table proven in the rule's shape (:class:`MisshapenTableError` otherwise), searched by key without finding it,
        or not held at all (its scope or its run holds no rows; its locator value is in no locator part), or a key
        with a null (a part's key holds none). **Safe to treat as a delete**: a held key's row is in the part its rule
        names and nowhere else, so a key not found there is not in the table
    :ivar counts: what the read cost
    :ivar searched: the parts searched, by name, in name order
    """

    rows: pa.Table
    absent: pa.Table
    counts: KeyedCounts
    searched: tuple[str, ...] = ()


def _mapped(part: Path | pa.Table) -> pa.Table:
    """a part's file, mapped read-only: its columns are the file's pages, none read until touched; a part already
    mapped (a mapped version's, :func:`mapped_keyed_rows`) as it is."""
    if isinstance(part, pa.Table):
        return part
    with pa.memory_map(str(part), "r") as source:
        return ipc.open_file(source).read_all()


def _picked(names: pa.Array, name: str) -> np.ndarray:
    """the asked keys' row numbers whose part is ``name``."""
    same = pc.fill_null(pc.equal(names, pa.scalar(name, pa.string())), False)
    return np.flatnonzero(np.asarray(same.to_numpy(zero_copy_only=False), dtype=bool))


#: a locator part's columns: the locator value (text), then its scope's part name
_VALUE, _PART = Locator().located.schema.names


@dataclass(frozen=True, slots=True)
class LocatedValues:
    """where asked locator values are among a table's locator parts (:func:`located_values`), and what finding them
    cost.

    :ivar names: each asked value's part name (the locator part's :data:`_PART`), at its row number; null for a value
        no locator part holds
    :ivar parts: each asked value's locator part, as its index among the parts searched; -1 for none
    :ivar rows: each asked value's row in that locator part; -1 for none
    :ivar compared: the locator values compared (``arrow_keys.KeysAt.compared``, over every locator part searched)
    """

    names: pa.Array
    parts: np.ndarray
    rows: np.ndarray
    compared: int


#: open values from which a locator part is searched for them as one batch in value order (``arrow_keys.key_places``)
#: rather than a value at a time (``arrow_keys.rows_at_keys``). A value at a time costs ``ceil(log2(n + 1)) + 1``
#: values a part of ``n``; a batch of ``b`` costs about ``min(b, n) * (log2(max / min + 1) + 2)`` plus its ``b - 1``
#: adjacent compares, its two searches for the part's ends and one sort of the batch, so it wins from a few keys and
#: by far for many: 100,000 new values over 51 parts of 19,608 compared 81,465,830 a value at a time (2026-12-02),
#: 322,313 as a batch past every held value and 2,521,337 among them (in the apply: 2.5 s -> 0.28-0.76 s). Below this the batch's extra compares could pass the per-value bound the keyed read is held to (5 keys,
#: ``5 * 16`` a part), so a few values keep the per-value search
_BATCH_FROM = 16


def located_values(rule: PartRule, keys: pa.Table, located: Sequence[pa.Table]) -> LocatedValues:
    """each key's locator value found among a table's locator parts (each a scope's values, in value order and saying
    so), by binary search over each part in turn, a value no longer asked once found (a value is in one part at most):
    a few values each searched alone (``arrow_keys.rows_at_keys``, at most ``keys * (ceil(log2(rows + 1)) + 1)``
    values compared a locator part searched), from :data:`_BATCH_FROM` open values the distinct values searched as one
    batch in value order (``arrow_keys.key_places``: about ``min(open, rows) * (log2(max / min + 1) + 2)`` a part,
    never ``open * log2(rows)``), never a hash of every value the parts hold. The keyed read (:func:`keyed_rows`) and
    the copy's apply (``shared_copy``: a change's keys' parts, the locator parts its moved values leave and land in)
    find a value's part by it, the one search of a locator.

    :param rule: the table's rule, split and keyed without its scope column
    :ptype rule: PartRule
    :param keys: the keys (their :attr:`PartRule.locator` column; others are not read)
    :ptype keys: pa.Table
    :param located: the table's locator parts, mapped, in part-name order
    :ptype located: Sequence[pa.Table]
    :return: each key's part, its place in the locator, and the values compared
    :rtype: LocatedValues
    :raises ValueError: for a rule with no locator
    :raises arrow_keys.PartNotInKeyOrderError: for a locator part that does not say it is in value order
    """
    if rule.locator is None:
        raise ValueError(f"{rule.table}: a key without {rule.scope_column} is found through its locator")
    column = keys.column(rule.locator)
    values = pc.cast(column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column, pa.string())
    if len(values) >= _BATCH_FROM:
        return _located_in_batch(values, located)
    asked = pa.table({_VALUE: values})
    open_ = np.arange(asked.num_rows, dtype=np.int64)
    found: list[pa.Array] = []
    where: list[np.ndarray] = []
    in_part = np.full(asked.num_rows, -1, dtype=np.int64)
    in_row = np.full(asked.num_rows, -1, dtype=np.int64)
    compared = 0
    for index, part in enumerate(located):
        if not len(open_):
            break
        hit: KeysAt = rows_at_keys(part, asked.take(pa.array(open_, pa.int64())), [_VALUE])
        compared += hit.compared
        got = hit.at >= 0
        if got.any():
            found.append(rows_taken(part, hit.at[got], [_PART]).column(0).combine_chunks())
            where.append(open_[got])
            in_part[open_[got]] = index
            in_row[open_[got]] = hit.at[got]
        open_ = open_[~got]
    return _located_answer(found, where, in_part, in_row, compared)


def _located_answer(
    found: Sequence[pa.Array], where: Sequence[np.ndarray], in_part: np.ndarray, in_row: np.ndarray, compared: int
) -> LocatedValues:
    """the values found, each found value's part name put at its asked row (null for a value no part holds)."""
    count = len(in_part)
    at = np.full(count, -1, dtype=np.int64)
    if where:
        at[np.concatenate(where)] = np.arange(sum(len(each) for each in where), dtype=np.int64)
    joined = pa.concat_arrays(list(found)) if found else pa.array([], pa.string())
    names: pa.Array = joined.take(pa.array(at, pa.int64(), mask=at < 0))
    return LocatedValues(names, in_part, in_row, compared)


def _located_in_batch(values: pa.Array, located: Sequence[pa.Table]) -> LocatedValues:
    """many values found among the locator parts as one batch: the distinct values (a null never found) sorted once,
    each part searched for those not yet found (``arrow_keys.key_places``, still in value order), and every asked value
    answered by its distinct value's place."""
    distinct = pc.unique(values.drop_null())
    ordered = distinct.take(pc.sort_indices(distinct))
    count = len(ordered)
    asked = pa.table({_VALUE: ordered})
    open_ = np.arange(count, dtype=np.int64)
    found: list[pa.Array] = []
    where: list[np.ndarray] = []
    in_part = np.full(count, -1, dtype=np.int64)
    in_row = np.full(count, -1, dtype=np.int64)
    compared = 0
    for index, part in enumerate(located):
        if not len(open_):
            break
        # the batch proven ascending by its first search; each part's open values are a run of it, still ascending
        placed: KeyPlaces = key_places(part, asked.take(pa.array(open_, pa.int64())), [_VALUE], proven=index > 0)
        compared += placed.compared
        got = placed.held
        if got.any():
            found.append(rows_taken(part, placed.places[got], [_PART]).column(0).combine_chunks())
            where.append(open_[got])
            in_part[open_[got]] = index
            in_row[open_[got]] = placed.places[got]
        open_ = open_[~got]
    once = _located_answer(found, where, in_part, in_row, compared)
    # each asked value at its distinct value's answer: one hash of the change's own values
    at = pc.index_in(values, value_set=ordered)
    rows = np.asarray(pc.fill_null(at, -1).to_numpy(zero_copy_only=False), dtype=np.int64)
    valid = rows >= 0
    taken = np.where(valid, rows, 0)
    return LocatedValues(
        once.names.take(at),
        np.where(valid, once.parts[taken], -1),
        np.where(valid, once.rows[taken], -1),
        compared,
    )


def _first_value(rows: pa.Table, column: str) -> pa.Scalar:
    """a part's first row's value of ``column``: one value read, never the column."""
    first = rows.column(column).slice(0, 1).combine_chunks()
    if pa.types.is_dictionary(first.type):
        first = first.dictionary_decode()
    return first[0]


def _misfit(rule: PartRule, part: str, rows: pa.Table, packs: pa.Table | None) -> str | None:
    """how a part's first row says it is not the part its name names under ``rule``; None when it is that part. Its
    scope value names the part (a tier's scope, :func:`~threetears.core.collections.copy_parts.tier_of`; a pack's
    packs index entry), and a tier's run is in its runs. One row read."""
    if not rule.split or rule.scope_column is None or not rows.num_rows:
        return None
    scope = _first_value(rows, rule.scope_column)
    if not scope.is_valid:
        return f"part {part!r}'s first row holding no {rule.scope_column}"
    text = str(pc.cast(pa.array([scope.as_py()], scope.type), pa.string())[0].as_py())
    named = part_name(text)
    tier = tier_of(part)
    if is_pack(part):
        index = None if packs is None else pc.index_in(pa.array([named]), value_set=packs.column(0).combine_chunks())
        at = None if index is None else index[0].as_py()
        if at is None or packs is None or packs.column(1)[at].as_py() != part:
            return (
                f"pack {part!r}'s first row holding {rule.scope_column} {text!r}, which the packs index puts elsewhere"
            )
        return None
    # a marked per-run name that dropped its range (a long scope's) names its scope all the same
    unranged = tier_scope(part) if tier is None else None
    if (tier[0] if tier is not None else unranged if unranged is not None else part) != named:
        return f"part {part!r}'s first row holding {rule.scope_column} {text!r}, which names part {named!r}"
    if tier is not None and rule.run_column is not None:
        run = int(pc.cast(pa.array([_first_value(rows, rule.run_column).as_py()]), pa.int64())[0].as_py())
        if not tier[2] <= run <= tier[3]:
            return f"tier {part!r}'s first row holding {rule.run_column} {run}, outside its runs {tier[2]}-{tier[3]}"
    return None


def _routed(names: pa.Array, packs: pa.Table | None) -> pa.Array:
    """each key's part with a packed scope's keys in its pack (the packs index: scope part name, pack), one hash
    lookup over the index (a row a packed scope), never over the table's rows."""
    if packs is None or not packs.num_rows:
        return names
    at = pc.index_in(names, value_set=packs.column(0).combine_chunks())
    packed = packs.column(1).combine_chunks().take(at)
    routed: pa.Array = pc.if_else(pc.is_valid(packed), packed, names)
    return routed


def keyed_rows(
    parts: Mapping[str, Path],
    rule: PartRule,
    keys: pa.Table,
    schema: pa.Schema,
    *,
    columns: Sequence[str] | None = None,
    located: Sequence[pa.Table] | None = None,
    packs: pa.Table | None = None,
    casts: Mapping[str, str] = EMPTY,
    runs: Mapping[str, pa.Table] | None = None,
    by_hash_unordered: bool = False,
) -> KeyedRows:
    """the rows of a copied table whose key ``keys`` names, read from the parts holding those keys alone, each
    searched by key (``arrow_keys.rows_at_keys``) and only the found rows taken, of ``columns`` alone.

    Each key's part is its scope's (``copy_parts.parts_of_keys``; through ``located``, the locator's parts searched by
    value, for a table keyed without its scope column), its pack's for a packed scope (``packs``), or for a per-run table cut in tiers the tier whose runs
    hold the key's run (``copy_parts.tier_of``). A key whose part the table does not hold, or whose run no tier
    holds, or with a null in it, is absent, its part never mapped. An asked key named twice finds its row once.

    :param parts: the table's parts: part name -> its file (``shared_arrow.TablePartFiles.parts``' paths), or the part
        itself already mapped (a mapped version's, ``shared_arrow.TableParts.rows``); hold the version while they are
        read
    :ptype parts: Mapping[str, Path]
    :param rule: the table's rule (its key, scope column, locator, run column)
    :ptype rule: PartRule
    :param keys: the asked keys (every key column; others are not read)
    :ptype keys: pa.Table
    :param schema: the table's columns (its columns file's schema): the answer's when no part is read
    :ptype schema: pa.Schema
    :param columns: the columns answered, in order; None for every column of ``schema``
    :ptype columns: Sequence[str] | None
    :param located: the table's locator parts, each mapped (a scope's locator values, in value order and saying so:
        ``shared_copy`` writes them so), for a table keyed without its scope column
    :ptype located: Sequence[pa.Table] | None
    :param packs: the table's packs index (each packed scope's part name, then its pack); None for none
    :ptype packs: pa.Table | None
    :param casts: each key column's SQL type, for a column held as text compared by value (as
        ``arrow_keys.rows_found`` takes it)
    :ptype casts: Mapping[str, str]
    :param runs: the run lists the table's per-run parts carry in their footers, by part name, decoded with the
        version's mapping (``shared_arrow.TableParts.runs``): given, a per-run scope's parts are chosen by them
        (:func:`_wanted`), a part carrying none by the range in its name (every range holding the run); None chooses
        by name ranges, one tier a run
    :ptype runs: Mapping[str, pa.Table] | None
    :param by_hash_unordered: a part asked that does not say it is in key order is probed whole by one hash
        (``arrow_keys.rows_found_by_hash``), that part alone, and counted (:attr:`KeyedCounts.unordered`, its rows in
        :attr:`KeyedCounts.unordered_rows`); False refuses it. Only the copy's merge worker's read of its held rows
        asks it (:func:`mapped_keyed_rows`): its old read hashed every part, so a part written before the order mark
        is read there as before, by that part's rows, while a lookup refuses it as it always has
    :ptype by_hash_unordered: bool
    :return: the rows, the absent keys, and what the read cost
    :rtype: KeyedRows
    :raises KeyError: for a key column ``keys`` lacks, or a column asked that the table does not hold
    :raises arrow_keys.PartNotInKeyOrderError: for a part asked (unless ``by_hash_unordered``), or a locator part, that
        does not say it is in order
    :raises MisshapenTableError: for a table not in the shape ``rule`` names: its parts' names (``copy_parts.
        shape_mismatch``), its columns, a mapped part's first row, its locator or packs index naming a part it does
        not hold; never an absent answer
    :raises ValueError: for a table keyed without its scope column and no locator
    """
    key = list(rule.key)
    answered = _answered(rule, parts, schema, columns)
    missing = sorted(set(key) - set(keys.column_names))
    if missing:
        raise KeyError(f"{rule.table}: the asked keys lack key columns {missing}")
    asked = keys.select(key)
    at = np.full(asked.num_rows, -1, dtype=np.int64)
    # a key with a null names no part (a part's key holds none): absent, and kept out of the part's naming
    searched = _searched(asked)
    named = asked if len(searched) == asked.num_rows else asked.take(pa.array(searched, pa.int64()))
    by_locator = rule.scope_column is not None and rule.scope_column not in named.column_names
    located_compared = 0
    through_locator = by_locator and located is not None
    if through_locator and located is not None:
        if parts and not located:
            raise MisshapenTableError(rule, f"no locator part, where it holds {len(parts)} parts")
        by_value = located_values(rule, named, located)
        names, located_compared = by_value.names, by_value.compared
    else:
        names = parts_of_keys(rule, named)
    wanted, unheld = _wanted(
        rule, parts, _routed(_one_array(names), packs), named, searched, indexed=through_locator, runs=runs
    )
    sampled = _sampled(rule, parts, packs, unheld=unheld and not wanted)
    found: list[pa.Table] = []
    compared = unordered = unordered_rows = 0
    for part in sorted(wanted):
        rows = wanted[part]
        held_rows = _proven(rule, parts, part, packs)
        part_keys = asked.take(pa.array(rows, pa.int64()))
        if by_hash_unordered and not states_key_order(held_rows.schema, key):
            # a part written before the order mark: this part alone probed whole, counted, never the table
            hits, holds = rows_found_by_hash(held_rows, part_keys, key, casts)
            unordered += 1
            unordered_rows += held_rows.num_rows
            # only whether a key was found anywhere is read of ``at`` (its absent keys, below): 0 stands for found
            at[rows[holds]] = np.maximum(at[rows[holds]], 0)
        else:
            hit: KeysAt = rows_at_keys(held_rows, part_keys, key, casts)
            compared += hit.compared
            # a key may be searched in more than one part (a run held in two parts, chosen by run lists): found in one
            at[rows] = np.maximum(at[rows], hit.at)
            hits = hit.rows
        if len(hits):
            found.append(rows_taken(held_rows, hits, answered))
    taken = _joined(found, schema, answered)
    absent = asked.take(pa.array(np.flatnonzero(at < 0), pa.int64()))
    return KeyedRows(
        taken,
        absent,
        KeyedCounts(
            len(wanted),
            compared,
            taken.num_rows,
            located_compared,
            sampled,
            unordered=unordered,
            unordered_rows=unordered_rows,
        ),
        tuple(sorted(wanted)),
    )


def mapped_keyed_rows(
    mapped: Mapping[str, TableParts],
    table: str,
    asked: Sequence[str],
    keys: pa.Table,
    *,
    columns: Sequence[str] | None = None,
    casts: Mapping[str, str] = EMPTY,
    by_hash_unordered: bool = False,
) -> KeyedRows:
    """:func:`keyed_rows` over a version a worker holds mapped (``shared_arrow.read_version``'s
    ``MappedVersion.parts``): the rows of ``table`` whose key ``keys`` names, from the parts holding those keys alone,
    each already mapped, never opened again. What ``shared_copy.keyed_version_rows`` reads from the version's files,
    read here from the mapping: the rule the table's columns file records (``copy_parts.recorded_rule_of``), its
    locator's parts (``copy_parts.LOCATED_PREFIX``) for keys without its scope column, its packs index
    (``copy_parts.PACKED_PREFIX``), and its per-run parts' run lists, decoded once with the mapping.

    **Why** (dev replay 8, one pod, 2026-12-11): the copy's merge worker read a pass's held rows from the mapping by
    one hash of every key column of the whole table, every part of it joined (``arrow_keys.rows_found``), so a pass's
    stage grew with the rows the copy keeps, never with its change: the same update shape 39 commits apart staged in
    1.30 then 1.76 s (34k rows) and 1.98 then 3.21 s (69k), on course for 90-115 s a pass by the night's end. Read here,
    a pass costs its keys' binary searches of their own parts (``asked * (ceil(log2(rows + 1)) + 1)`` rows a part).

    Blocking and CPU: in a worker, the version held (its read lock, ``read_version``).

    :param mapped: the version's tables held in parts, mapped (``MappedVersion.parts``)
    :ptype mapped: Mapping[str, TableParts]
    :param table: the table
    :ptype table: str
    :param asked: the columns the keys ask by: a table holding no part and recording no rule (a consumer's first
        version) is read as held whole by them, as ``shared_copy.recorded_rule`` reads it
    :ptype asked: Sequence[str]
    :param keys: the asked keys
    :ptype keys: pa.Table
    :param columns: the columns answered; None for every column
    :ptype columns: Sequence[str] | None
    :param casts: as :func:`keyed_rows`
    :ptype casts: Mapping[str, str]
    :param by_hash_unordered: as :func:`keyed_rows`
    :ptype by_hash_unordered: bool
    :return: the rows, the absent keys, and what the read cost
    :rtype: KeyedRows
    :raises LookupError: when the version holds no such table in parts, or holds parts of it and records no rule
    :raises MisshapenTableError: as :func:`keyed_rows`
    :raises arrow_keys.PartNotInKeyOrderError: as :func:`keyed_rows`
    """
    held = mapped.get(table)
    if held is None or held.columns is None:
        raise LookupError(f"the copy's mapped version holds no table {table!r} in parts")
    rule = recorded_rule_of(held.columns)
    if rule is None and held.names:
        raise LookupError(
            f"{table}: the copy's version records no rule its parts were cut by (its columns file says none), so it "
            "cannot be read by key"
        )
    ruled = PartRule(table, tuple(asked)) if rule is None else rule
    by_locator = ruled.locator is not None and ruled.scope_column not in keys.column_names
    located = mapped.get(f"{LOCATED_PREFIX}{table}")
    packed = mapped.get(f"{PACKED_PREFIX}{table}")
    return keyed_rows(
        held.rows,
        ruled,
        keys,
        held.columns.remove_metadata(),
        columns=columns,
        # in part-name order, as the version's files name them (``shared_copy._located_parts``)
        located=([] if located is None else [located.rows[name] for name in located.names]) if by_locator else None,
        packs=_packs_index(packed) if ruled.split else None,
        casts=casts,
        runs=held.runs,
        by_hash_unordered=by_hash_unordered,
    )


#: a split table's packs index's columns: each packed scope value's part name, then its pack (``shared_copy`` writes
#: it so: ``Locator``'s two text columns)
_PACKS_INDEX = Locator().located.schema


def _packs_index(packed: TableParts | None) -> pa.Table:
    """a split table's packs index as a mapped version holds it (one part, ``copy_parts.WHOLE_PART``); empty for none,
    as ``shared_copy._index_of`` reads it from the version's files."""
    held = None if packed is None else packed.rows.get(WHOLE_PART)
    return _PACKS_INDEX.empty_table() if held is None else held.cast(_PACKS_INDEX)


def _answered(rule: PartRule, parts: Mapping[str, Path], schema: pa.Schema, columns: Sequence[str] | None) -> list[str]:
    """the columns a read answers, once the table is proven in its rule's shape by its parts' names and its columns.

    :raises MisshapenTableError: for parts or columns not the rule's shape
    :raises KeyError: for a column asked that the table does not hold
    """
    shape = shape_mismatch(rule, parts)
    if shape is not None:
        raise MisshapenTableError(rule, shape)
    ruled = {
        *rule.key,
        *(column for column in (rule.scope_column, rule.run_column, rule.locator) if column is not None),
    }
    lacking = sorted(ruled - set(schema.names))
    if lacking:
        raise MisshapenTableError(rule, f"columns {schema.names}, without the rule's {lacking}")
    answered = list(schema.names if columns is None else columns)
    stray = sorted(set(answered) - set(schema.names))
    if stray:
        raise KeyError(f"{rule.table}: asked for columns it does not hold: {stray}")
    return answered


def _searched(asked: pa.Table) -> np.ndarray:
    """the asked rows with no null in any column: a null names no part and matches no row (a part's key holds none)."""
    valid = np.ones(asked.num_rows, dtype=bool)
    for values in asked.columns:
        if values.null_count:
            valid &= np.asarray(pc.is_valid(values).to_numpy(zero_copy_only=False), dtype=bool)
    return np.flatnonzero(valid)


def _one_array(values: pa.Array | pa.ChunkedArray) -> pa.Array:
    """a column as one array."""
    return values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values


def _wanted(
    rule: PartRule,
    parts: Mapping[str, Path],
    names: pa.Array,
    named: pa.Table,
    searched: np.ndarray,
    *,
    indexed: bool,
    runs: Mapping[str, pa.Table] | None = None,
) -> tuple[dict[str, np.ndarray], bool]:
    """each held part an asked row's part name names, with the asked rows (their numbers among all asked) it is
    searched for, and whether some asked row's part is not held. A scope cut by run names its tier whose runs hold the
    asked run when ``named`` holds the run column, else every tier of the scope (a group of runs may lie in each); a
    run no tier holds names none.

    :param names: each of ``named``'s part name (null for none)
    :ptype names: pyarrow.Array
    :param named: the asked rows searched (``searched``'s)
    :ptype named: pyarrow.Table
    :param indexed: whether ``names`` came from the version's own index (its locator): a name it does not hold is then
        a misshapen table, never an absent row
    :ptype indexed: bool
    :param runs: the per-run parts' run lists by part name (:func:`keyed_rows`); given, a scope cut by run names
        every per-run part of the scope (``copy_parts.tier_scope``: its name ranged or not) whose run list holds the
        asked run, a key searched in each (one run may lie in two parts, ``design-copy-writes-only-what-changed.md``
        2.2), and a part carrying no list for every asked key whose run lies inside the run range its name carries
        (:func:`_held_by_part`; every asked key of its scope when its name carries none); without the run column
        asked, every per-run part of the scope
    :ptype runs: Mapping[str, pa.Table] | None
    :raises MisshapenTableError: for an index (a locator, a packs index) naming a part the table does not hold
    """
    # a per-run scope's parts are chosen part by part, by run list where the part carries one, else by the range its
    # name carries (_held_by_part), never as the one tier whose first run is at or below the key's: since a change's
    # own rows land in an arrival part (``shared_copy._arrival_parts``) whose range overlaps the state's older parts,
    # a run may lie inside two parts' ranges, and the one tier found by its first run answered a key held in the
    # other absent (``design-copy-writes-only-what-changed.md`` 2.3). With disjoint ranges this picks the same one part
    listed = rule.run_column is not None
    lists: Mapping[str, pa.Table] = EMPTY if runs is None else runs
    by_scope = _per_run_parts(parts) if listed else {}
    wanted: dict[str, np.ndarray] = {}
    unheld = False
    for name in pc.unique(names.drop_null()).to_pylist():
        picked = _picked(names, str(name))
        if name in parts:
            wanted[str(name)] = searched[picked]
            continue
        if listed and rule.run_column is not None and str(name) in by_scope:
            own = by_scope[str(name)]
            if rule.run_column not in named.column_names:
                for part in own:
                    wanted[part] = searched[picked]
                continue
            asked_runs = pc.cast(named.column(rule.run_column).take(pa.array(picked, pa.int64())), pa.int64())
            for part in own:
                mine = picked[_held_by_part(asked_runs, lists.get(part), part)]
                if len(mine):
                    wanted[part] = searched[mine]
            continue
        if indexed or is_pack(str(name)):
            # the version's own index (its locator, its packs index) names a part it does not hold
            raise MisshapenTableError(rule, f"its index naming part {name!r}, which it does not hold")
        unheld = True
    return wanted, unheld


def _held_by_part(asked_runs: pa.Array, held_runs: pa.Table | None, part: str) -> np.ndarray:
    """which asked runs (one a key) a per-run part may hold, as a mask: those its run list names; with no list, those
    inside the run range its own name carries (``copy_parts.tier_of``); with no list and no range in its name (a
    marked name of a long scope, ``copy_parts.tier_part``), every one.

    **Why the name's range for a part with no list** (dev replay, two pods, 2026-12-11). The list-less case was kept
    for parts written before the lists, read as their state's, as the copy was to write a list on every part it
    writes; it did not then (``shared_copy`` wrote none, only the writer's fold did; it writes one on every per-run
    part since the arrival parts were folded in, 2026-12-14), so every copy-written part of a
    per-run table is list-less and was searched for every asked key of its state. For one 34,001-key forecast update
    the copy stage's held read searched 117 parts, then 901 parts later in the same replay (rows probed 0.45M -> 2.76M, stage
    0.55 -> 3.8 s, about 4.2 ms a part searched), bounded only by the tier limit (24 tiers a state x 51 states), all of
    it ``lsf_projections`` (a level-0 part a state a change), while a new run's 15,986 keys all miss in every older
    tier. A key's run is in its key, so the part's name range prunes it.

    **Why it is safe.** Every name a per-run part is given covers its rows' runs: the copy names a new part by its
    rows' lowest and highest run and widens a held part's name to every run it places into it
    (``shared_copy._arrival_parts``), names a merge by its inputs' joint range, and the writer names a piece by its
    rows' runs or its held range widened by the runs joining it (``full_pieces._rewritten``, ``_new``). ``_misfit``
    checks only a part's first row's run against its range (its lowest run only where the run follows the scope in the
    key), so it is a spot check of the name, never a proof that every row lies inside it. Ranges may overlap (pieces chosen by list
    may share runs), so each part whose range holds the run is searched, never one picked by its first run: a key in
    two ranges is searched in both."""
    if held_runs is not None:
        inside = pc.is_in(asked_runs, value_set=held_runs.column("run").combine_chunks())
    else:
        tier = tier_of(part)
        inside = (
            pa.array(np.ones(len(asked_runs), dtype=bool))
            if tier is None
            else pc.and_(pc.greater_equal(asked_runs, tier[2]), pc.less_equal(asked_runs, tier[3]))
        )
    return np.asarray(pc.fill_null(inside, False).to_numpy(zero_copy_only=False), dtype=bool)


def _per_run_parts(parts: Mapping[str, Path]) -> dict[str, list[str]]:
    """each scope's per-run parts (``copy_parts.tier_scope``: a name ranged, marked, or marked without its range), in
    name order. A Python object a part."""
    found: dict[str, list[str]] = {}
    for part in sorted(parts):
        scope = tier_scope(part)
        if scope is not None:
            found.setdefault(scope, []).append(part)
    return found


def _sampled(rule: PartRule, parts: Mapping[str, Path], packs: pa.Table | None, *, unheld: bool) -> int:
    """with no asked row's part held, one held part's first row read to prove the table is cut as its rule says before
    its rows are answered absent; the parts so read (one at most).

    :raises MisshapenTableError: for a first row naming another part
    """
    if not unheld or not parts:
        return 0
    first = min(parts)
    misfit = _misfit(rule, first, _mapped(parts[first]), packs)
    if misfit is not None:
        raise MisshapenTableError(rule, misfit)
    return 1


def _proven(rule: PartRule, parts: Mapping[str, Path], part: str, packs: pa.Table | None) -> pa.Table:
    """a part mapped, its first row proving it is the part its name names.

    :raises MisshapenTableError: for a first row naming another part
    """
    held_rows = _mapped(parts[part])
    misfit = _misfit(rule, part, held_rows, packs)
    if misfit is not None:
        raise MisshapenTableError(rule, misfit)
    return held_rows


def _joined(found: Sequence[pa.Table], schema: pa.Schema, answered: Sequence[str]) -> pa.Table:
    """the rows found over the parts, one after another, of the answered columns' fields."""
    projected = pa.schema([schema.field(column) for column in answered])
    return pa.concat_tables([table.cast(projected) for table in found]) if found else projected.empty_table()


# -- every row of a group: a keyed range read over a table's parts --------------------------------------------------


@dataclass(frozen=True, slots=True)
class PrefixRows:
    """a keyed range read's answer (:func:`keyed_prefix_rows`).

    :ivar rows: every row of each group found, of the columns asked: a part's runs in its key order, parts in name
        order; each run a zero-copy slice of its part's file
    :ivar runs: which asked prefix each run of ``rows`` answers, a run a row, in ``rows``' order: ``prefix`` (the
        prefix's row number among those asked; a prefix asked twice, its first asking), ``offset`` (the run's first
        row in ``rows``) and ``rows`` (its row count), each int64. A group lying in several parts is a run a part
    :ivar absent: the asked prefixes no searched part holds a row of (the prefix's columns, as asked), each asking:
        every part that could hold the group (named by the rule over a table proven in its shape) searched without
        finding it, or none held, or a prefix with a null
    :ivar counts: what the read cost (:class:`KeyedCounts`: ``taken`` the groups' rows)
    :ivar searched: the parts searched, by name, in name order
    """

    rows: pa.Table
    runs: pa.Table
    absent: pa.Table
    counts: KeyedCounts
    searched: tuple[str, ...] = ()


#: the columns of :attr:`PrefixRows.runs`
_RUNS = pa.schema([pa.field("prefix", pa.int64()), pa.field("offset", pa.int64()), pa.field("rows", pa.int64())])


def keyed_prefix_rows(
    parts: Mapping[str, Path],
    rule: PartRule,
    prefixes: pa.Table,
    schema: pa.Schema,
    *,
    columns: Sequence[str] | None = None,
    located: Sequence[pa.Table] | None = None,
    packs: pa.Table | None = None,
    casts: Mapping[str, str] = EMPTY,
    runs: Mapping[str, pa.Table] | None = None,
) -> PrefixRows:
    """every row of a copied table whose key starts with an asked prefix (values for the key's first ``k`` columns,
    ``k`` from one to the whole key): each group read from the parts that can hold it alone, each searched at both
    ends of the group's run (``arrow_keys.rows_at_prefixes``), the run taken as a zero-copy slice of ``columns``.

    **The parts a prefix is searched in**, found as the exact read finds a key's:

    - a table held whole: its one part;
    - the scope column among the prefix's columns: the scope's part (its pack's, ``packs``, for a packed scope); for
      a table cut by run, the tier whose runs hold the prefix's run when the run column is among them too, else every
      tier of the scope (a group of runs may lie in each);
    - the scope column not among them but the locator is (a key column naming one scope value): the locator's parts
      searched by value (``located_values``, at most ``prefixes * sum(ceil(log2(rows + 1)) + 1)`` values over the
      locator's parts, :attr:`KeyedCounts.located`), naming the one part that holds the group;
    - neither: a group may lie in any part, so every part is searched for every prefix, each by binary search (at
      most ``k * (2 * ceil(log2(rows + 1)) + 1)`` values a prefix a part), never read whole. Measured (2026-12-02,
      1,000,000 rows over 51 parts of ~19,608, 5 prefixes of a three-column key's first column, 40 rows each over 40
      parts): 51 parts mapped, 6,236 key values compared (the bound 7,905), 200 rows taken. With the scope in the
      prefix, 4 parts and 278 values; through the locator, 5 parts, 320 locator values and 138 key values.

    Every part mapped is proven by its first row (``_misfit``), as the exact read's are, and with no candidate part
    held one part's first row is read before the prefixes are answered absent. A part is never read whole.

    :param parts: the table's parts: part name -> its file; hold the version while they are read
    :ptype parts: Mapping[str, Path]
    :param rule: the table's rule
    :ptype rule: PartRule
    :param prefixes: the asked prefixes: the key's first ``k`` columns, no other (``arrow_keys.checked_prefixes``)
    :ptype prefixes: pa.Table
    :param schema: the table's columns: the answer's when no part is read
    :ptype schema: pa.Schema
    :param columns: the columns answered, in order; None for every column of ``schema``
    :ptype columns: Sequence[str] | None
    :param located: the table's locator parts, mapped, for a table keyed without its scope column whose prefix holds
        its locator column
    :ptype located: Sequence[pa.Table] | None
    :param packs: the table's packs index; None for none
    :ptype packs: pa.Table | None
    :param casts: as :func:`keyed_rows`
    :ptype casts: Mapping[str, str]
    :param runs: as :func:`keyed_rows`: a per-run scope's parts chosen by their run lists
    :ptype runs: Mapping[str, pa.Table] | None
    :return: the groups' rows, which prefix each run answers, the prefixes matching nothing, and what the read cost
    :rtype: PrefixRows
    :raises arrow_keys.KeyPrefixError: for a prefix that is no leading slice of the key, or a value that does not
        cast to the table's column
    :raises KeyError: for a column asked that the table does not hold
    :raises arrow_keys.PartNotInKeyOrderError: for a part searched, or a locator part, that does not say it is in order
    :raises MisshapenTableError: for a table not in the shape ``rule`` names; never an absent answer
    :raises ValueError: for a prefix holding the locator column but not the scope column, and no locator
    """
    key = list(rule.key)
    answered = _answered(rule, parts, schema, columns)
    width = checked_prefixes(prefixes, key, schema, casts).num_columns
    asked = prefixes.select(key[:width])
    searched = _searched(asked)
    named = asked if len(searched) == asked.num_rows else asked.take(pa.array(searched, pa.int64()))
    located_compared = 0
    if rule.split and rule.scope_column not in named.column_names and rule.locator not in named.column_names:
        # a group may lie in any part: each is searched for every prefix
        wanted, unheld = {part: searched for part in parts}, not parts
    else:
        through_locator = rule.split and rule.scope_column not in named.column_names and located is not None
        if through_locator and located is not None:
            if parts and not located:
                raise MisshapenTableError(rule, f"no locator part, where it holds {len(parts)} parts")
            by_value = located_values(rule, named, located)
            names, located_compared = by_value.names, by_value.compared
        else:
            names = parts_of_keys(rule, named)
        wanted, unheld = _wanted(
            rule, parts, _routed(_one_array(names), packs), named, searched, indexed=through_locator, runs=runs
        )
    sampled = _sampled(rule, parts, packs, unheld=unheld and not wanted)
    matched = np.zeros(asked.num_rows, dtype=bool)
    found: list[pa.Table] = []
    prefix_ids: list[np.ndarray] = []
    lengths: list[np.ndarray] = []
    compared = 0
    for part in sorted(wanted):
        rows = wanted[part]
        held_rows = _proven(rule, parts, part, packs)
        hit: PrefixesAt = rows_at_prefixes(held_rows, asked.take(pa.array(rows, pa.int64())), key, casts)
        compared += hit.compared
        matched[rows[hit.stop > hit.start]] = True
        hit_runs = hit.runs
        if len(hit_runs):
            found.append(prefix_rows(held_rows, hit, answered))
            prefix_ids.append(rows[hit_runs])
            lengths.append(hit.stop[hit_runs] - hit.start[hit_runs])
    taken = _joined(found, schema, answered)
    sizes = np.concatenate(lengths) if lengths else np.zeros(0, dtype=np.int64)
    offsets = np.concatenate([[0], np.cumsum(sizes)[:-1]]).astype(np.int64) if len(sizes) else sizes
    runs_table = pa.Table.from_arrays(
        [
            pa.array(np.concatenate(prefix_ids) if prefix_ids else sizes, pa.int64()),
            pa.array(offsets, pa.int64()),
            pa.array(sizes, pa.int64()),
        ],
        schema=_RUNS,
    )
    absent = asked.take(pa.array(np.flatnonzero(~matched), pa.int64()))
    return PrefixRows(
        taken,
        runs_table,
        absent,
        KeyedCounts(len(wanted), compared, taken.num_rows, located_compared, sampled),
        tuple(sorted(wanted)),
    )


def mapped_keyed_prefix_rows(
    mapped: Mapping[str, TableParts],
    table: str,
    prefixes: pa.Table,
    *,
    columns: Sequence[str] | None = None,
    casts: Mapping[str, str] = EMPTY,
) -> PrefixRows:
    """:func:`keyed_prefix_rows` over a table a worker holds mapped (``shared_arrow.read_version``'s
    ``MappedVersion.parts``, or a reload's staged full mapped so, ``copy_key_work._staged_full_parts``): every row of
    ``table`` whose key starts with an asked prefix, each group searched at both ends of its run in the parts that can
    hold it alone, never read whole. The rule is the one the table's columns file records; its locator's parts
    (``copy_parts.LOCATED_PREFIX``) are searched for a prefix naming the locator column but not the scope column, and
    its packs index (``copy_parts.PACKED_PREFIX``) routes a packed scope, as :func:`mapped_keyed_rows` reads them.

    Blocking and CPU: in a worker, the mapping held while the answer's rows are read (they are slices of its files).

    :param mapped: the tables held in parts, mapped (``MappedVersion.parts``' shape)
    :ptype mapped: Mapping[str, TableParts]
    :param table: the table
    :ptype table: str
    :param prefixes: the asked prefixes: the key's first ``k`` columns, no other (``arrow_keys.checked_prefixes``)
    :ptype prefixes: pa.Table
    :param columns: the columns answered; None for every column
    :ptype columns: Sequence[str] | None
    :param casts: as :func:`keyed_rows`
    :ptype casts: Mapping[str, str]
    :return: the groups' rows, which prefix each run answers, the prefixes matching nothing, what the read cost
    :rtype: PrefixRows
    :raises LookupError: when the mapping holds no such table in parts, or records no rule for it
    :raises MisshapenTableError: as :func:`keyed_prefix_rows`
    :raises arrow_keys.PartNotInKeyOrderError: as :func:`keyed_prefix_rows`
    """
    held = mapped.get(table)
    if held is None or held.columns is None:
        raise LookupError(f"the mapping holds no table {table!r} in parts")
    rule = recorded_rule_of(held.columns)
    if rule is None:
        raise LookupError(
            f"{table}: its columns file records no rule its parts were cut by, so it is read by no prefix"
        )
    schema = held.columns.remove_metadata()
    asked = set(checked_prefixes(prefixes, rule.key, schema, casts).column_names)
    by_locator = rule.locator is not None and rule.scope_column not in asked and rule.locator in asked
    located = mapped.get(f"{LOCATED_PREFIX}{table}")
    packed = mapped.get(f"{PACKED_PREFIX}{table}")
    return keyed_prefix_rows(
        held.rows,
        rule,
        prefixes,
        schema,
        columns=columns,
        # in part-name order, as the version's files name them (``shared_copy._located_parts``)
        located=([] if located is None else [located.rows[name] for name in located.names]) if by_locator else None,
        packs=_packs_index(packed) if rule.split else None,
        casts=casts,
        runs=held.runs,
    )
