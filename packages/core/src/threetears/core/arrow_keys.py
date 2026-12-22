"""Arrow rows matched by a key of several columns, in Arrow's compute kernels alone: never through Acero.

**Why not Acero** (``Table.join``, ``Table.group_by``, ``Table.filter`` given an expression): each runs an Acero plan
whose answer is ``DeclarationToTable``'s, and that answer is whatever the plan's table sink holds when the plan
reports itself finished (Arrow 25.0.1 ``acero/exec_plan.cc``, ``DeclarationToTableImpl``: ``*output_table``, never
checked). The sink sets it in a task it adds to the plan's scheduler as its input ends (``sink_node.cc``,
``ConsumingSinkNode::Finish``); a plan that reports itself finished before that task has run answers a null table with
an OK status. pyarrow wraps it as a ``Table`` whose C++ table is null, and the first use of it dereferences null:
reports' loop_timing run of 2026-11-18 04:40 died so (SIGSEGV, ``KERN_INVALID_ADDRESS at 0x8``, the table's schema
read at offset 8 of a null table: ``Table.column`` on ``follower_parts._named_rows``' left semi join, macOS crash
report ``python3.14-2026-11-18-044013.ips``). Arrow's own batch path checks for the same plan finishing early
("Plan finished but it did not emit the expected number of batches", apache/arrow GH-49948's intermittent parallel
``HashJoin`` failure); the table path does not. Rare and timing-bound: one run of eleven full loop_timing runs on the
build machine, none in some forty runs of the dying test alone.

So a key of several columns is coded instead: each column's values dictionary-encoded (a hash kernel) over every
table's rows together, the codes combined into one int64 per row, and the rows matched by ``is_in`` over the codes
(another hash kernel) or made distinct by ``np.unique``. Equal codes are exactly equal keys: each column's code is
its value's place in that column's dictionary, and the combination is a mixed-radix number, re-coded whenever the
next column would overflow it. A null is a value of its own (``null_encoding="encode"``), as a key column never holds
one (L3's primary key, a settle's keys) but a join on ``=`` would never match one.

Moved here from reports (``aibots_reports.pod.arrow_keys``, 2026-11-18), where it replaced four Acero sites; 3tears'
own :meth:`threetears.core.cache.duckdb.DuckDBBackend.storage_arrow` keeps the last row of each key by
:func:`last_rows` instead of a ``group_by``. The enforcement rule ``tests/enforcement/test_no_acero_tables.py`` keeps
every package's source off Acero.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from threetears.interfaces.errors import PicklesWhole

from threetears.core.frozen_state import EMPTY

__all__ = [
    "utc_micros",
    "instant_seconds",
    "CANONICAL_CASTS",
    "KEY_ORDER_MARK",
    "KeyPlaces",
    "KeyPrefixError",
    "KeysAt",
    "MergedOrder",
    "NullKeyError",
    "PREFIX_SCOPE",
    "PREFIX_WIDTH",
    "PartNotInKeyOrderError",
    "PrefixesAt",
    "SplicedOrder",
    "canonical_texts",
    "checked_prefixes",
    "decimal_texts",
    "distinct_keys",
    "distinct_rows",
    "greatest_at_keys",
    "greatest_rows",
    "key_codes",
    "key_places",
    "last_rows",
    "merged_order",
    "prefix_rows",
    "prefix_table_schema",
    "prefix_widths",
    "repeats_a_key",
    "rows_at_keys",
    "rows_at_prefixes",
    "rows_named",
    "rows_found",
    "rows_found_by_hash",
    "rows_taken",
    "spliced_order",
    "rows_not_named",
    "states_key_order",
    "held_spellings",
    "instants_respelled",
    "stored_instants",
    "zoned_instant_texts",
]

#: the most distinct keys a combined code may count before the next column is folded in: past it the codes so far are
#: coded again (their own dictionary), so the mixed-radix number never passes an int64
_CODE_ROOM: Final = 1 << 62


def _column_codes(columns: Sequence[pa.ChunkedArray | pa.Array]) -> tuple[np.ndarray, int]:
    """one column's values over several tables, each value coded by its place in one dictionary of them all.

    :param columns: the column of each table; each after the first is cast to the first's type (a column of nulls
        alone is typed null)
    :ptype columns: Sequence[pa.ChunkedArray | pa.Array]
    :return: every row's code (the tables' rows one after another), and the dictionary's size
    :rtype: tuple[np.ndarray, int]
    """
    kind = columns[0].type
    chunks = [
        chunk
        for column in columns
        for chunk in (column.chunks if isinstance(column, pa.ChunkedArray) else [column])
        if len(chunk)
    ]
    values = pa.concat_arrays([chunk.cast(kind) for chunk in chunks]) if chunks else pa.array([], kind)
    encoded = pc.dictionary_encode(values, null_encoding="encode")
    codes = encoded.indices.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    return codes, max(len(encoded.dictionary), 1)


def key_codes(tables: Sequence[pa.Table], key: Sequence[str], *, instants: Collection[str] = ()) -> list[np.ndarray]:
    """each table's rows' keys as int64 codes, one code a key: two rows of any of the tables hold the same code
    exactly when they hold the same key.

    :param tables: the tables, each holding every key column, of the same types
    :ptype tables: Sequence[pa.Table]
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param instants: the key's ``timestamptz`` columns, each coded by its instant (:func:`utc_micros`), never its
        text: one instant in any two spellings is one value, a sub-second apart two
    :ptype instants: Collection[str]
    :return: each table's codes, a row's at its row number
    :rtype: list[np.ndarray]
    :raises ValueError: for no key column
    :raises pyarrow.ArrowInvalid: for a value of an instant column that is no instant Arrow reads
    """
    if not key:
        raise ValueError("a key names at least one column")
    if any(column in instants for column in key):
        tables = [_instants_coded(table.select(list(key)), instants) for table in tables]
    combined: np.ndarray | None = None
    count = 1
    for column in key:
        codes, size = _column_codes([table[column] for table in tables])
        if combined is None:
            combined, count = codes, size
            continue
        if count * size >= _CODE_ROOM:
            recoded = pc.dictionary_encode(pa.array(combined))
            combined = recoded.indices.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            count = max(len(recoded.dictionary), 1)
        combined = combined * size + codes
        count *= size
    assert combined is not None  # noqa: S101 -- a key names at least one column
    bounds = np.cumsum([0, *(table.num_rows for table in tables)])
    return [combined[start:end] for start, end in zip(bounds[:-1], bounds[1:], strict=True)]


def rows_named(held: pa.Table, named: pa.Table, key: Sequence[str], *, instants: Collection[str] = ()) -> np.ndarray:
    """the row numbers of ``held``'s rows whose key ``named`` holds: a left semi join's rows, by number.

    :param held: the rows looked in
    :ptype held: pa.Table
    :param named: the keys looked for (``key``'s columns, of ``held``'s types; other columns are not read)
    :ptype named: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param instants: the key's ``timestamptz`` columns, each matched by its instant (:func:`utc_micros`), never
        its text: one instant in any two spellings is one value, a sub-second apart two
    :ptype instants: Collection[str]
    :return: the row numbers, ascending
    :rtype: np.ndarray
    :raises pyarrow.ArrowInvalid: for a value of an instant column that is no instant Arrow reads

    Coded by ``named``'s values alone, a column at a time, the column naming the most distinct values first: its held
    values looked up (``index_in``) among them, and only the rows still holding a named value looked up in the next
    column, so the part is probed whole once and its few candidates after. Coded over both sides together
    (:func:`key_codes`), a 28k-row part matched against 382 named keys of six columns took 1.46 ms, 3x the Acero join
    it replaces (0.48 ms on Arrow's thread pool); every column probed whole, 1.16 ms (``index_in`` ~140 us a text
    column of 28k rows); so, 0.53 ms on the calling thread alone (2026-11-18).
    """
    found = np.empty(0, dtype=np.int64)
    if held.num_rows and named.num_rows:
        if any(column in instants for column in key):
            held = _instants_coded(held.select(list(key)), instants)
            named = _instants_coded(named.select(list(key)), instants)
        kinds = {column: held.schema.field(column).type for column in key}
        values = {column: pc.unique(named[column].cast(kinds[column])) for column in key}
        rows = np.arange(held.num_rows, dtype=np.int64)
        held_code = np.zeros(held.num_rows, dtype=np.int64)
        named_code = np.zeros(named.num_rows, dtype=np.int64)
        count = 1
        for column in sorted(key, key=lambda name: -len(values[name])):
            size = max(len(values[column]), 1)
            whole = len(rows) == held.num_rows
            at_held = _places(held[column] if whole else held[column].take(pa.array(rows)), values[column])
            if count * size >= _CODE_ROOM:
                distinct = pa.array(np.unique(named_code))
                held_code, named_code = _places(pa.array(held_code), distinct), _places(pa.array(named_code), distinct)
                count = len(distinct)
            # a held row with a value no named key holds, or whose columns so far hold no named key's together,
            # matches none: only the rest are looked up in the next column
            kept = (at_held >= 0) & (held_code >= 0)
            rows, held_code = rows[kept], held_code[kept] * size + at_held[kept]
            named_code = named_code * size + _places(named[column].cast(kinds[column]), values[column])
            count *= size
            if not len(rows):
                break
        if len(rows):
            hit = pc.is_in(pa.array(held_code), value_set=pa.array(named_code)).to_numpy(zero_copy_only=False)
            found = rows[hit]
    return found


def _places(values: pa.ChunkedArray | pa.Array, among: pa.Array) -> np.ndarray:
    """each value's place among ``among`` (a null's is a null's place there), -1 for a value not among them.

    :param values: the values
    :ptype values: pa.ChunkedArray | pa.Array
    :param among: distinct values, of ``values``' type
    :ptype among: pa.Array
    :return: the places
    :rtype: np.ndarray
    """
    placed = pc.fill_null(pc.index_in(values, value_set=among, skip_nulls=False), -1)
    places: np.ndarray = np.asarray(placed.to_numpy(), dtype=np.int64)
    return places


def rows_not_named(held: pa.Table, named: pa.Table, key: Sequence[str], *, instants: Collection[str] = ()) -> pa.Array:
    """the row numbers of ``held``'s rows whose key ``named`` does not hold: a left anti join's rows, by number.

    :param held: the rows looked in
    :ptype held: pa.Table
    :param named: the keys looked for (``key``'s columns, of ``held``'s types; other columns are not read)
    :ptype named: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param instants: as :func:`rows_named`
    :ptype instants: Collection[str]
    :return: the row numbers, ascending, as an int64 array (what ``Table.take`` takes)
    :rtype: pa.Array
    :raises pyarrow.ArrowInvalid: for a value of an instant column that is no instant Arrow reads
    """
    kept = np.ones(held.num_rows, dtype=bool)
    kept[rows_named(held, named, key, instants=instants)] = False
    return pa.array(np.flatnonzero(kept), pa.int64())


def distinct_keys(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    """each key ``rows`` holds once, in the order each first appears: ``group_by(key).aggregate([])``'s keys.

    :param rows: the rows
    :ptype rows: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: the keys (``key``'s columns)
    :rtype: pa.Table
    """
    keys = rows.select(list(key))
    if rows.num_rows:
        (codes,) = key_codes([rows], key)
        _, first = np.unique(codes, return_index=True)
        keys = keys.take(pa.array(np.sort(first)))
    return keys


def last_rows(rows: pa.Table, key: Sequence[str]) -> np.ndarray:
    """the row number of the last row of each key ``rows`` holds, ascending: the rows a batch of dict rows keeps when
    a later row of a key replaces an earlier one (``group_by(key).aggregate([(row, "max")])``'s rows).

    :param rows: the rows
    :ptype rows: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: the row numbers, ascending
    :rtype: np.ndarray
    """
    if not rows.num_rows:
        return np.empty(0, dtype=np.int64)
    (codes,) = key_codes([rows], key)
    # the first of each code in the rows reversed is the last of it in the rows
    _, first_reversed = np.unique(codes[::-1], return_index=True)
    kept: np.ndarray = np.sort(rows.num_rows - 1 - first_reversed).astype(np.int64, copy=False)
    return kept


def repeats_a_key(rows: pa.Table, key: Sequence[str]) -> bool:
    """whether two of ``rows`` hold the same key: a write's check that it names each key once, made on the key's codes
    (:func:`key_codes`), never a Python value a row. A null is a value of its own, two nulls the same key, as a Python
    set of the keys judged it.

    :param rows: the rows
    :ptype rows: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: whether a key repeats
    :rtype: bool
    """
    if rows.num_rows < 2:
        return False
    (codes,) = key_codes([rows], key)
    return bool(int(np.unique(codes).size) != int(rows.num_rows))


def distinct_rows(rows: pa.Table, columns: Sequence[str]) -> tuple[pa.Table, np.ndarray]:
    """each distinct combination of ``columns``' values ``rows`` hold, once, in the order each first appears, and each
    row's place among them: what a caller turns into Python once a distinct value (a write's scopes, say) and lays out
    a row at a time by place, never a Python value a row. A null is a value of its own (:func:`key_codes`).

    :param rows: the rows
    :ptype rows: pa.Table
    :param columns: the columns, at least one
    :ptype columns: Sequence[str]
    :return: the distinct combinations (``columns``' columns), and each row's place among them, a row's at its row
        number
    :rtype: tuple[pa.Table, np.ndarray]
    """
    selected = rows.select(list(columns))
    if not rows.num_rows:
        return selected, np.empty(0, dtype=np.int64)
    (codes,) = key_codes([rows], columns)
    _, first, inverse = np.unique(codes, return_index=True, return_inverse=True)
    # np.unique orders them by code: renumbered in the order each first appears
    order = np.argsort(first, kind="stable")
    rank = np.empty(order.size, dtype=np.int64)
    rank[order] = np.arange(order.size, dtype=np.int64)
    places: np.ndarray = rank[np.asarray(inverse).reshape(-1)]
    return selected.take(pa.array(first[order])), places


def greatest_rows(rows: pa.Table, key: Sequence[str], values: pa.Array | pa.ChunkedArray) -> np.ndarray:
    """the row numbers of the rows holding their key's greatest value, ties all: the rows of
    ``group_by(key).aggregate([(value, "max")])`` joined back on the key and kept where the value is the max.

    As Acero's ``max`` does, a null or NaN value is never the greatest (a key's greatest is its other values'), and
    a key holding none but them has no row. The values are compared as float64 (seconds, for the copy's runs): an
    integer past 2**53 may tie its neighbour.

    :param rows: the rows
    :ptype rows: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param values: a number a row, a row's at its row number
    :ptype values: pa.Array | pa.ChunkedArray
    :return: the row numbers, ascending
    :rtype: np.ndarray
    """
    if not rows.num_rows:
        return np.empty(0, dtype=np.int64)
    (codes,) = key_codes([rows], key)
    _, group = np.unique(codes, return_inverse=True)
    # a null as NaN: ``fmax`` passes over a NaN (Acero's ``max`` skips both), and NaN equals nothing
    numbers = np.asarray(pc.fill_null(pc.cast(values, pa.float64()), np.nan).to_numpy(zero_copy_only=False))
    greatest = np.full(int(group.max()) + 1, np.nan)
    np.fmax.at(greatest, group, numbers)
    found: np.ndarray = np.flatnonzero(numbers == greatest[group]).astype(np.int64, copy=False)
    return found


def _keys_whole(rows: pa.Table, key: Sequence[str]) -> np.ndarray:
    """whether each row's key holds no null (a join matches a null key to nothing)."""
    whole = np.ones(rows.num_rows, dtype=bool)
    for column in key:
        whole &= np.asarray(pc.is_valid(_one(rows[column])).to_numpy(zero_copy_only=False), dtype=bool)
    return whole


def greatest_at_keys(
    rows: pa.Table, values: pa.Array | pa.ChunkedArray, keys: pa.Table, key: Sequence[str]
) -> tuple[np.ndarray, np.ndarray]:
    """for each row of ``keys``, the greatest of ``values`` over the rows of ``rows`` holding its key: what
    ``rows.group_by(key).aggregate([(value, "max")])`` hash-joined onto ``keys`` gives, a row of ``keys`` at a time.

    As that join does, a key holding a null matches nothing; as Acero's ``max`` does, a null value is never the
    greatest, and a key whose values are all null is not found.

    :param rows: the rows looked in (``key``'s columns; other columns are not read)
    :ptype rows: pa.Table
    :param values: an integer a row of ``rows``, a row's at its row number
    :ptype values: pa.Array | pa.ChunkedArray
    :param keys: the keys looked for (``key``'s columns, of ``rows``' types)
    :ptype keys: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: each key's greatest value (int64; 0 where not found), and whether it was found
    :rtype: tuple[np.ndarray, np.ndarray]
    """
    greatest = np.zeros(keys.num_rows, dtype=np.int64)
    found = np.zeros(keys.num_rows, dtype=bool)
    if not keys.num_rows or not rows.num_rows:
        return greatest, found
    numbers = pc.cast(_one(values), pa.int64())
    usable = _keys_whole(rows, key) & np.asarray(pc.is_valid(numbers).to_numpy(zero_copy_only=False), dtype=bool)
    held, asked = key_codes([rows.select(list(key)), keys.select(list(key))], key)
    held = held[usable]
    if not len(held):
        return greatest, found
    distinct, group = np.unique(held, return_inverse=True)
    top = np.full(len(distinct), np.iinfo(np.int64).min, dtype=np.int64)
    np.maximum.at(top, group, np.asarray(pc.fill_null(numbers, 0).to_numpy(zero_copy_only=False))[usable])
    place = np.minimum(np.searchsorted(distinct, asked), len(distinct) - 1)
    found = _keys_whole(keys, key) & (distinct[place] == asked)
    greatest[found] = top[place[found]]
    return greatest, found


# -- an instant in a key, in one spelling --------------------------------------------------------------------------

#: ISO 8601's basic forms and Python's separators, rewritten in its extended form before an instant is read: each a
#: (pattern, replacement) for Arrow's ``replace_substring_regex`` (RE2), in order
_ISO_EXTENDED: Final = (
    # a basic date, 20261103, then nothing or no digit
    (r"^(\d{4})(\d{2})(\d{2})(\D.*|)$", r"\1-\2-\3\4"),
    # any one character between the date and the hour (``datetime.fromisoformat`` takes any)
    (r"^(\d{4}-\d{2}-\d{2})[^\d](\d)", r"\1T\2"),
    # a basic time, T235900 or T2359
    (r"^(\d{4}-\d{2}-\d{2}T)(\d{2})(\d{2})(\d{2})(.*)$", r"\1\2:\3:\4\5"),
    (r"^(\d{4}-\d{2}-\d{2}T)(\d{2})(\d{2})(\D.*|)$", r"\1\2:\3\4"),
    # a comma before the fraction, and a fraction past the microsecond (cut, as ``fromisoformat`` cuts it)
    (r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}),(\d)", r"\1.\2"),
    (r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6})\d+", r"\1"),
)

#: an instant's text in the extended form: its date, then its hour, minute, second and fraction, then its offset
_ISO_INSTANT: Final = (
    r"^(?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:T(?P<hour>\d{2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2})(?:\.(?P<fraction>\d{1,6}))?)?)?"
    r"(?P<zone>Z|[+-]\d{2}(?::?\d{2})?)?)?$"
)
_OFFSET: Final = r"^(?P<sign>[+-])(?P<hours>\d{2}):?(?P<minutes>\d{2})?$"

#: a text's date and wall clock to the second, as the general reading checks it is a real one
_STORED_NAIVE: Final = "%Y-%m-%dT%H:%M:%S"
_SECOND: Final = 1_000_000
#: a zoned instant's stored text, as RE2 reads it
_STORED_RE2: Final = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00$"


def _instant_texts(
    values: pa.ChunkedArray | pa.Array, *, separator: str = "T", suffix: str = ""
) -> pa.ChunkedArray | pa.Array:
    """timestamps spelled ``YYYY-MM-DD<separator>HH:MM:SS.ffffff<suffix>``, a zoned one as its UTC wall time, by a
    cast to text: the one spelling of an instant every writer of one takes; a null stays null.

    **Why a cast, not** ``pc.strftime``. Arrow's ``strftime`` resolves the time zone and locale on every call; in a
    worker forked by the fork server on macOS that took 4.5 ms a call where a spawned or inline one took 0.2 ms (Arrow
    25.0.1, M-series laptop, 2026-12-20; Linux 0.26-0.37 ms either way), so a 382-row delta file took 12 ms in a
    worker against 3 ms inline. The cast spells the same text (``%S`` carries the unit's fraction, six digits for
    microseconds) at near no cost anywhere.

    :param values: timestamps, naive (a UTC wall time) or zoned
    :ptype values: pa.ChunkedArray | pa.Array
    :param separator: what stands between the date and the time
    :ptype separator: str
    :param suffix: what follows the time (``"+00:00"`` for a stored instant)
    :ptype suffix: str
    :return: the texts
    :rtype: pa.ChunkedArray | pa.Array
    """
    zone = values.type.tz if pa.types.is_timestamp(values.type) else None
    micros = values.cast(pa.timestamp("us", tz="UTC")) if zone else values.cast(pa.timestamp("us"))
    wall = micros.cast(pa.timestamp("us")) if zone else micros
    texts: pa.ChunkedArray | pa.Array = pc.cast(wall, pa.string())
    if separator != " ":
        texts = pc.replace_substring(texts, " ", separator, max_replacements=1)
    if suffix:
        texts = pc.binary_join_element_wise(texts, pa.scalar(suffix), "")
    return texts


def _group(found: pa.Array, at: int) -> pa.Array:
    """a regex's group ``at`` of each value (``extract_regex``): its text, empty where it took no part, null where
    the value did not match."""
    group: pa.Array = pc.struct_field(found, [at])
    taken: pa.Array = pc.if_else(pc.is_valid(found), pc.fill_null(group, ""), pa.nulls(len(found), pa.string()))
    return taken


def _or(values: pa.Array, default: str) -> pa.Array:
    """a regex group's text, ``default`` where the group took no part."""
    found: pa.Array = pc.if_else(pc.equal(values, ""), default, values)
    return found


def stored_instants(values: pa.ChunkedArray | pa.Array) -> pa.Array:
    """a ``timestamptz`` column's instants as text in any ISO 8601 spelling, each as
    :func:`~threetears.core.collections.epoch_change.key_text` names it with ``instant``: in UTC to the microsecond
    (``2026-11-03T23:59:00.000000+00:00``), one with no offset read as UTC, and text that is no instant as it is. In
    Arrow's kernels alone, never a Python object a value.

    **Why one spelling for a naive text** (2026-12-14). It was spelled as its wall clock, as an L1 keeps a naive
    ``datetime`` (``cache.base.stored_instant_text``), while the writer's fold and its epoch records read a
    ``timestamptz`` with no offset as UTC (``key_text(..., instant=True)``). A row a warehouse export loaded
    (``2026-11-03T23:59:00``, zone-less) and the rail's row of the same key (``...Z``) were then two rows in a pod's
    copy, and a delete marker of an Arrow timestamp key (``2026-11-03 23:59:00.000000``) missed the rail's row. Every
    caller is a ``timestamptz`` column, its key's or not (:func:`instants_respelled`: the copy's ``instants``, a delta
    file's, a rebuild's pages).

    **Why** (moved from reports' ``follower_parts.stored_instants``). The rail answers a ``timestamptz`` as the hub's
    JSON writes it (``2026-11-03T23:59:00Z``) and a change record names a key's instant as ``key_text`` does: matched
    as text, a deleted row keyed by its instant was never found and stayed in the copy. Reports read a column holding
    any value without an offset value by value in Python (``stored_instant_text``); here every spelling it meets is
    read in Arrow: the extended and basic forms, any separator between date and time, a comma or a fraction past the
    microsecond (cut), an offset of ``Z``, ``+HH``, ``+HHMM`` or ``+HH:MM``. A text the form does not take (a week
    or ordinal date, an offset in seconds, ``24:00``, a date that is not one: Feb 30) is kept as it is: those are
    never an instant L3 or the rail writes.

    :param values: the column, as text (or any type cast to text)
    :ptype values: pa.ChunkedArray | pa.Array
    :return: the column, each instant in its stored spelling; a null stays null
    :rtype: pa.Array
    """
    column = values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values
    text: pa.Array = pc.cast(column, pa.string())
    if not len(text) or pc.all(pc.match_substring_regex(text, _STORED_RE2)).as_py() is not False:
        # each value spelled as stored already (a change record's key_text), or null: one pass, nothing rewritten
        return text
    try:
        # every value an instant with its offset (the rail's ``Z``): Arrow's own ISO parse, the cast the column takes
        # whole or not at all; 5x faster than the general reading below (200k values: 155 ms against 735 ms, Apple M4)
        zoned_only = zoned_instant_texts(text)
    except pa.ArrowInvalid, pa.ArrowNotImplementedError:
        pass  # NOSILENT: a value with no offset, or no instant: the general reading below takes each
    else:
        return zoned_only
    try:
        # every value an instant with no offset (a warehouse export's rows), read as UTC: Arrow's cast to a naive
        # instant takes the column whole or not at all, and takes no text with an offset; 4x faster than the general
        # reading below (200k values: 103 ms against 421 ms, Apple M4)
        naive_only = zoned_instant_texts(pc.cast(text, pa.timestamp("us")))
    except pa.ArrowInvalid, pa.ArrowNotImplementedError:
        pass  # NOSILENT: a value with an offset, or no instant: the general reading below takes each
    else:
        return naive_only
    # read as ``key_text`` reads it, past any space around it; a text that is no instant is kept as written
    extended = pc.utf8_trim_whitespace(text)
    for pattern, replacement in _ISO_EXTENDED:
        extended = pc.replace_substring_regex(extended, pattern=pattern, replacement=replacement)
    found = pc.extract_regex(extended, pattern=_ISO_INSTANT)
    date, hour, minute, second, fraction, zone = (_group(found, at) for at in range(6))
    hours = _or(hour, "00")
    base = pc.binary_join_element_wise(date, "T", hours, ":", _or(minute, "00"), ":", _or(second, "00"), "")
    wall = pc.strptime(base, format=_STORED_NAIVE, unit="us", error_is_null=True)
    # strptime carries an hour or a day past its range into the next (Feb 30 is Mar 2): such a text is no instant
    real = pc.equal(pc.utf8_slice_codeunits(_instant_texts(wall), 0, 19), base)
    micros = pc.cast(pc.utf8_slice_codeunits(pc.utf8_rpad(fraction, 6, "0"), 0, 6), pa.int64())
    offset = pc.extract_regex(pc.if_else(pc.equal(zone, "Z"), "+00:00", zone), pattern=_OFFSET)
    sign, off_hours, off_minutes = (_group(offset, at) for at in range(3))
    off_h = pc.cast(_or(off_hours, "00"), pa.int64())
    off_m = pc.cast(_or(off_minutes, "00"), pa.int64())
    shift = pc.multiply(pc.add(pc.multiply(off_h, 3600), pc.multiply(off_m, 60)), _SECOND)
    shift = pc.if_else(pc.equal(sign, "-"), pc.negate(shift), shift)
    at = pc.add(pc.cast(wall, pa.int64()), micros)
    zoned = pc.not_equal(zone, "")
    real = pc.and_kleene(real, pc.or_kleene(pc.invert(zoned), pc.and_kleene(pc.less(off_h, 24), pc.less(off_m, 60))))
    # a date alone takes no offset (``fromisoformat`` refuses "2026-11-03+00:00")
    real = pc.and_kleene(real, pc.or_kleene(pc.invert(zoned), pc.not_equal(hour, "")))
    # a text with no offset names UTC (its shift is none), spelled as a zoned one is
    utc = pc.cast(pc.subtract(at, pc.fill_null(shift, 0)), pa.timestamp("us", tz="UTC"))
    spelled = _instant_texts(utc, suffix="+00:00")
    stored: pa.Array = pc.if_else(pc.fill_null(real, False), spelled, text)
    return stored


def instants_respelled(rows: pa.Table, columns: Collection[str]) -> pa.Table:
    """``rows`` with each of ``columns`` it holds as text in the one spelling :func:`stored_instants` gives an instant
    (``2026-11-03T23:59:00.000000+00:00``), every other column as it is. A null stays null, the microsecond is kept, a
    column already in that spelling is read once and kept. Each instant is read as every comparer reads it
    (:func:`utc_micros`): one reading, so what is written equal is matched equal. In Arrow's kernels alone, where rows
    newly written are already being typed (a delta file's build, a copy's change, a rebuild's page): the cost is the
    rows', never a table's; rows read back from files already held are never passed here.

    **Why every ``timestamptz`` column, not only a key's** (owner's ruling, 2026-12-14). The copy keeps a
    ``timestamptz`` as text, and each path spelled it its own way: a warehouse export's rows with no zone, the rail and
    L3 ``...Z``, a key read through here ``...000000+00:00``. A column outside the key kept the spelling of whichever
    path wrote its row: one cut of a pod's copy held 3,408 rows of ``lsf_projections.data_time`` ending ``Z`` and
    110,078 with no zone, every pair the same instant, and a file and its copy differed by text alone.

    **A text that is no instant is refused** (``ValueError``), never kept as written, as is a fraction past the
    microsecond (never cut): L3 holds only instants in such a column, so one is a fault upstream that a reader would
    otherwise meet as a null or a failed cast.

    :param rows: the rows
    :ptype rows: pa.Table
    :param columns: the ``timestamptz`` columns held as text; one the rows lack, or holding no text, is left alone
    :ptype columns: Collection[str]
    :return: the rows, each such column in the one spelling
    :rtype: pa.Table
    :raises ValueError: for a non-null value that is no instant
    """
    for column in sorted(columns):
        if column not in rows.column_names:
            continue
        at = rows.column_names.index(column)
        field = rows.schema.field(at)
        if not (pa.types.is_string(field.type) or pa.types.is_large_string(field.type)):
            continue
        text = rows.column(at)
        if pc.all(pc.match_substring_regex(text, _STORED_RE2)).as_py() is not False:
            continue  # each value in the one spelling already, or null: one pass, nothing rewritten
        try:
            micros = utc_micros(text)
        except pa.ArrowInvalid as refused:
            raise ValueError(
                f"column {column!r}: a value of a timestamptz column is no instant: {refused}"
            ) from refused
        spelled = _instant_texts(pc.cast(micros, pa.timestamp("us", tz="UTC")), suffix="+00:00")
        rows = rows.set_column(at, field, spelled.cast(field.type))
    return rows


def held_spellings(written: pa.Table, held: pa.Table, columns: Collection[str]) -> pa.Table:
    """``written`` with each of ``columns`` taking ``held``'s text at a place where both name the same instant: the rows
    a change writes over held rows, each at its held row's place (as many rows, position by position), so a row whose
    instant did not change keeps the text it was held in. A column byte-equal already, or one either lacks, is left
    alone. Instants are compared as every comparer reads them (:func:`utc_micros`; a text that is none raises). In
    Arrow's kernels alone.

    **Why** (the same ruling): a held row an older path spelled (``2026-11-03T23:59:00``, no zone) written again as the
    same instant in the one spelling would differ by text alone, and the part's column would take a fresh token: a
    browser's file of that column fetched again, for no change. The one spelling reaches such a row when its instant
    changes, never by a rewrite of its text alone.

    :param written: the rows written, each at its held row's place
    :ptype written: pa.Table
    :param held: the held rows they replace, as many, in the same places
    :ptype held: pa.Table
    :param columns: the ``timestamptz`` columns held as text
    :ptype columns: Collection[str]
    :return: the written rows, those columns' unchanged instants in their held text
    :rtype: pa.Table
    :raises pyarrow.ArrowInvalid: for a text in either that is no instant
    """
    if written.num_rows != held.num_rows:
        return written
    for column in sorted(columns):
        if column not in written.column_names or column not in held.column_names:
            continue
        at = written.column_names.index(column)
        mine, theirs = written.column(at), held.column(column)
        if mine.type != theirs.type or mine.equals(theirs):
            continue
        same = pc.fill_null(pc.equal(utc_micros(mine), utc_micros(theirs)), False)
        if pc.any(same).as_py():
            kept = pc.if_else(same, theirs.combine_chunks(), mine.combine_chunks())
            written = written.set_column(at, written.schema.field(at), kept)
    return written


def zoned_instant_texts(values: pa.ChunkedArray | pa.Array) -> pa.ChunkedArray | pa.Array:
    """a column of zoned instants (any unit to the microsecond, any zone), or of ISO text each carrying its offset, as
    :func:`~threetears.core.cache.base.stored_instant` spells each: in UTC to the microsecond
    (``2026-11-03T21:45:00.000000+00:00``). In Arrow's kernels alone, never a Python object a value.

    :param values: the column
    :ptype values: pa.ChunkedArray | pa.Array
    :return: the column as text; a null stays null
    :rtype: pa.ChunkedArray | pa.Array
    :raises pyarrow.ArrowInvalid: for a value the cast to a microsecond instant refuses (text with no offset, a
        nanosecond fraction)
    """
    texts: pa.ChunkedArray | pa.Array = _instant_texts(pc.cast(values, pa.timestamp("us", tz="UTC")), suffix="+00:00")
    return texts


#: Arrow's text of a decimal below ``1E-6`` (or a zero past six places): its unscaled digits in exponent form
#: (``-1.5E-9``, ``0E-10``), the form :func:`decimal_texts` rewrites as plain digits
#: an instant as :func:`~threetears.core.arrow_keys.stored_instants` spells it: in UTC (one with no offset read so)
_SECONDS_ZONED_RE2: Final = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00$"


#: ISO text that names its offset; text that names none is the rail's UTC kept without its zone
_ZONED_TEXT: Final = r"(Z|[+-]\d\d(:?\d\d)?)$"


def utc_micros(values: pa.ChunkedArray | pa.Array) -> pa.ChunkedArray | pa.Array:
    """a ``timestamptz`` column's instants as the int64 microseconds since the epoch in UTC, whatever spells them: ISO
    text with ``Z``, with an offset, or with none (read as UTC), with or without a fraction; or a timestamp (a naive
    one's storage is its wall clock, which is the rail's UTC). Two values are one instant exactly when their numbers
    are equal: a sub-second apart stays apart. A null stays null. In Arrow's kernels, never a Python object a value.

    The one reading every comparer of instants takes: a full's fingerprint and the writer's drift sample
    (``volume_fulls``' ``instant`` kind), and every match told its instant columns (:func:`key_codes`,
    :func:`rows_named`, :func:`rows_not_named`).

    **Why** (cobalt dev 2026-12-14). A copy keeps a ``timestamptz`` column as text in the spelling of whichever path
    wrote the row: a warehouse export's rows with no zone, the rail's with ``Z``. Matched as text, one instant was two
    values, and the files check counted 3,408 rows of one state's ``lsf_projections`` (every row of 36 runs) as
    differing whose instants were equal to the microsecond.

    **Never a guess.** A text Arrow's ISO parse does not take (no instant, a fraction past the microsecond) raises,
    so a comparer never matches or passes over a value it could not read; unlike :func:`instant_seconds` (null) and
    :func:`stored_instants` (kept as written), which answer for reads that may meet such text.

    :param values: the column: text, a timestamp, or (an ``other`` column a fingerprint renders by its number) any
        type that casts to int64
    :ptype values: pa.ChunkedArray | pa.Array
    :return: the column as int64 microseconds; a null stays null
    :rtype: pa.ChunkedArray | pa.Array
    :raises pyarrow.ArrowInvalid: for a text that is no instant Arrow reads
    """
    held = values.type
    if pa.types.is_string(held) or pa.types.is_large_string(held):
        # Arrow's join of texts takes one text type: a large text column is read as text (its values are short)
        values = pc.cast(values, pa.string())
        zoned = pc.match_substring_regex(values, _ZONED_TEXT)
        values = pc.cast(
            pc.if_else(zoned, values, pc.binary_join_element_wise(values, "+00:00", "")),
            pa.timestamp("us", tz="UTC"),
        )
    elif pa.types.is_timestamp(held):
        # a naive timestamp's storage is its wall clock, which is the rail's UTC: the same integer
        values = pc.cast(values, pa.timestamp("us", tz=held.tz), safe=False)
    micros: pa.ChunkedArray | pa.Array = pc.cast(values, pa.int64())
    return micros


def _instants_coded(table: pa.Table, instants: Collection[str]) -> pa.Table:
    """``table`` with each of its columns ``instants`` names as :func:`utc_micros` reads it, every other column as
    it is: what a match of rows compares, so one instant in two spellings is one value. A column ``instants`` names
    that ``table`` does not hold is passed over (a caller names a table's instant columns, a match reads some).

    :param table: the rows
    :ptype table: pa.Table
    :param instants: the ``timestamptz`` columns
    :ptype instants: Collection[str]
    :return: the rows, those columns as int64 microseconds
    :rtype: pa.Table
    :raises pyarrow.ArrowInvalid: for a text that is no instant Arrow reads
    """
    coded = table
    for at, name in enumerate(table.column_names):
        if name in instants:
            coded = coded.set_column(at, pa.field(name, pa.int64()), utc_micros(table.column(at)))
    return coded


def instant_seconds(values: pa.ChunkedArray | pa.Array) -> pa.Array:
    """a column of instants as seconds since the epoch (float64): a timestamp (a naive one read as UTC), a number of
    seconds, or text in any ISO spelling (``arrow_keys.stored_instants``; one with no offset read as UTC, one that is
    no instant null). In Arrow's kernels, never a Python object a value."""
    column = values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values
    kind = column.type
    if pa.types.is_timestamp(kind):
        stamps = pc.cast(column, pa.timestamp("us", tz=kind.tz))
    elif pa.types.is_integer(kind) or pa.types.is_floating(kind) or pa.types.is_decimal(kind):
        numbers: pa.Array = pc.cast(column, pa.float64())
        return numbers
    else:
        text = stored_instants(column)
        zoned = pc.fill_null(pc.match_substring_regex(text, _SECONDS_ZONED_RE2), False)
        text = pc.if_else(zoned, text, pa.nulls(len(text), pa.string()))
        stamps = pc.cast(text, pa.timestamp("us", tz="UTC"))
    micros = pc.cast(pc.cast(stamps, pa.timestamp("us")), pa.int64())
    seconds: pa.Array = pc.divide(pc.cast(micros, pa.float64()), 1e6)
    return seconds


_DECIMAL_EXPONENT: Final = r"^(?P<sign>-?)(?P<lead>[0-9])(?:\.(?P<rest>[0-9]+))?E-[0-9]+$"


def decimal_texts(values: pa.ChunkedArray | pa.Array) -> pa.Array | None:
    """a column of decimals as their digits at the column's scale, exactly as ``format(Decimal, "f")`` spells each
    (``1.50`` at scale 2, ``0.0000000000`` for a zero at scale 10, ``-0.0000000015``). In Arrow's kernels alone, never a
    Python object a value; None for a column it cannot spell so (a negative scale: ``format`` writes its zeros).

    **Why** (3tears' copy, 2026-11-28). A copy's merge of a delta file typed each held ``NUMERIC`` as the rail's text
    value by value (100k values 1196 ms, Apple M4); Arrow's cast is 19 ms but spells a value below ``1E-6`` in exponent
    form (``1E-10``, as Python's ``str`` does), so those values alone are rewritten: their digits after ``0.``,
    zero-padded to the scale, which Arrow's text of them carries whole.

    :param values: the column, of a decimal type
    :ptype values: pa.ChunkedArray | pa.Array
    :return: the column as text, a null null; or None
    :rtype: pa.Array | None
    """
    column = values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values
    scale = column.type.scale
    if scale < 0:
        return None
    text: pa.Array = pc.cast(column, pa.string())
    exponent = pc.fill_null(pc.match_substring(text, "E"), False)
    if not pc.any(exponent).as_py():
        return text
    found = pc.extract_regex(text, pattern=_DECIMAL_EXPONENT)
    if not pc.all(pc.or_(pc.invert(exponent), pc.is_valid(found))).as_py():
        return None  # NOSILENT: a text not of the form Arrow writes; the caller spells the column value by value
    sign, lead, rest = (_group(found, at) for at in range(3))
    digits = pc.utf8_lpad(pc.binary_join_element_wise(lead, rest, ""), width=scale, padding="0")
    plain = pc.binary_join_element_wise(sign, "0.", digits, "")
    made: pa.Array = pc.if_else(exponent, plain, text)
    return made


#: the rewrites that spell a NUMERIC's text one way, in order (RE2, Arrow's ``replace_substring_regex``): a leading
#: ``+`` dropped, a fraction's trailing zeros and then a bare point dropped, the whole part's leading zeros dropped, a
#: fraction with no whole part given its ``0``, and a negative zero made zero
_NUMERIC_REWRITES: Final = (
    (r"^\+", ""),
    (r"^(-?[0-9]*\.[0-9]*?)0+$", r"\1"),
    (r"^(-?[0-9]*)\.$", r"\1"),
    (r"^(-?)0+([0-9])", r"\1\2"),
    # RE2 names a group by one digit: ``\10.`` is group 1, then ``0.``
    (r"^(-?)\.", r"\10."),
    (r"^-0$", "0"),
)


def _numeric_texts(values: pa.ChunkedArray | pa.Array) -> pa.Array:
    """a column of NUMERIC values as text, each in one spelling of its value (``1.50``, ``01.5`` and ``+1.5`` are all
    ``1.5``; ``-0.0`` is ``0``), so two texts of one value are equal. In Arrow's kernels alone, never a Python object a
    value.

    **Why.** The rail answers a ``NUMERIC`` as its digits at the column's scale (``1.50``), and a change record names a
    key as ``key_text`` spells the value it was given (``1.5``): matched as text, the key never found its row. The
    copy's read by key compared them in SQL cast to ``numeric`` (``FollowedTable.held_key``); a keyed lookup in
    Arrow's hash kernels (``collections.copy_queries``) compares them so spelled. A text in exponent form (``1E+2``)
    or one that is no number is kept as it is (trimmed): neither is a ``NUMERIC``'s text the rail or L3 writes.

    :param values: the column, as text (or any type cast to text)
    :ptype values: pa.ChunkedArray | pa.Array
    :return: the column, each value in its one spelling; a null stays null
    :rtype: pa.Array
    """
    column = values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values
    text: pa.Array = pc.utf8_trim_whitespace(pc.cast(column, pa.string()))
    for pattern, replacement in _NUMERIC_REWRITES:
        text = pc.replace_substring_regex(text, pattern=pattern, replacement=replacement)
    return text


#: the SQL types (``FollowedTable.key_cast``) of a key column held as text whose values have one spelling the copy keeps
#: (:func:`canonical_texts`): a ``NUMERIC``'s (and an integer's held as text) by :func:`_numeric_texts`, a UUID's lower
#: case. An instant's has its own (:func:`stored_instants`, the copy's ``instants``)
CANONICAL_CASTS: Final = frozenset({"numeric", "bigint", "uuid"})


def canonical_texts(values: pa.ChunkedArray | pa.Array, cast: str) -> pa.ChunkedArray | pa.Array:
    """a key column held as text in its type's one spelling: a ``NUMERIC``'s (or an integer's) by
    :func:`_numeric_texts` (``1.50`` is ``1.5``), a UUID's lower-cased; a column of any other type as it is. In Arrow's
    kernels alone, never a Python object a value.

    **Why** (3tears' copy, 2026-11-25). A lookup of the copy by key compared a NUMERIC or UUID held as text by value,
    respelling the held column across the whole part on every lookup. The copy now stores this spelling once, as each
    change is applied (``shared_copy.SharedCopyBackend``'s ``canonical``), and a lookup spells only its asked keys so.

    :param values: the column
    :ptype values: pa.ChunkedArray | pa.Array
    :param cast: the column's SQL type
    :ptype cast: str
    :return: the column in its one spelling; a null stays null
    :rtype: pa.ChunkedArray | pa.Array
    """
    if cast in ("numeric", "bigint"):
        return _numeric_texts(values)
    if cast == "uuid":
        lowered: pa.ChunkedArray | pa.Array = pc.utf8_lower(pc.cast(values, pa.string()))
        return lowered
    return values


def _compared(
    column: pa.ChunkedArray | pa.Array, cast: str | None, held: pa.DataType, *, asked: bool
) -> pa.ChunkedArray | pa.Array:
    """a key column as a lookup compares it: an asked key's or a held row's.

    A column held typed (an integer, a decimal, a boolean) is compared as it is held, the asked keys cast to its type
    (:func:`rows_named`, Arrow's cast). A column held as text whose type is not text is compared by value, as
    the copy's read by key compared it in SQL cast to the column's type (``FollowedTable.held_key``): the asked keys in
    the one spelling the copy stores (:func:`canonical_texts`: a NUMERIC's ``1.50`` is ``1.5``, a UUID lower-cased;
    an instant's :func:`stored_instants`), and the held column as it is, never respelled.

    **Why only the asked side** (2026-11-25). Respelled on both sides, every lookup rewrote the held column across the
    whole part it probed, a cost of the part's rows, not the keys'. The copy now stores that spelling once, as each
    change is applied (``collections.shared_copy.SharedCopyBackend``'s ``canonical`` and ``instants``), so a
    lookup's cost is its keys'. In Arrow's kernels alone, never a Python object a key.

    :param column: the column
    :ptype column: pa.ChunkedArray | pa.Array
    :param cast: the column's SQL type; None compares it as it is
    :ptype cast: str | None
    :param held: the copy's Arrow type of the column
    :ptype held: pa.DataType
    :param asked: whether the column is the asked keys' (else the copy's rows')
    :ptype asked: bool
    :return: the column as compared
    :rtype: pa.ChunkedArray | pa.Array
    """
    if not asked or cast is None or not (pa.types.is_string(held) or pa.types.is_large_string(held)):
        return column
    if cast in CANONICAL_CASTS:
        return canonical_texts(column, cast)
    if cast == "timestamptz":
        return stored_instants(column)
    return column


def rows_found(rows: pa.Table, keys: pa.Table, key: Sequence[str], casts: Mapping[str, str] = EMPTY) -> pa.Table:
    """the rows of ``rows`` whose key ``keys`` names, in their order in ``rows`` (Arrow's hash kernels, no Python
    object a key), each key column compared as :func:`_compared` compares it.

    :param rows: the rows looked in
    :ptype rows: pa.Table
    :param keys: the keys looked for
    :ptype keys: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param casts: each key column's SQL type, for a column held as text compared by value; others as they are
    :ptype casts: Mapping[str, str]
    :return: the rows found, as the copy holds them
    :rtype: pa.Table
    """
    held = rows.select(list(key))
    asked = keys.select(list(key))
    for at, column in enumerate(key):
        kind = held.schema.field(column).type
        held = held.set_column(at, column, _compared(held.column(column), casts.get(column), kind, asked=False))
        asked = asked.set_column(at, column, _compared(asked.column(column), casts.get(column), kind, asked=True))
    return rows.take(pa.array(rows_named(held, asked, key)))


def rows_found_by_hash(
    held: pa.Table, keys: pa.Table, key: Sequence[str], casts: Mapping[str, str] = EMPTY
) -> tuple[np.ndarray, np.ndarray]:
    """the rows of ``held`` whose key ``keys`` names, and which of ``keys`` it holds, by one hash of every row of its
    key columns (:func:`rows_named`), each key column compared as :func:`rows_found` compares it: the read of a part
    that does not say it is in its key's order (:data:`KEY_ORDER_MARK`), which :func:`rows_at_keys` refuses. Its cost
    is the part's rows, never the asked keys': a caller counts it as such.

    :param held: the part
    :ptype held: pa.Table
    :param keys: the asked keys (``key``'s columns; others are not read)
    :ptype keys: pa.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param casts: as :func:`rows_found`
    :ptype casts: Mapping[str, str]
    :return: the part's rows found, ascending (a key the part names twice, each of its rows); the asked keys it holds,
        by their row numbers among ``keys``, ascending
    :rtype: tuple[np.ndarray, np.ndarray]
    """
    on_held = held.select(list(key))
    asked = keys.select(list(key))
    typed = asked
    for at, column in enumerate(key):
        kind = held.schema.field(column).type
        compared = _compared(asked.column(column), casts.get(column), kind, asked=True)
        asked = asked.set_column(at, column, compared)
        # the asked keys in the part's own types, so the part's rows found are matched back to them as they are
        typed = typed.set_column(at, column, pc.cast(compared, _value_type(kind)))
    rows = rows_named(on_held, asked, key)
    found = rows_named(typed, on_held.take(pa.array(rows, pa.int64())), key) if len(rows) else np.empty(0, np.int64)
    return rows, found


# -- a true keyed read over a part in key order ----------------------------------------------------------------------

#: a part's schema metadata saying its rows are in strictly ascending order of its key, each key once, with no null in
#: it: the key's columns as JSON (``["state", "geo_id"]``). The bytes of ``collections.delta_files.ORDERED_METADATA``,
#: the volume's mark (a full's part, a delta file), held here too because this module sits below the collections
#: package (which imports it) and cannot import it back; ``test_keyed_parts`` holds the two equal. A copy's part
#: carries it when its writer found the rows so (``collections.shared_copy``), and :func:`rows_at_keys` searches only
#: a part that carries it
KEY_ORDER_MARK: Final = b"threetears.full.ordered"


class PartNotInKeyOrderError(ValueError):
    """a part that does not say it is in its key's order (:data:`KEY_ORDER_MARK`) asked to be searched by key: its
    rows may be in any order, so a binary search over them would miss rows it holds. Never sorted at read time: a
    part is put in key order where it is written, once."""


class NullKeyError(PicklesWhole, ValueError):
    """a part a copy was about to write holding a null in a key column: refused where it is written, never published.

    A part is in key order with one row a key, and says so (:data:`KEY_ORDER_MARK`), or a keyed read refuses it and
    the table's keys are unknown to every consumer of the copy. A null in a key is no place in that order and names no
    key a read can ask, so a copy holding one could never say its part is in order: it is a defect in the data or the
    table's schema (a key column the source lets be null), named here and fixed there, never published.

    :ivar table: the table (a locator's: ``__located__<table>``)
    :ivar column: the first key column holding a null
    :ivar part: the part being written
    :ivar rows: the rows holding a null in that column
    """

    def __init__(self, table: str, column: str, part: str, rows: int) -> None:
        super().__init__(
            f"{table}: {rows} rows of its part {part!r} hold a null in the key column {column!r}; a copy's part holds "
            "each key once in key order, and a null is no key, so the part is refused, never published. Fix the data "
            f"or declare {column!r} NOT NULL in the table's source"
        )
        self.table = table
        self.column = column
        self.part = part
        self.rows = rows


def states_key_order(schema: pa.Schema, key: Sequence[str]) -> bool:
    """whether a part's schema says its rows are in ``key``'s order, each key once (:data:`KEY_ORDER_MARK`): the one
    reading of the mark, for the keyed read (:func:`rows_at_keys`), the merge (:func:`merged_order`) and a copy's
    repair of a part written without it (``collections.shared_copy``).

    :param schema: the part's schema
    :ptype schema: pa.Schema
    :param key: the key's columns, in key order
    :ptype key: Sequence[str]
    :return: whether it says so, for that key
    :rtype: bool
    """
    said = (schema.metadata or {}).get(KEY_ORDER_MARK)
    if said is None:
        return False
    try:
        named = json.loads(said)
    except ValueError:
        # NOSILENT: a mark not in the shape written says nothing: the part is refused as unordered, to the caller
        return False
    return isinstance(named, list) and tuple(named) == tuple(key)


@dataclass(frozen=True, slots=True)
class KeysAt:
    """where each asked key is in a part (:func:`rows_at_keys`), and what finding them cost.

    :ivar at: each asked key's row number in the part, at the key's own row number; -1 for a key the part does not
        hold
    :ivar compared: the key values compared: one a key column, a probe, an asked key
    """

    at: np.ndarray
    compared: int

    @property
    def rows(self) -> np.ndarray:
        """the part's rows found, ascending, each once (an asked key named twice finds its row once).

        :return: the row numbers
        :rtype: np.ndarray
        """
        found: np.ndarray = np.unique(self.at[self.at >= 0])
        return found

    @property
    def absent(self) -> np.ndarray:
        """the asked keys the part does not hold, by their row number among the asked keys.

        :return: the asked keys' row numbers, ascending
        :rtype: np.ndarray
        """
        missing: np.ndarray = np.flatnonzero(self.at < 0)
        return missing


class _Column:
    """one held column, readable at a few row numbers across its chunks (a merged part is a chunk a part merged),
    never concatenated: each probe takes a value from the chunk holding it."""

    __slots__ = ("chunks", "starts")

    def __init__(self, column: pa.ChunkedArray | pa.Array) -> None:
        self.chunks: list[pa.Array] = list(column.chunks) if isinstance(column, pa.ChunkedArray) else [column]
        if not self.chunks:
            self.chunks = [pa.array([], column.type)]
        self.starts = np.cumsum([0, *(len(chunk) for chunk in self.chunks)])

    def at(self, rows: np.ndarray) -> pa.Array:
        """the values at ``rows`` (row numbers of the whole column), in that order; a dictionary's values decoded.

        :param rows: the row numbers
        :ptype rows: np.ndarray
        :return: the values
        :rtype: pa.Array
        """
        if len(self.chunks) == 1:
            values = self.chunks[0].take(pa.array(rows, pa.int64()))
        else:
            # one take a chunk holding any of them (a Python object a chunk, never a row), put back in asked order
            chunk_of = np.searchsorted(self.starts, rows, side="right") - 1
            pieces: list[pa.Array] = []
            order: list[np.ndarray] = []
            for chunk in np.unique(chunk_of):
                picked = np.flatnonzero(chunk_of == chunk)
                local = rows[picked] - self.starts[chunk]
                pieces.append(self.chunks[int(chunk)].take(pa.array(local, pa.int64())))
                order.append(picked)
            if pieces and pa.types.is_dictionary(pieces[0].type):
                pieces = [piece.dictionary_decode() for piece in pieces]
            joined = pa.concat_arrays(pieces) if pieces else pa.array([], _value_type(self.chunks[0].type))
            values = joined.take(pa.array(np.argsort(np.concatenate(order) if order else rows), pa.int64()))
        if pa.types.is_dictionary(values.type):
            values = values.dictionary_decode()
        return values


def _value_type(kind: pa.DataType) -> pa.DataType:
    """a column's values' type: a dictionary's value type, else its own."""
    return kind.value_type if pa.types.is_dictionary(kind) else kind


def _less(held: Sequence[pa.Array], asked: Sequence[pa.Array]) -> np.ndarray:
    """whether each held key is less than its asked key, lexicographically over the key's columns (the order the
    writer judged with ``delta_files.in_key_order``: Arrow's ``less`` a column, the last column first)."""
    before: pa.Array | None = None
    for this, other in zip(reversed(held), reversed(asked), strict=True):
        less = pc.less(this, other)
        before = less if before is None else pc.or_(less, pc.and_(pc.equal(this, other), before))
    assert before is not None  # noqa: S101 -- a key names at least one column
    found: np.ndarray = np.asarray(pc.fill_null(before, False).to_numpy(zero_copy_only=False), dtype=bool)
    return found


def _equal(held: Sequence[pa.Array], asked: Sequence[pa.Array]) -> np.ndarray:
    """whether each held key is its asked key, every column equal."""
    same = np.ones(len(held[0]), dtype=bool)
    for this, other in zip(held, asked, strict=True):
        same &= np.asarray(pc.fill_null(pc.equal(this, other), False).to_numpy(zero_copy_only=False), dtype=bool)
    return same


def rows_at_keys(held: pa.Table, keys: pa.Table, key: Sequence[str], casts: Mapping[str, str] = EMPTY) -> KeysAt:
    """where each of ``keys`` is in ``held``, a part in ``key``'s order, by binary search over its key columns: a
    true keyed read, its cost the asked keys', never the part's.

    **Why** (the reports browser's delta, 2026-12-02: a handful of moved keys looked up against a night-size copy).
    :func:`rows_named` and :func:`rows_found` hash every row of the part's key columns (``index_in``, ``is_in``), so
    5 keys over a 1M-row table cost 1M rows probed, ~19,600 narrowed to one state's part. A part in key order
    (:data:`KEY_ORDER_MARK`) finds a key in at most ``ceil(log2(rows + 1))`` probes, each comparing the probed row's
    key columns with the asked key's, then one probe more to see the key is the row's: at most
    ``asked * (ceil(log2(rows + 1)) + 1) * len(key)`` key values compared (:attr:`KeysAt.compared` counts them).
    Every asked key is searched together, a step at a time (Arrow's ``take`` of the probed rows and its compare
    kernels over the asked keys), so a step is a few kernel calls whatever the keys, and nothing a key or a row is a
    Python object.

    The order is the writer's word, never assumed: a part without the mark is refused (:class:`PartNotInKeyOrderError`),
    never sorted here. An asked key with a null in it matches no row (a part's key holds none).

    :param held: the part, its schema carrying :data:`KEY_ORDER_MARK` for ``key``
    :ptype held: pa.Table
    :param keys: the asked keys (``key``'s columns, of any type that casts to the part's; others are not read)
    :ptype keys: pa.Table
    :param key: the key's columns, in key order
    :ptype key: Sequence[str]
    :param casts: each key column's SQL type, for a column the copy holds as text compared by value (as
        :func:`rows_found` takes it): the asked keys spelled as the copy stores the column
    :ptype casts: Mapping[str, str]
    :return: each asked key's row, and the key values compared
    :rtype: KeysAt
    :raises PartNotInKeyOrderError: when ``held`` does not say it is in ``key``'s order
    :raises ValueError: for no key column
    """
    if not key:
        raise ValueError("a key names at least one column")
    if not states_key_order(held.schema, key):
        raise PartNotInKeyOrderError(
            f"a part searched by key {list(key)} does not say it is in that order ({KEY_ORDER_MARK.decode()}): its "
            "writer did not find it so, and a search over it would miss rows; it is never sorted at read time"
        )
    count = held.num_rows
    at = np.full(keys.num_rows, -1, dtype=np.int64)
    if not count or not keys.num_rows:
        return KeysAt(at, 0)
    columns = [_Column(held.column(column)) for column in key]
    asked: list[pa.Array] = []
    for column in key:
        kind = held.schema.field(column).type
        values = _compared(keys.column(column), casts.get(column), kind, asked=True)
        cast = pc.cast(values, _value_type(kind))
        asked.append(cast.combine_chunks() if isinstance(cast, pa.ChunkedArray) else cast)
    valid = np.ones(keys.num_rows, dtype=bool)
    for values in asked:
        if values.null_count:
            valid &= np.asarray(pc.is_valid(values).to_numpy(zero_copy_only=False), dtype=bool)
    searched = np.flatnonzero(valid)
    lo = np.zeros(len(searched), dtype=np.int64)
    hi = np.full(len(searched), count, dtype=np.int64)
    compared = 0
    # the lower bound of each asked key, every key a step at a time: the first row whose key is not less than it
    while True:
        open_ = np.flatnonzero(lo < hi)
        if not len(open_):
            break
        mid = (lo[open_] + hi[open_]) // 2
        wanted = pa.array(searched[open_], pa.int64())
        less = _less([column.at(mid) for column in columns], [values.take(wanted) for values in asked])
        compared += len(open_) * len(key)
        lo[open_] = np.where(less, mid + 1, lo[open_])
        hi[open_] = np.where(less, hi[open_], mid)
    inside = np.flatnonzero(lo < count)
    if len(inside):
        wanted = pa.array(searched[inside], pa.int64())
        same = _equal([column.at(lo[inside]) for column in columns], [values.take(wanted) for values in asked])
        compared += len(inside) * len(key)
        at[searched[inside[same]]] = lo[inside[same]]
    return KeysAt(at, compared)


def rows_taken(held: pa.Table, rows: np.ndarray, columns: Sequence[str] | None = None) -> pa.Table:
    """``held``'s rows at ``rows``, in that order, of ``columns`` alone: each column taken from the chunks holding
    the rows, never concatenated, and a column not named never touched (a part mapped from its file reads none of its
    pages).

    :param held: the rows
    :ptype held: pa.Table
    :param rows: the row numbers
    :ptype rows: np.ndarray
    :param columns: the columns, in the order answered; None for every column
    :ptype columns: Sequence[str] | None
    :return: the rows taken, one chunk a column, of ``held``'s fields
    :rtype: pa.Table
    """
    named = list(held.column_names if columns is None else columns)
    indices = np.asarray(rows, dtype=np.int64)
    fields = [held.schema.field(name) for name in named]
    # a dictionary column's values are compared decoded (``_Column.at``); taken, it is encoded again as its field
    arrays = [_Column(held.column(field.name)).at(indices).cast(field.type) for field in fields]
    return pa.Table.from_arrays(arrays, schema=pa.schema(fields))


# -- a keyed range read: every row of a group, by a leading slice of the key -----------------------------------------


class KeyPrefixError(ValueError):
    """a group asked by prefix that is not a leading slice of the key (no column, a column the key does not hold, a
    column past one not asked, so more columns than the key), or whose values do not cast to the held column's type:
    refused, never answered as matching nothing."""


#: the column of a table of key prefixes of several widths (:func:`prefix_table_schema`): how many of the key's leading
#: columns each prefix names. 0 is the empty prefix: every key of the table (a reset)
PREFIX_WIDTH: Final = "_3tears_prefix_width"
#: the column of a table of key prefixes (:func:`prefix_table_schema`) naming the scope each prefix was cleared in, for
#: a table keyed without its scope (its ``delta_scope`` column, typed as the table holds it): the writer's word, as a
#: delete marker carries its state (decision 27). Null where the writer named none (a reset's empty prefix, a recreated
#: file, a clear whose caller named no scope): the scope is unknown, never "no scope". Never a key column: a table's
#: prefixes split by width (:func:`prefix_widths`) leave it out
PREFIX_SCOPE: Final = "_3tears_prefix_scope"


def prefix_table_schema(key: Sequence[pa.Field], scope: pa.DataType | None = None) -> pa.Schema:
    """the declared schema of key prefixes of any width, one a row: each key column, in key order, typed as the table
    holds it and nullable, then :data:`PREFIX_WIDTH` (``int32``, never null), then, when ``scope`` is given,
    :data:`PREFIX_SCOPE` (that type, nullable). A prefix of width ``k`` holds the key's
    first ``k`` columns' values and a null in every column after them, so a value of a named column is never told
    from an unnamed one by a null: the width says it.

    **The scope** (2026-12-03, the owner's decision on a race cleared with nothing written back): a prefix of the key
    of a table keyed without its scope names no scope, so a reader filing clears by scope sent it to every cut. The
    writer names the scope it cleared the prefix in (``delete_prefixes(delta_scope=)``), the file carries it, and the
    reader files the clear into that one cut. One prefix cleared in two scopes is two rows, one a (prefix, scope).

    **Why** (a delta file's cleared prefixes, 2026-12-03): a file clears prefixes of several widths at once (a state's
    part, a run's markers, the empty prefix of a reset); answered as text dicts, every reader converted them itself.
    One typed table carries them all; :func:`prefix_widths` splits it by width into the form a range read
    (:func:`rows_at_prefixes`) and a file set's clear (``FileSetWriter.write_version(cleared=)``) take.

    :param key: the key's columns, in key order, each typed as the table holds it
    :ptype key: Sequence[pa.Field]
    :param scope: the scope column's type, for a table keyed without its scope; None for no :data:`PREFIX_SCOPE`
    :ptype scope: pa.DataType | None
    :return: the schema
    :rtype: pa.Schema
    """
    return pa.schema(
        [
            *(field.with_nullable(True) for field in key),
            pa.field(PREFIX_WIDTH, pa.int32(), nullable=False),
            *(() if scope is None else (pa.field(PREFIX_SCOPE, scope, nullable=True),)),
        ]
    )


def _prefix_key(prefixes: pa.Table) -> list[str]:
    """the key columns of a table of prefixes (:func:`prefix_table_schema`): every column but :data:`PREFIX_WIDTH` and
    :data:`PREFIX_SCOPE`."""
    return [column for column in prefixes.column_names if column not in (PREFIX_WIDTH, PREFIX_SCOPE)]


def prefix_widths(prefixes: pa.Table) -> tuple[pa.Table, ...]:
    """a table of key prefixes of several widths (:func:`prefix_table_schema`), one table a width, widths ascending:
    width ``k``'s prefixes in their order, of the key's first ``k`` columns alone (a filter by the width, then a select:
    no value respelled or cast; :data:`PREFIX_SCOPE` left out). Width 0, the empty prefix, is a table of no column holding its rows (every key of the
    table). A table without :data:`PREFIX_WIDTH` is one width already and is answered as it is. Arrow compute over the
    prefixes (a few a change), never a Python object a prefix.

    :param prefixes: the prefixes
    :ptype prefixes: pa.Table
    :return: each width's prefixes
    :rtype: tuple[pa.Table, ...]
    """
    if PREFIX_WIDTH not in prefixes.column_names:
        return (prefixes,)
    key = _prefix_key(prefixes)
    widths = prefixes.column(PREFIX_WIDTH)
    found: list[pa.Table] = []
    for width in sorted(pc.unique(widths).to_pylist()):
        rows = prefixes.filter(pc.equal(widths, pa.scalar(width, pa.int32())))
        found.append(rows.select(key[:width]))
    return tuple(found)


def _of_one_width(prefixes: pa.Table) -> pa.Table:
    """key prefixes as a range read takes them: a table without :data:`PREFIX_WIDTH` as it is; one with it (a table of
    :func:`prefix_table_schema`, one width's slice of a file's cleared prefixes) as its width's leading columns, a
    select. A width-tagged table of several widths, or of the empty prefix, names no one leading slice.

    :raises KeyPrefixError: for several widths, or the empty prefix
    """
    if PREFIX_WIDTH not in prefixes.column_names:
        return prefixes
    key = _prefix_key(prefixes)
    widths = pc.unique(prefixes.column(PREFIX_WIDTH)).to_pylist()
    if len(widths) > 1 or (widths and widths[0] < 1):
        raise KeyPrefixError(
            f"a range read asks prefixes of one width of at least one column, got widths {sorted(widths)}: split them "
            "with prefix_widths (the empty prefix is every row, never a range read)"
        )
    return prefixes.select(key[: widths[0] if widths else 1])


def checked_prefixes(
    prefixes: pa.Table, key: Sequence[str], schema: pa.Schema, casts: Mapping[str, str] = EMPTY
) -> pa.Table:
    """``prefixes`` as a range read compares them: their columns the key's first ``k`` in key order, each value spelled
    as the copy stores the column (:func:`_compared`) and cast to the held column's type (a dictionary's value type).

    **Why a prefix is a leading slice.** A part is in its whole key's order, so the rows sharing the values of the key's
    first ``k`` columns are one run of it, found by two binary searches; values for any other set of columns are spread
    through the part and could only be found by reading it all, which this read never does.

    :param prefixes: the asked prefixes, one a row: values for the key's first ``k`` columns (any column order), no
        other column; or one width's prefixes of :func:`prefix_table_schema` (its :data:`PREFIX_WIDTH` saying ``k``)
    :ptype prefixes: pa.Table
    :param key: the key's columns, in key order
    :ptype key: Sequence[str]
    :param schema: the held rows' schema (a part's, or the table's columns file's)
    :ptype schema: pa.Schema
    :param casts: each key column's SQL type, for a column held as text compared by value (as :func:`rows_found`
        takes it)
    :ptype casts: Mapping[str, str]
    :return: the prefixes as compared, of the key's first ``k`` columns in key order, a prefix at its asked row number
    :rtype: pa.Table
    :raises KeyPrefixError: for a prefix that is no leading slice of ``key``, or a value that does not cast
    """
    if not key:
        raise KeyPrefixError("a key names at least one column")
    prefixes = _of_one_width(prefixes)
    asked = list(prefixes.column_names)
    width = len(asked)
    if not width or width > len(key) or set(asked) != set(key[:width]):
        raise KeyPrefixError(
            f"a prefix names the key's first columns {list(key)} and no other: asked {asked} "
            f"({'more columns than the key' if width > len(key) else 'not a leading slice of it'})"
        )
    columns: list[pa.Array] = []
    for column in key[:width]:
        kind = _value_type(schema.field(column).type)
        values = _compared(prefixes.column(column), casts.get(column), schema.field(column).type, asked=True)
        try:
            cast = pc.cast(values, kind)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowTypeError) as refused:
            raise KeyPrefixError(
                f"a prefix's {column!r} of type {prefixes.schema.field(column).type} does not cast to the held {kind}: "
                f"{refused}"
            ) from refused
        columns.append(cast.combine_chunks() if isinstance(cast, pa.ChunkedArray) else cast)
    return pa.Table.from_arrays(columns, names=list(key[:width]))


@dataclass(frozen=True, slots=True)
class PrefixesAt:
    """where each asked prefix's group is in a part (:func:`rows_at_prefixes`): a run of rows, and what finding them
    cost.

    :ivar start: each asked prefix's first row in the part, at the prefix's row number
    :ivar stop: one past its last row; equal to ``start`` for a prefix the part holds no row of
    :ivar compared: the key values compared: one a prefix column, a probe, an asked prefix
    """

    start: np.ndarray
    stop: np.ndarray
    compared: int

    @property
    def absent(self) -> np.ndarray:
        """the asked prefixes the part holds no row of, by their row number among the asked prefixes.

        :return: the asked prefixes' row numbers, ascending
        :rtype: np.ndarray
        """
        missing: np.ndarray = np.flatnonzero(self.stop <= self.start)
        return missing

    @property
    def runs(self) -> np.ndarray:
        """the asked prefixes whose runs the answer holds, a run once (a prefix asked twice: its first asking), in the
        part's order (:func:`prefix_rows` takes them so).

        :return: the asked prefixes' row numbers
        :rtype: np.ndarray
        """
        held = np.flatnonzero(self.stop > self.start)
        # the groups of distinct prefixes are disjoint runs, so a run is named by its start alone; np.unique's first
        # index of a start is its first asking, and the starts come back ascending: the part's order
        _, first = np.unique(self.start[held], return_index=True)
        named: np.ndarray = held[first]
        return named

    @property
    def taken(self) -> int:
        """the rows the runs hold, each run once.

        :return: the row count
        :rtype: int
        """
        runs = self.runs
        return int((self.stop[runs] - self.start[runs]).sum())


def _bounds(
    columns: Sequence[_Column],
    asked: Sequence[pa.Array],
    wanted: np.ndarray,
    lo: np.ndarray,
    hi: np.ndarray,
    past: bool,
) -> tuple[np.ndarray, int]:
    """each wanted prefix's bound in its ``[lo, hi)``, by binary search, every prefix a step at a time: the first row
    whose prefix is not less than it (``past`` False), or the first greater than it (``past`` True).

    :return: the bounds, and the key values compared
    """
    width = len(columns)
    compared = 0
    while True:
        open_ = np.flatnonzero(lo < hi)
        if not len(open_):
            break
        mid = (lo[open_] + hi[open_]) // 2
        taken = pa.array(wanted[open_], pa.int64())
        probed = [column.at(mid) for column in columns]
        values = [column.take(taken) for column in asked]
        # a row stays left of the bound while it is before the prefix (lower) or not after it (upper)
        left = _less(probed, values) if not past else ~_less(values, probed)
        compared += len(open_) * width
        lo[open_] = np.where(left, mid + 1, lo[open_])
        hi[open_] = np.where(left, hi[open_], mid)
    return lo, compared


def rows_at_prefixes(
    held: pa.Table, prefixes: pa.Table, key: Sequence[str], casts: Mapping[str, str] = EMPTY
) -> PrefixesAt:
    """where each asked prefix's group is in ``held``, a part in ``key``'s order: every row whose key starts with the
    prefix's values (the key's first ``k`` columns, ``k`` from one to the whole key), a run of the part found by binary
    search at both ends, its cost the asked prefixes', never the part's.

    **Why** (a stage computing over groups of a night-size copy, 2026-12-02: every row of a group, a group the first
    column of a three-column key). Nothing answered it without reading a whole part or table, so consumers filtered
    whole views. A part in key order (:data:`KEY_ORDER_MARK`) holds a group's rows together; the first is found by a
    lower-bound search (``ceil(log2(rows + 1))`` probes at most), one probe more says the prefix is the row's, and the
    run's end by an upper-bound search over the rows after it (``ceil(log2(rows + 1))`` more at most), each probe
    comparing the ``k`` prefix columns: at most ``k * (2 * ceil(log2(rows + 1)) + 1)`` key values compared a prefix
    (:attr:`PrefixesAt.compared` counts them), and ``k * (ceil(log2(rows + 1)) + 1)`` for a prefix the part does not
    hold. Measured (2026-12-02): 5 prefixes of a three-column key's first column, 40 rows each, over a 1,000,000-row
    part, 186 values compared (the bound 205) and 200 rows taken. Every prefix is searched together, a step at a time,
    in Arrow's ``take`` and compare kernels: nothing a row or a prefix is a Python object.

    With ``k`` the whole key it agrees with :func:`rows_at_keys`: a key's run is its one row. The order is the writer's
    word, never assumed (:class:`PartNotInKeyOrderError`). A prefix with a null in it matches no row, as an asked key
    with one does (a part's key holds none).

    :param held: the part, its schema carrying :data:`KEY_ORDER_MARK` for ``key``
    :ptype held: pa.Table
    :param prefixes: the asked prefixes (:func:`checked_prefixes`: the key's first ``k`` columns, no other)
    :ptype prefixes: pa.Table
    :param key: the key's columns, in key order
    :ptype key: Sequence[str]
    :param casts: as :func:`rows_at_keys`
    :ptype casts: Mapping[str, str]
    :return: each asked prefix's run, and the key values compared
    :rtype: PrefixesAt
    :raises KeyPrefixError: for a prefix that is no leading slice of ``key``, or a value that does not cast
    :raises PartNotInKeyOrderError: when ``held`` does not say it is in ``key``'s order
    """
    asked_table = checked_prefixes(prefixes, key, held.schema, casts)
    if not states_key_order(held.schema, key):
        raise PartNotInKeyOrderError(
            f"a part searched by key prefix {list(key)} does not say it is in that order ({KEY_ORDER_MARK.decode()}): "
            "its writer did not find it so, and a search over it would miss rows; it is never sorted at read time"
        )
    count = held.num_rows
    start = np.zeros(prefixes.num_rows, dtype=np.int64)
    stop = np.zeros(prefixes.num_rows, dtype=np.int64)
    if not count or not prefixes.num_rows:
        return PrefixesAt(start, stop, 0)
    width = asked_table.num_columns
    # one chunk a column: checked_prefixes builds the table from one array a column
    asked = [column.chunk(0) for column in asked_table.columns]
    valid = np.ones(prefixes.num_rows, dtype=bool)
    for values in asked:
        if values.null_count:
            valid &= np.asarray(pc.is_valid(values).to_numpy(zero_copy_only=False), dtype=bool)
    searched = np.flatnonzero(valid)
    columns = [_Column(held.column(column)) for column in key[:width]]
    lo, compared = _bounds(
        columns, asked, searched, np.zeros(len(searched), dtype=np.int64), np.full(len(searched), count), past=False
    )
    inside = np.flatnonzero(lo < count)
    if len(inside):
        wanted = pa.array(searched[inside], pa.int64())
        same = _equal([column.at(lo[inside]) for column in columns], [values.take(wanted) for values in asked])
        compared += len(inside) * width
        hit = inside[same]
        # the run's end: the first row after its start whose prefix is past the asked one
        end, more = _bounds(
            columns, asked, searched[hit], lo[hit] + 1, np.full(len(hit), count, dtype=np.int64), past=True
        )
        compared += more
        start[searched[hit]] = lo[hit]
        stop[searched[hit]] = end
    return PrefixesAt(start, stop, compared)


def prefix_rows(held: pa.Table, found: PrefixesAt, columns: Sequence[str] | None = None) -> pa.Table:
    """``held``'s rows of each run :func:`rows_at_prefixes` found, a run once, in the part's order, of ``columns``
    alone: each run a zero-copy slice of the part (its pages the part's file's, never copied), the runs one after
    another as chunks. A Python object a run, never a row.

    :param held: the part searched
    :ptype held: pa.Table
    :param found: its runs
    :ptype found: PrefixesAt
    :param columns: the columns, in the order answered; None for every column
    :ptype columns: Sequence[str] | None
    :return: the runs' rows (:attr:`PrefixesAt.runs` names the prefix of each, in order), without the part's metadata
    :rtype: pa.Table
    """
    projected = held.select(list(held.column_names if columns is None else columns)).replace_schema_metadata(None)
    runs = found.runs
    if not len(runs):
        return projected.schema.empty_table()
    return pa.concat_tables(
        [projected.slice(int(found.start[at]), int(found.stop[at] - found.start[at])) for at in runs]
    )


# -- a k-way merge of parts each in key order ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MergedOrder:
    """the rows of several parts, each in key order, in key order together (:func:`merged_order`), and what finding
    the order cost.

    :ivar order: each merged row's row number among the parts taken one after another (the first part's rows, then
        the second's, ...), in key order
    :ivar compared: the key values compared: one a key column, a probe, a row searched for
    :ivar strict: whether each key is held once across the parts (the merge holds no key twice), so the merged rows
        are in ``key``'s strict order and may say so (:data:`KEY_ORDER_MARK`)
    """

    order: np.ndarray
    compared: int
    strict: bool


def _key_at(columns: Sequence[_Column], rows: np.ndarray) -> list[pa.Array]:
    """the key's values at ``rows`` (row numbers of the parts taken one after another)."""
    return [column.at(rows) for column in columns]


def _lower_bounds(
    held_at: Callable[[np.ndarray], list[pa.Array]], size: int, asked: Sequence[pa.Array], fan: int = 2
) -> tuple[np.ndarray, int]:
    """each asked key's lower bound among ``size`` held keys in key order (the first held key not less than it), the
    asked keys in key order too, and the key values compared.

    Found a level at a time: the asked keys at every ``fan ** level``-th place first, over all the held keys, then the
    keys between them, each searched only between the places of its two neighbours placed a level before (the asked
    keys ascend, so their places do). Measured (2026-12-02, ten interleaved runs of 40,000 rows, a two-column key):
    searched over the whole run, 21,088,426 values compared, more than a sort's ~14.9M; searched between neighbours, a
    few compares a key at equal sizes (``log2`` of the gap), and the asked keys times ``ceil(log2(size + 1))`` at most,
    one compare a key column a probe, whatever ``fan``.

    **The fan** is the levels' cost in steps against their cost in compares. A level is a few Arrow kernel calls a
    probe step, ``log2`` of its gaps steps, so ``fan`` 2 takes about ``log2(asked) * log2(gap)`` steps: 13,426 steps,
    0.57 s, for 100,000 keys placed in 51 parts of 19,608 (2026-12-02). ``fan`` 16 takes a quarter of the levels, each
    gap 16 neighbours wide: a few compares a key more, and the steps a few dozen a search.

    :param held_at: the held keys' values at row numbers ``0 .. size - 1``, a key column at a time
    :ptype held_at: Callable[[np.ndarray], list[pa.Array]]
    :param size: the held keys
    :ptype size: int
    :param asked: the asked keys' columns, in key order
    :ptype asked: Sequence[pa.Array]
    :param fan: how many times fewer keys each level places than the next
    :ptype fan: int
    :return: each asked key's lower bound, and the key values compared
    :rtype: tuple[np.ndarray, int]
    """
    count = len(asked[0])
    width = len(asked)
    compared = 0
    place = np.full(count, -1, dtype=np.int64)
    stride = 1
    while stride < count:
        stride *= fan
    while stride and count:
        at = np.arange(0, count, stride, dtype=np.int64)
        at = at[place[at] < 0]
        if len(at):
            # the neighbours placed a level before (every ``fan * stride``-th key) bound each; before the first and
            # past the last placed, the held keys' own ends bound it
            wider = stride * fan
            left = (at // wider) * wider
            right = left + wider
            lo = np.maximum(place[left], 0)
            hi = np.where(right < count, place[np.clip(right, None, count - 1)], size)
            while True:
                open_ = np.flatnonzero(lo < hi)
                if not len(open_):
                    break
                mid = (lo[open_] + hi[open_]) // 2
                taken = pa.array(at[open_], pa.int64())
                less = _less(held_at(mid), [values.take(taken) for values in asked])
                compared += len(open_) * width
                lo[open_] = np.where(less, mid + 1, lo[open_])
                hi[open_] = np.where(less, hi[open_], mid)
            place[at] = lo
        stride //= fan
    return place, compared


def _merged_pair(columns: Sequence[_Column], into: np.ndarray, rows: np.ndarray) -> tuple[np.ndarray, int, bool]:
    """two runs in key order (row numbers into ``columns``) as one, ``rows`` the shorter: each of its rows placed by
    binary search over ``into`` (the first row of ``into`` not less than it), every row searched together a step at a
    time. A run wholly after (or before) the other is placed by one compare of their ends.

    :return: the merged run, the key values compared, and whether no key of ``rows`` is in ``into``
    """
    size, count = len(into), len(rows)
    width = len(columns)
    if not count:
        return into, 0, True
    # ends first: tiers of a scope cut by run, merged in run order, are each wholly after the one before
    last_into, first_rows = _key_at(columns, into[-1:]), _key_at(columns, rows[:1])
    if bool(_less(last_into, first_rows)[0]):
        return np.concatenate([into, rows]), 2 * width, True
    last_rows_, first_into = _key_at(columns, rows[-1:]), _key_at(columns, into[:1])
    if bool(_less(last_rows_, first_into)[0]):
        return np.concatenate([rows, into]), 4 * width, True
    asked = _key_at(columns, rows)
    lo, searched = _lower_bounds(lambda at: _key_at(columns, into[at]), size, asked)
    compared = 4 * width + searched
    strict = True
    inside = np.flatnonzero(lo < size)
    if len(inside):
        taken = pa.array(inside, pa.int64())
        same = _equal(_key_at(columns, into[lo[inside]]), [values.take(taken) for values in asked])
        compared += len(inside) * width
        strict = not bool(same.any())
    merged = np.empty(size + count, dtype=np.int64)
    placed = lo + np.arange(count, dtype=np.int64)
    from_rows = np.zeros(size + count, dtype=bool)
    from_rows[placed] = True
    merged[placed] = rows
    merged[~from_rows] = into
    return merged, compared, strict


def merged_order(parts: Sequence[pa.Table], key: Sequence[str]) -> MergedOrder:
    """the order that merges ``parts``, each in ``key``'s order and saying so (:data:`KEY_ORDER_MARK`), into one in key
    order: a k-way merge, never a sort of their rows together.

    **Why** (2026-12-02): a copy's tier merge wrote its tiers one after another, in key order only when each tier's
    keys came wholly after the one before (a key leading with its run); any other key (the run after another column)
    left the merged part unmarked, and the next keyed read or apply over it was refused. Each part is already in key
    order, so the merge needs no sort: the two shortest runs are merged first (the order a Huffman tree takes), the
    shorter of each pair placed in the longer by binary search, each row searched only between the places of rows
    already placed around it (every ``2 ** level``-th row first), all a level's rows a step at a time in Arrow's compare
    kernels. Merging runs of ``a`` and ``b <= a`` rows compares about ``b * (log2(a / b + 1) + 2) * len(key)`` key
    values, never more than ``b * (ceil(log2(a + 1)) + 1) * len(key)``, plus four end compares that place a run
    wholly after or before the other in ``4 * len(key)``. Measured (2026-12-02, a two-column key): a 1,000,000-row
    tier and three of 1,000 interleaved through it, 81,650 values compared; ten interleaved tiers of 40,000,
    4,152,594 (a sort of their 400,000 rows compares about 14.9M). Python objects are one a part.

    :param parts: the parts, each in key order and saying so; their key columns of one type
    :ptype parts: Sequence[pa.Table]
    :param key: the key's columns, in key order
    :ptype key: Sequence[str]
    :return: the merged order, the key values compared, and whether each key is held once
    :rtype: MergedOrder
    :raises PartNotInKeyOrderError: when a part does not say it is in ``key``'s order
    :raises ValueError: for no key column
    """
    if not key:
        raise ValueError("a key names at least one column")
    for part in parts:
        if not states_key_order(part.schema, key):
            raise PartNotInKeyOrderError(
                f"a part merged by key {list(key)} does not say it is in that order ({KEY_ORDER_MARK.decode()}): a "
                "merge of parts in key order never sorts them"
            )
    columns = [
        _Column(
            pa.chunked_array(
                [chunk for part in parts for chunk in part.column(column).chunks], parts[0].schema.field(column).type
            )
            if parts
            else pa.array([], pa.null())
        )
        for column in key
    ]
    starts = np.cumsum([0, *(part.num_rows for part in parts)])
    stretches, compared = _ascending_stretches(columns, starts)
    # one run a stretch of parts whose keys ascend one after another, the two shortest merged first; Python objects
    # one a part
    runs = [
        (int(starts[last + 1] - starts[first]), at, np.arange(starts[first], starts[last + 1], dtype=np.int64))
        for at, (first, last) in enumerate(stretches)
    ]
    strict = True
    made = len(runs)
    while len(runs) > 1:
        runs.sort(key=_run_size)
        (_, _, shorter), (_, _, longer) = runs[0], runs[1]
        merged, cost, once = _merged_pair(columns, longer, shorter)
        compared += cost
        strict = strict and once
        runs = [(len(merged), made, merged), *runs[2:]]
        made += 1
    order = runs[0][2] if runs else np.zeros(0, dtype=np.int64)
    return MergedOrder(order, compared, strict)


def _ascending_stretches(columns: Sequence[_Column], starts: np.ndarray) -> tuple[list[tuple[int, int]], int]:
    """the parts (row ``starts[i]`` up to ``starts[i + 1]`` of ``columns``, each in key order) as stretches, in the order
    given, whose keys ascend one after another: each part's last key less than the next non-empty part's first, so a
    stretch's rows one after another are already in key order, each key once across its parts, and merge as one run.
    One compare a key column a boundary between two non-empty parts; an empty part is in no stretch.

    **Why** (2026-12-14, ``test_copy_start_newest_first_budget``, brooks-nas): the runs were merged two shortest first,
    so tiers of disjoint runs that were not neighbours were merged first and the tier between them was then searched
    row by row into the pair (a binary search a row, each probe a take of the key columns across the parts' chunks). A
    newest-first start back fills each state's older runs as tiers below the held ones, and its tier merges' groups are
    such neighbours: :func:`merged_order` took 40.4 s of the copy's 56.9 s of merge jobs over 108 merges (profiled),
    the start 19.9x its bare work against its 17x bound, where the merge before the merge by key (2026-12-02) streamed
    the tiers one after another. A group in run order is now one stretch, merged in ``len(parts) - 1`` compares a key
    column; parts whose keys interleave are merged as before.

    :param columns: the key's columns over the parts, one after another
    :ptype columns: Sequence[_Column]
    :param starts: each part's first row, then the rows of them all
    :ptype starts: np.ndarray
    :return: each stretch's first and last part, in the order given, and the key values compared
    :rtype: tuple[list[tuple[int, int]], int]
    """
    filled = [at for at in range(len(starts) - 1) if starts[at + 1] > starts[at]]
    if len(filled) < 2:
        return [(at, at) for at in filled], 0
    lasts = np.array([starts[at + 1] - 1 for at in filled[:-1]], dtype=np.int64)
    firsts = np.array([starts[at] for at in filled[1:]], dtype=np.int64)
    ascends = _less(_key_at(columns, lasts), _key_at(columns, firsts))
    stretches = [(filled[0], filled[0])]
    for at, after in zip(filled[1:], ascends.tolist(), strict=True):
        stretches[-1:] = [(stretches[-1][0], at)] if after else [stretches[-1], (at, at)]
    return stretches, (len(filled) - 1) * len(columns)


def _run_size(run: tuple[int, int, np.ndarray]) -> tuple[int, int]:
    """a run's rows, then its age: the shortest first, the older of two alike."""
    return run[0], run[1]


# -- a few keys placed in a part in key order, and a part rewritten by splicing them in ------------------------------

#: asked keys from which :func:`key_places` first finds the run of them within the held part's first and last keys
#: (two searches of the asked keys, ``2 * ceil(log2(asked + 1))`` compares a key column), so keys outside it are never
#: searched in the part: a batch wholly past or before the part costs the two searches alone. Below it a batch's own
#: search is a few dozen values and the two would add to the per-key bound :func:`rows_at_keys` holds
_ENDS_FROM: Final = 16

#: the fan :func:`key_places` searches by (:func:`_lower_bounds`): its steps a few dozen a search, where the merge's 2
#: took ~130 for 2,000 keys in a 19,608-row part
_FAN: Final = 16


@dataclass(frozen=True, slots=True)
class KeyPlaces:
    """where asked keys, in key order, fall in a part in key order (:func:`key_places`), and what finding them cost.

    :ivar places: each asked key's place, at its row number: the first held row whose key is not less than it (the
        part's row count for a key past every held one)
    :ivar held: whether the part holds each asked key, at its place
    :ivar compared: the key values compared: one a key column, a probe, plus one a key column a pair of adjacent asked
        keys proven ascending
    """

    places: np.ndarray
    held: np.ndarray
    compared: int


def _asked_in_order(
    keys: pa.Table, key: Sequence[str], schema: pa.Schema, *, proven: bool = False
) -> tuple[list[pa.Array], int]:
    """asked keys' columns cast to the held part's value types, proven ascending and each key once by comparing each
    key with the next (its compares, counted; none when ``proven`` before); refused for a null (no held key holds one)
    or keys out of order."""
    asked: list[pa.Array] = []
    for column in key:
        values = _one(pc.cast(keys.column(column), _value_type(schema.field(column).type)))
        if values.null_count:
            raise ValueError(f"asked keys hold a null in {column!r}: a part in key order holds none, so places none")
        asked.append(values)
    count = keys.num_rows
    compared = 0
    if count > 1 and not proven:
        ascending = _less([values.slice(0, count - 1) for values in asked], [values.slice(1) for values in asked])
        compared = (count - 1) * len(key)
        if not bool(ascending.all()):
            raise ValueError("asked keys are placed in key order, each once: sort them by the key and name each once")
    return asked, compared


def key_places(held: pa.Table, keys: pa.Table, key: Sequence[str], *, proven: bool = False) -> KeyPlaces:
    """each of ``keys`` (in ``key``'s order, each once) placed in ``held`` (a part in ``key``'s order, saying so): the
    first held row not less than it, and whether it is that row's key. The search :func:`merged_order` merges two
    runs by, so a batch costs what its size against the part's says, never the part's rows nor the batch's rows times
    the part's ``log2`` when the batch is large.

    **Why** (2026-12-02, a copy's apply of a change of ``c`` rows to a part of ``n``): the apply placed new keys by
    appending them and sorting the part (``n log n``), then passed over the part twice to prove its order, and found
    the change's keys by hashing the part. Placed by key, the shorter side's keys are each searched only between the
    places of its neighbours already found: about ``min(c, n) * (log2(max / min + 1) + 2)`` key values a key column,
    never more than ``min(c, n) * (ceil(log2(max(c, n) + 1)) + 1)``, plus the ``c - 1`` adjacent compares proving the
    asked keys ascend; from :data:`_ENDS_FROM` keys, two searches of the asked keys for the part's first and last key
    leave out the keys outside its range unsearched (a batch wholly past or before the part costs those two alone). 5
    keys in a 19,608-row part compare at most 5 * 16 a key column, as :func:`rows_at_keys`. Measured (2026-12-02, a
    copy's apply of 100,000 new locator values over 51 parts of 19,608): 322,313 values compared with the new values
    past every held one, 2,521,337 with them among the held ones, where a search of each value in each part compared
    81,465,830 (``fan`` 16, :func:`_lower_bounds`).

    :param held: the part, its schema carrying :data:`KEY_ORDER_MARK` for ``key``
    :ptype held: pa.Table
    :param keys: the asked keys (``key``'s columns, casting to the part's), in key order, each once, no null
    :ptype keys: pa.Table
    :param key: the key's columns, in key order
    :ptype key: Sequence[str]
    :param proven: the asked keys were proven ascending, each once, by an earlier call over them or a run of them (a
        batch searched in one part after another, each part's open keys a run of the batch): not compared again
    :ptype proven: bool
    :return: each asked key's place and whether the part holds it, and the key values compared
    :rtype: KeyPlaces
    :raises PartNotInKeyOrderError: when ``held`` does not say it is in ``key``'s order
    :raises ValueError: for no key column, an asked key with a null, or asked keys not ascending each once
    """
    if not key:
        raise ValueError("a key names at least one column")
    if not states_key_order(held.schema, key):
        raise PartNotInKeyOrderError(
            f"a part keys are placed in by {list(key)} does not say it is in that order ({KEY_ORDER_MARK.decode()})"
        )
    asked, compared = _asked_in_order(keys, key, held.schema, proven=proven)
    count, size, width = keys.num_rows, held.num_rows, len(key)
    places = np.zeros(count, dtype=np.int64)
    found = np.zeros(count, dtype=bool)
    if not count or not size:
        return KeyPlaces(places, found, compared)
    columns = [_Column(held.column(column)) for column in key]

    def held_at(rows: np.ndarray) -> list[pa.Array]:
        return [column.at(rows) for column in columns]

    first, last = 0, count
    if count >= _ENDS_FROM:
        # the asked keys within the part's first and last keys, found by two searches of the asked keys: those before
        # its first are placed at 0, those past its last at its end, none searched in it. A batch wholly past or
        # before the part costs these two searches alone; a part holding a narrow range of a wide batch (a state's
        # locator values, prefixed by its code) is searched for that range's keys alone
        ends = held_at(np.array([0, size - 1], dtype=np.int64))
        bounds, searched = _lower_bounds(
            lambda rows: [values.take(pa.array(rows, pa.int64())) for values in asked],
            count,
            [pa.concat_arrays([values[0:1], values[1:2]]) for values in ends],
        )
        compared += searched
        first, last = int(bounds[0]), int(bounds[1])
        if last < count:
            # the first asked key not less than the part's last: past it unless it is that key
            last += int(_equal([values[1:2] for values in ends], [values[last : last + 1] for values in asked])[0])
            compared += width
        places[last:] = size
        if last <= first:
            return KeyPlaces(places, found, compared)
    within = [values[first:last] for values in asked]
    inner, searched = _placed_among(held_at, size, within)
    compared += searched
    places[first:last] = inner.places
    found[first:last] = inner.held
    return KeyPlaces(places, found, compared + inner.compared)


def _one(values: pa.ChunkedArray | pa.Array) -> pa.Array:
    """a column as one array."""
    return values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values


def _placed_among(
    held_at: Callable[[np.ndarray], list[pa.Array]], size: int, asked: Sequence[pa.Array]
) -> tuple[KeyPlaces, int]:
    """asked keys (in key order, each once) placed among ``size`` held keys in key order: the shorter side's keys
    searched in the longer (:func:`_lower_bounds` at :data:`_FAN`), then each key's equality at its place; the
    search's compares, and the equality's in the answer's own count."""
    count, width = len(asked[0]), len(asked)
    found = np.zeros(count, dtype=bool)

    def asked_at(rows: np.ndarray) -> list[pa.Array]:
        taken = pa.array(rows, pa.int64())
        return [values.take(taken) for values in asked]

    if not count:
        return KeyPlaces(np.zeros(0, dtype=np.int64), found, 0), 0
    if count <= size:
        places, searched = _lower_bounds(held_at, size, asked, _FAN)
        inside = np.flatnonzero(places < size)
        if len(inside):
            found[inside] = _equal(held_at(places[inside]), asked_at(inside))
        return KeyPlaces(places, found, len(inside) * width), searched
    # more asked keys than held rows: each held row placed among the asked keys, and each asked key's place read off
    # them (the held rows less than it: those placed before it, and the one placed at it unless it is its key)
    every = held_at(np.arange(size, dtype=np.int64))
    at, searched = _lower_bounds(asked_at, count, every, _FAN)
    inside = np.flatnonzero(at < count)
    same = np.zeros(size, dtype=bool)
    if len(inside):
        same[inside] = _equal(asked_at(at[inside]), [values.take(pa.array(inside, pa.int64())) for values in every])
    found[at[same]] = True
    places = np.searchsorted(at, np.arange(count, dtype=np.int64), side="right") - found.astype(np.int64)
    return KeyPlaces(places, found, len(inside) * width), searched


@dataclass(frozen=True, slots=True)
class SplicedOrder:
    """a part in key order with a few rows written into it and a few dropped (:func:`spliced_order`), as an order.

    :ivar order: each row's row number among the held part's rows then the written rows (the written rows numbered
        from the part's row count), in key order: the rows the rewritten part holds
    :ivar replaced: each written row's held row of the same key, which it replaces; -1 for a key the part did not hold
    :ivar dropped: the held rows the rewritten part leaves out, ascending: those asked dropped and those replaced
    :ivar compared: the key values compared: placing the written rows (:attr:`KeyPlaces.compared`) and each written
        row against its two neighbours in the rewritten part
    """

    order: np.ndarray
    replaced: np.ndarray
    dropped: np.ndarray
    compared: int


def spliced_order(held: pa.Table, written: pa.Table, dropped: np.ndarray, key: Sequence[str]) -> SplicedOrder:
    """the order of a part in key order rewritten by a change: the held rows but ``dropped`` and those whose key a
    written row holds, and the written rows, in key order. Each written row is placed by key (:func:`key_places`) and
    spliced in at its place, so the part is in key order by construction, each key once: the held rows kept are in
    their order, a written row lies after every held key less than it and before every one not less (its own,
    replaced, dropped), and the written rows ascend. Each written row is then compared with its two neighbours in the
    rewritten part, ``2 * written`` comparisons, so a held part whose mark lied is refused rather than marked again.
    No held key is compared but those the search probes and the neighbours.

    **Why** (2026-12-02, a 5-key change to a located copy of 1,000,000 rows in 51 parts): the rewritten part was
    proven in key order by two passes over every row written (``in_key_order``, about 157,000 key values for 5 keys,
    2.2M for 100,000 new keys), and a part a new key landed in was sorted whole. The gather of :attr:`order` still
    copies the part's rows once: a part is a file, one record batch, written whole.

    :param held: the part, its schema carrying :data:`KEY_ORDER_MARK` for ``key``
    :ptype held: pa.Table
    :param written: the rows written to it (``key``'s columns and any others), in key order, each key once
    :ptype written: pa.Table
    :param dropped: held row numbers to leave out (a deleted key's, a key moved to another part), any order
    :ptype dropped: np.ndarray
    :param key: the key's columns, in key order
    :ptype key: Sequence[str]
    :return: the rewritten part's order, each written row's replaced row, the rows dropped, the values compared
    :rtype: SplicedOrder
    :raises PartNotInKeyOrderError: when ``held`` does not say it is in key order, or a neighbour shows it is not
    :raises ValueError: for written rows with a null key or not ascending, each key once
    """
    size, count, width = held.num_rows, written.num_rows, len(key)
    found = key_places(held, written, key)
    replaced = np.where(found.held, found.places, -1)
    gone = np.unique(np.concatenate([np.asarray(dropped, dtype=np.int64), replaced[replaced >= 0]]))
    total = size - len(gone) + count
    # a written row's place among the rows kept (the held rows before its place, but those left out), then the
    # written rows before it
    at = found.places - np.searchsorted(gone, found.places, side="left") + np.arange(count, dtype=np.int64)
    order = np.empty(total, dtype=np.int64)
    ours = np.zeros(total, dtype=bool)
    ours[at] = True
    order[at] = size + np.arange(count, dtype=np.int64)
    kept = np.ones(size, dtype=bool)
    kept[gone] = False
    order[~ours] = np.flatnonzero(kept)
    compared = found.compared
    if count:
        joined = [
            _Column(
                pa.chunked_array(
                    [*held.column(column).chunks, *written.column(column).cast(held.schema.field(column).type).chunks],
                    held.schema.field(column).type,
                )
            )
            for column in key
        ]
        mine = [column.at(order[at]) for column in joined]
        left, right = at[at > 0], at[at < total - 1]
        fine = bool(
            _less([column.at(order[left - 1]) for column in joined], [v.filter(pa.array(at > 0)) for v in mine]).all()
        )
        fine = fine and bool(
            _less(
                [v.filter(pa.array(at < total - 1)) for v in mine], [column.at(order[right + 1]) for column in joined]
            ).all()
        )
        compared += (len(left) + len(right)) * width
        if not fine:
            raise PartNotInKeyOrderError(
                f"a part said to be in key order {list(key)} is not: a written row is out of order beside a held one"
            )
    return SplicedOrder(order, replaced, gone, compared)
