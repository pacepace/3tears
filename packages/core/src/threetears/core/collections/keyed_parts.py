"""A copied table's rows of a few asked keys, read from the parts that hold them alone, each searched by key.

**Why** (the reports browser's delta, 2026-12-02). A data change moves a handful of keys, and the pages they show must
look them up in a night-size copy. :meth:`~threetears.core.collections.copy_queries.CopyQueries.lookup` hashes every
row of every part (``arrow_keys.rows_found``): 5 keys at 1M rows read 1M. The copy's apply by key
(``arrow_keys.rows_named``) hashes every row of the part a key lands in: ~19,600 rows of one state's part for 5 keys.
Here each key's part is named from the key itself (``copy_parts.parts_of_keys``; a per-run table's tier by the key's
run, ``copy_parts.tier_of``; a packed scope's pack by the packs index), only those parts are mapped, and each is
searched by binary search over its key columns (``arrow_keys.rows_at_keys``): the work is the asked keys', about
``log2`` of a part's rows a key, and a column not asked for is never touched.

**The order is the writer's word.** A part is searched only when its schema says it is in its key's order
(``arrow_keys.KEY_ORDER_MARK``): the copy's writers set it where they find the rows so (``shared_copy``'s part
writes and merges), and a part without it is refused (``arrow_keys.PartNotInKeyOrderError``), never sorted here.

**Blocking and CPU**: run it in a worker process (``shared_copy.keyed_rows_job``), never on an event loop or a
thread. Rows and keys are Arrow throughout; Python objects here are one a part, never one a key or a row.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from threetears.core.arrow_keys import rows_at_keys, rows_taken
from threetears.core.collections.copy_parts import Locator, PartRule, parts_of_keys, tier_of
from threetears.core.frozen_state import EMPTY

__all__ = ["KeyedCounts", "KeyedRows", "keyed_rows"]


@dataclass(frozen=True, slots=True)
class KeyedCounts:
    """what a keyed read cost, counted (never timed).

    :ivar parts_mapped: the part files mapped: the asked keys' parts, no other
    :ivar compared: the key values compared (``arrow_keys.KeysAt.compared``, over every part searched)
    :ivar taken: the rows taken
    """

    parts_mapped: int
    compared: int
    taken: int


@dataclass(frozen=True, slots=True)
class KeyedRows:
    """a keyed read's answer (:func:`keyed_rows`).

    :ivar rows: the rows found, of the columns asked, a part's rows in its key order, parts in name order
    :ivar absent: the asked keys no part holds (the key's columns, as asked)
    :ivar counts: what the read cost
    """

    rows: pa.Table
    absent: pa.Table
    counts: KeyedCounts


def _mapped(path: Path) -> pa.Table:
    """a part's file, mapped read-only: its columns are the file's pages, none read until touched."""
    with pa.memory_map(str(path), "r") as source:
        return ipc.open_file(source).read_all()


def _picked(names: pa.Array, name: str) -> np.ndarray:
    """the asked keys' row numbers whose part is ``name``."""
    same = pc.fill_null(pc.equal(names, pa.scalar(name, pa.string())), False)
    return np.flatnonzero(np.asarray(same.to_numpy(zero_copy_only=False), dtype=bool))


def _tiers(parts: Mapping[str, Path]) -> dict[str, tuple[np.ndarray, np.ndarray, list[str]]]:
    """each scope's held tiers (``copy_parts.tier_of``): their first runs, last runs and names, by first run. A Python
    object a part."""
    found: dict[str, list[tuple[int, int, str]]] = {}
    for part in parts:
        tier = tier_of(part)
        if tier is not None:
            found.setdefault(tier[0], []).append((tier[2], tier[3], part))
    by_scope: dict[str, tuple[np.ndarray, np.ndarray, list[str]]] = {}
    for scope, tiers in found.items():
        tiers.sort()
        by_scope[scope] = (
            np.array([first for first, _, _ in tiers], dtype=np.int64),
            np.array([last for _, last, _ in tiers], dtype=np.int64),
            [name for _, _, name in tiers],
        )
    return by_scope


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
    locator: Locator | None = None,
    packs: pa.Table | None = None,
    casts: Mapping[str, str] = EMPTY,
) -> KeyedRows:
    """the rows of a copied table whose key ``keys`` names, read from the parts holding those keys alone, each
    searched by key (``arrow_keys.rows_at_keys``) and only the found rows taken, of ``columns`` alone.

    Each key's part is its scope's (``copy_parts.parts_of_keys``; through ``locator`` for a table keyed without its
    scope column), its pack's for a packed scope (``packs``), or for a per-run table cut in tiers the tier whose runs
    hold the key's run (``copy_parts.tier_of``). A key whose part the table does not hold, or whose run no tier
    holds, or with a null in it, is absent, its part never mapped. An asked key named twice finds its row once.

    :param parts: the table's parts: part name -> its file (``shared_arrow.TableParts.parts``' paths); hold the
        version while they are read
    :ptype parts: Mapping[str, Path]
    :param rule: the table's rule (its key, scope column, locator, run column)
    :ptype rule: PartRule
    :param keys: the asked keys (every key column; others are not read)
    :ptype keys: pa.Table
    :param schema: the table's columns (its columns file's schema): the answer's when no part is read
    :ptype schema: pa.Schema
    :param columns: the columns answered, in order; None for every column of ``schema``
    :ptype columns: Sequence[str] | None
    :param locator: the table's locator, for a table keyed without its scope column
    :ptype locator: Locator | None
    :param packs: the table's packs index (each packed scope's part name, then its pack); None for none
    :ptype packs: pa.Table | None
    :param casts: each key column's SQL type, for a column held as text compared by value (as
        ``arrow_keys.rows_found`` takes it)
    :ptype casts: Mapping[str, str]
    :return: the rows, the absent keys, and what the read cost
    :rtype: KeyedRows
    :raises KeyError: for a key column ``keys`` lacks, or a column asked that the table does not hold
    :raises arrow_keys.PartNotInKeyOrderError: for a part asked that does not say it is in key order
    :raises ValueError: for a table keyed without its scope column and no locator
    """
    key = list(rule.key)
    missing = sorted(set(key) - set(keys.column_names))
    if missing:
        raise KeyError(f"{rule.table}: the asked keys lack key columns {missing}")
    answered = list(schema.names if columns is None else columns)
    stray = sorted(set(answered) - set(schema.names))
    if stray:
        raise KeyError(f"{rule.table}: asked for columns it does not hold: {stray}")
    asked = keys.select(key)
    at = np.full(asked.num_rows, -1, dtype=np.int64)
    valid = np.ones(asked.num_rows, dtype=bool)
    for column in key:
        values = asked.column(column)
        if values.null_count:
            valid &= np.asarray(pc.is_valid(values).to_numpy(zero_copy_only=False), dtype=bool)
    # a key with a null names no part (a part's key holds none): absent, and kept out of the part's naming
    searched = np.flatnonzero(valid)
    named = asked if len(searched) == asked.num_rows else asked.take(pa.array(searched, pa.int64()))
    names = parts_of_keys(rule, named, locator)
    names = _routed(names.combine_chunks() if isinstance(names, pa.ChunkedArray) else names, packs)
    tiers = _tiers(parts) if rule.run_column is not None else {}
    wanted: dict[str, np.ndarray] = {}
    for name in pc.unique(names.drop_null()).to_pylist():
        picked = _picked(names, str(name))
        if name in parts:
            wanted[str(name)] = searched[picked]
            continue
        held = tiers.get(str(name))
        if held is None or rule.run_column is None:
            continue
        firsts, lasts, tier_names = held
        runs = np.asarray(
            pc.cast(named.column(rule.run_column).take(pa.array(picked, pa.int64())), pa.int64()).to_numpy(
                zero_copy_only=False
            ),
            dtype=np.int64,
        )
        tier = np.searchsorted(firsts, runs, side="right") - 1
        inside = (tier >= 0) & (runs <= lasts[np.clip(tier, 0, None)])
        for index in np.unique(tier[inside]):
            wanted[tier_names[int(index)]] = searched[picked[inside & (tier == index)]]
    found: list[pa.Table] = []
    compared = 0
    for part in sorted(wanted):
        rows = wanted[part]
        held_rows = _mapped(parts[part])
        hit = rows_at_keys(held_rows, asked.take(pa.array(rows, pa.int64())), key, casts)
        compared += hit.compared
        at[rows] = hit.at
        if len(hit.rows):
            found.append(rows_taken(held_rows, hit.rows, answered))
    projected = pa.schema([schema.field(column) for column in answered])
    taken = pa.concat_tables([table.cast(projected) for table in found]) if found else projected.empty_table()
    absent = asked.take(pa.array(np.flatnonzero(at < 0), pa.int64()))
    return KeyedRows(taken, absent, KeyedCounts(len(wanted), compared, taken.num_rows))
