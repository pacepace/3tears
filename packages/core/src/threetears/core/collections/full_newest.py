"""A per-run state's newest index: for each group its newest runs, their time, and how many runs it holds, renewed
from a change, never from the state's rows (``docs/design-pod-delta-files.md``, decision 59; the build plan
``build-plan-full-is-previous-plus-added.md``, section D, "Newest flags").

**Why.** A full's pieces are each flagged when they hold some group's newest row, so a copy's start loads those
first and serves before its back fill (``volume_fulls.FullPiece.newest``). Today the flags come from
``copy_parts.newest_runs`` over the whole state, at every fold (``volume_fulls._cut_pieces``). Once a fold writes only
the pieces a change touches, it no longer holds the whole state, so the flags come from this index instead: one
Arrow table a state, written beside its pieces, built from the state's rows once (a cold start, or the state's first
fold after the upgrade) and renewed from each change after that.

**The same meaning as** ``copy_parts.newest_runs``. A group is a key without its run column, with the table's
``newest_by`` columns (each value of them keeps its own newest run). Its newest rows are its rows of the latest time
(``instant_seconds`` of the run's time column, a null time below every other, ``volume_fulls._cut_pieces``' reading),
ties all newest. A key names one row, so a group holds one row a run: its held rows are its held runs. One difference,
on the safe side: a NaN time (never seen: the time columns are instants) counts as a null, so it may tie a null and be
flagged where ``newest_runs`` would not; a flag too many costs a start a piece early, never a group served without
its newest.

**Renewed from the change** (:func:`renew_newest`). Rows added take the max with the group's newest; rows removed
(deleted, dropped by the keep rule, or replaced) take one off the group's count, and leave its newest when they were
it. A group whose newest rows were all removed, that still holds runs besides the ones the change added, and whose
added rows are older than the newest it lost, needs a look: its newest is somewhere in the state's other rows. Only
those groups are read, only their keys, from the state's pieces newest first (by each piece's newest time), stopping
as soon as no piece left can hold a time as new as the one found. The reading is the caller's (a reader callable:
the fold reads its side pieces); this module only says which pieces and which groups.

**Why a count.** It tells a group emptied by the change (its count 0: it leaves the index, nothing read) from one that
still holds older runs (it needs the look). Without it every deleted newest would read the state's pieces.

**The flags only gain** (:func:`newest_flags`). A piece the fold leaves untouched keeps its manifest entry; its flag
may move from false to true, never back. A piece rewritten gets its flag fresh. The flagged set is therefore always
a superset of the truth: a start never serves a group before its newest row is in, at the cost, at worst, of a piece
loaded early.

**Arrow end to end.** Groups are matched by their key codes (``threetears.core.arrow_keys``: Arrow's hash kernels,
never Acero), maxima and counts are NumPy over the codes. Python objects here are one a call or one a piece read,
never one a row or a group. The renewal costs the change: the index is probed once for the change's groups
(``rows_named``) and only those groups' index rows are worked on; the rest are carried over as they are.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from threetears.core.arrow_keys import instant_seconds, key_codes, rows_named, rows_not_named

__all__ = [
    "INDEX_AT",
    "INDEX_HELD",
    "PIECES_SCHEMA",
    "NewestReader",
    "NewestRenewal",
    "newest_flags",
    "newest_group",
    "newest_index",
    "renew_newest",
]

#: the index's column holding each newest row's time, in seconds (a null time as -inf)
INDEX_AT: Final = "_newest_at"

#: the index's column holding its group's count of held runs (the same on each of a group's newest rows)
INDEX_HELD: Final = "_held_runs"

#: a state's pieces as the renewal and the flags read them, one row a piece: its run range, and the newest run time
#: it holds in seconds (null when unknown: such a piece is read whenever a look is open, as if it could hold any time)
PIECES_SCHEMA: Final = pa.schema(
    [
        pa.field("first", pa.int64(), nullable=False),
        pa.field("last", pa.int64(), nullable=False),
        pa.field("at", pa.float64()),
    ]
)

#: the reader a renewal calls for a look: given a piece's row number in the pieces table and the groups asked (their
#: group columns), it answers that piece's held rows of those groups (group columns, run column, time column; other
#: columns are not read). Rows of other groups, or rows the change removed, are passed over, so the piece may be read
#: as it was before the change or as it is after it
NewestReader = Callable[[int, pa.Table], pa.Table]


@dataclass(frozen=True, slots=True)
class NewestRenewal:
    """a renewal's answer.

    :ivar index: the renewed index
    :ivar looked: the groups that needed a look (their group columns), for the fold's step log line
    :ivar reads: the reader's calls
    """

    index: pa.Table
    looked: pa.Table
    reads: int


def newest_group(key: Sequence[str], runs: Sequence[str]) -> tuple[str, ...]:
    """a per-run table's group columns, as ``copy_parts.newest_runs`` forms them: the key without its run column,
    then each ``newest_by`` column not already in it.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param runs: the table's runs as its copy follows them (``FollowedTable.runs``: run column, time column, then any
        newest by)
    :ptype runs: Sequence[str]
    :return: the group's columns
    :rtype: tuple[str, ...]
    """
    run, _time, *newest_by = runs
    group = [column for column in key if column != run]
    group += [column for column in newest_by if column not in group and column != run]
    return tuple(group)


def newest_index(rows: pa.Table, key: Sequence[str], runs: Sequence[str]) -> pa.Table:
    """a state's newest index, built from all its rows: once, at a cold start or at its first fold after the upgrade.
    Each group's newest rows (ties all), one index row each: the group's columns, the run, :data:`INDEX_AT` and
    :data:`INDEX_HELD`.

    :param rows: the state's held rows (they hold the group's, the run's and the time's columns)
    :ptype rows: pyarrow.Table
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param runs: run column, time column, then any newest by (``FollowedTable.runs``)
    :ptype runs: Sequence[str]
    :return: the index
    :rtype: pyarrow.Table
    :raises ValueError: when a group or run column is named as one of the index's own columns
    """
    group = newest_group(key, runs)
    columns = _columns(group, runs[0])
    candidates = rows.select(columns)
    (codes,) = _codes([candidates], group)
    at = _seconds(rows, runs[1])
    _, place = np.unique(codes, return_inverse=True)
    place = np.asarray(place, dtype=np.int64).reshape(-1)
    held = np.bincount(place) if len(place) else np.empty(0, dtype=np.int64)
    return _newest_of(_index_schema(candidates.schema), candidates, at, place, held)


def renew_newest(
    index: pa.Table,
    added: pa.Table,
    removed: pa.Table,
    pieces: pa.Table,
    reader: NewestReader,
    key: Sequence[str],
    runs: Sequence[str],
) -> NewestRenewal:
    """a state's newest index renewed from one change: equal (but for row order) to :func:`newest_index` of the
    state's rows after it, at the cost of the change and of the looks it makes (module docstring).

    The change is given as rows, so a replaced row counts once: ``added`` the rows the change puts in (new keys, and
    the new rows of keys it replaces), ``removed`` the rows it takes out (deleted, dropped by the keep rule, and the
    old rows of keys it replaces), each of which the state held before. A key in both is a rewrite.

    :param index: the state's index before the change
    :ptype index: pyarrow.Table
    :param added: the rows the change puts in (group, run and time columns)
    :ptype added: pyarrow.Table
    :param removed: the rows it takes out (group and run columns)
    :ptype removed: pyarrow.Table
    :param pieces: the state's pieces (:data:`PIECES_SCHEMA`), read for looks only
    :ptype pieces: pyarrow.Table
    :param reader: reads a piece's rows of the groups asked (:data:`NewestReader`)
    :ptype reader: NewestReader
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param runs: run column, time column, then any newest by (``FollowedTable.runs``)
    :ptype runs: Sequence[str]
    :return: the renewed index, the groups looked at, and the reads made
    :rtype: NewestRenewal
    :raises ValueError: when ``removed`` names a row the index says was not held (a group not in it, or one emptied
        below none), or a look finds none of a group's held rows
    """
    group = newest_group(key, runs)
    run, time_column = runs[0], runs[1]
    columns = _columns(group, run)
    schema = index.schema
    column_types = index.select(columns).schema
    added_rows = added.select(columns).cast(column_types)
    removed_rows = removed.select(columns).cast(column_types)
    nothing = index.select(list(group)).slice(0, 0)
    if not added_rows.num_rows and not removed_rows.num_rows:
        return NewestRenewal(index, nothing, 0)

    # only the change's groups' index rows are worked on: one probe of the index, the rest carried over as they are
    changed = pa.concat_tables([added_rows.select(list(group)), removed_rows.select(list(group))])
    reached = np.ones(index.num_rows, dtype=bool)
    if group:
        reached[:] = False
        reached[rows_named(index, changed, group)] = True
    kept = index.filter(pa.array(~reached))
    touched = index.filter(pa.array(reached))

    # each group the change reaches, numbered: its place among the distinct codes of the touched rows and the change
    touched_codes, added_codes, removed_codes = _codes([touched.select(columns), added_rows, removed_rows], group)
    distinct, firsts = np.unique(np.concatenate([touched_codes, added_codes, removed_codes]), return_index=True)
    touched_place = np.searchsorted(distinct, touched_codes)
    added_place = np.searchsorted(distinct, added_codes)
    removed_place = np.searchsorted(distinct, removed_codes)
    count = len(distinct)

    in_index = np.zeros(count, dtype=bool)
    in_index[touched_place] = True
    if not in_index[removed_place].all():
        raise ValueError("a change removed a row of a group the newest index holds no run of")
    old_held = np.zeros(count, dtype=np.int64)
    old_held[touched_place] = np.asarray(touched.column(INDEX_HELD).to_numpy(zero_copy_only=False), dtype=np.int64)
    old_at = np.full(count, np.nan)
    old_at[touched_place] = np.asarray(touched.column(INDEX_AT).to_numpy(zero_copy_only=False), dtype=np.float64)
    added_count = np.bincount(added_place, minlength=count)
    held = old_held + added_count - np.bincount(removed_place, minlength=count)
    # the held rows the change did not add: what a look reads
    others = held - added_count
    if (others < 0).any():
        raise ValueError("a change removed more rows of a group than the newest index says it held")

    # the index's rows the change left in place keep their time; a group none of whose newest rows is left lost it
    surviving = np.asarray(rows_not_named(touched, removed_rows, columns).to_numpy(), dtype=np.int64)
    has_survivor = np.zeros(count, dtype=bool)
    has_survivor[touched_place[surviving]] = True
    added_at = _seconds(added, time_column)
    best = np.full(count, np.nan)
    np.fmax.at(best, added_place, added_at)
    # a group that lost every newest row, holds other runs, and gained nothing as new as what it lost: its newest is
    # among its other rows, unknown here. Every other group's newest is its surviving index rows or its added ones:
    # its other rows are all older than the newest it held (ties were all in the index)
    look = in_index & ~has_survivor & (others > 0) & ~(best >= old_at)

    parts = [touched.select(columns).take(pa.array(surviving, pa.int64())), added_rows]
    parts_at = [old_at[touched_place[surviving]], added_at]
    parts_place = [touched_place[surviving], added_place]
    reads = 0
    looked = nothing
    if look.any():
        # each looked group's columns, from its first row among the touched rows and the change's
        group_rows = pa.concat_tables([touched.select(list(group)), changed.cast(nothing.schema)])
        looked_places = np.flatnonzero(look)
        looked = group_rows.take(pa.array(firsts[looked_places], pa.int64()))
        found, reads = _look(
            looked, looked_places, best, pieces, reader, group, columns, time_column, added_rows, removed_rows
        )
        for rows, at, place in found:
            parts.append(rows)
            parts_at.append(at)
            parts_place.append(place)
        if np.isnan(best[looked_places]).any():
            raise ValueError("a look read none of a group's held rows: the pieces or the reader miss some of the state")

    candidates = pa.concat_tables(parts)
    renewed = _newest_of(schema, candidates, np.concatenate(parts_at), np.concatenate(parts_place), held)
    return NewestRenewal(pa.concat_tables([kept, renewed]), looked, reads)


def newest_flags(
    index: pa.Table,
    run: str,
    pieces: pa.Table,
    flagged: pa.Array | None = None,
    *,
    lists: Sequence[pa.Table | None] | None = None,
) -> pa.Array:
    """each piece's newest flag: whether it holds one of the index's runs, or it was flagged already. A piece with a
    run list (``lists``) holds the runs its list names; one without holds every run in its range. The flags of
    untouched pieces only gain (``flagged``: their flags as the manifest holds them, null for a piece rewritten or
    new), so the flagged set is always a superset of the truth (module docstring).

    **Why by run list** (``design-copy-writes-only-what-changed.md`` section 4, order C11): a run no piece holds is a
    piece of its own whatever its number, so pieces' ranges may overlap. Judged by range, a wide piece is flagged for
    a newest run that a narrower piece inside its range holds, and a start loads it before it serves for nothing.

    :param index: the state's newest index
    :ptype index: pyarrow.Table
    :param run: the table's run column
    :ptype run: str
    :param pieces: the state's pieces (:data:`PIECES_SCHEMA`; ``at`` is not read)
    :ptype pieces: pyarrow.Table
    :param flagged: each piece's flag kept from before, null where it is judged fresh; None judges all fresh
    :ptype flagged: pyarrow.Array | None
    :param lists: each piece's run list (``copy_parts.RUN_LIST_SCHEMA``), a piece's at its row number, None in it for
        a piece with no list (judged by its range); None judges every piece by its range
    :ptype lists: Sequence[pyarrow.Table | None] | None
    :return: each piece's flag, a piece's at its row number
    :rtype: pyarrow.Array
    :raises ValueError: when ``lists`` does not hold one entry a piece
    """
    newest = np.unique(np.asarray(index.column(run).to_numpy(zero_copy_only=False), dtype=np.int64))
    first = np.asarray(pieces.column("first").to_numpy(zero_copy_only=False))
    last = np.asarray(pieces.column("last").to_numpy(zero_copy_only=False))
    holds = np.searchsorted(newest, last, side="right") - np.searchsorted(newest, first, side="left") > 0
    if lists is not None:
        if len(lists) != pieces.num_rows:
            raise ValueError(f"{len(lists)} run lists for {pieces.num_rows} pieces")
        for at, listed in enumerate(lists):
            if listed is None:
                continue
            # one NumPy step a piece: its listed runs against the sorted newest runs
            runs = np.asarray(listed.column("run").to_numpy(zero_copy_only=False), dtype=np.int64)
            found = np.searchsorted(newest, runs)
            inside = found < len(newest)
            holds[at] = bool((newest[found[inside]] == runs[inside]).any())
    if flagged is not None:
        holds |= np.asarray(pc.fill_null(flagged, False).to_numpy(zero_copy_only=False), dtype=bool)
    return pa.array(holds, pa.bool_())


def _look(
    looked: pa.Table,
    looked_places: np.ndarray,
    best: np.ndarray,
    pieces: pa.Table,
    reader: NewestReader,
    group: tuple[str, ...],
    columns: list[str],
    time_column: str,
    added_rows: pa.Table,
    removed_rows: pa.Table,
) -> tuple[list[tuple[pa.Table, np.ndarray, np.ndarray]], int]:
    """the looked-at groups' held rows read from the state's pieces, newest first (by each piece's newest time, an
    unknown one first), each piece asked only for the groups it could still hold a newest of: those with no row found
    yet, or whose best found is not newer than the piece's newest time (a tie is newest too). Stops at the first piece
    no group needs. Updates ``best`` (each group's newest time found) in place: function-local to the renewal.

    :return: the rows found (columns, time, group place), a tuple a piece read; and the reads made
    """
    at = np.asarray(pc.fill_null(pieces.column("at"), np.inf).to_numpy(zero_copy_only=False), dtype=np.float64)
    last = np.asarray(pieces.column("last").to_numpy(zero_copy_only=False))
    order = np.lexsort((-last, -at))
    found: list[tuple[pa.Table, np.ndarray, np.ndarray]] = []
    reads = 0
    for piece in order:
        open_groups = np.isnan(best[looked_places]) | (best[looked_places] <= at[piece])
        if not open_groups.any():
            # the pieces are newest first: none after this one holds a time as new as every group's best
            break
        asked = looked.filter(pa.array(open_groups))
        answer = reader(int(piece), asked)
        reads += 1
        rows = answer.select([*columns, time_column])
        rows = rows.take(pa.array(rows_named(rows, asked, group), pa.int64())) if group else rows
        rows = rows.take(rows_not_named(rows, removed_rows.select(columns), columns))
        rows = rows.take(rows_not_named(rows, added_rows, columns))
        if not rows.num_rows:
            continue
        candidates = rows.select(columns).cast(added_rows.schema)
        # each row's group among the looked ones: their codes are distinct, matched through their sorted order
        looked_codes, row_codes = _codes([looked, candidates], group)
        by_code = np.argsort(looked_codes)
        place = looked_places[by_code[np.searchsorted(looked_codes[by_code], row_codes)]]
        row_at = _seconds(rows, time_column)
        np.fmax.at(best, place, row_at)
        found.append((candidates, row_at, place))
    return found, reads


def _newest_of(
    schema: pa.Schema, candidates: pa.Table, at: np.ndarray, place: np.ndarray, held: np.ndarray
) -> pa.Table:
    """the index rows of the candidates: each group's (``place``) rows of its greatest time, ties all, with the time
    and the group's held count. A group with no candidate has no row.

    :return: the index rows, in ``schema``
    """
    if not candidates.num_rows:
        return schema.empty_table()
    greatest = np.full(int(place.max()) + 1, -np.inf)
    np.maximum.at(greatest, place, at)
    picked = np.flatnonzero(at == greatest[place])
    rows = candidates.take(pa.array(picked, pa.int64()))
    arrays = [*rows.columns, pa.array(at[picked], pa.float64()), pa.array(held[place[picked]], pa.int64())]
    return pa.Table.from_arrays(arrays, schema=schema)


def _columns(group: tuple[str, ...], run: str) -> list[str]:
    """the index's own columns before its time and count: the group's, then the run.

    :raises ValueError: when one is named as the index's time or count column
    """
    columns = [*group, run]
    if INDEX_AT in columns or INDEX_HELD in columns:
        raise ValueError(f"a table's columns may not be named {INDEX_AT!r} or {INDEX_HELD!r} for its newest index")
    return columns


def _index_schema(candidates: pa.Schema) -> pa.Schema:
    """the index's schema: the group's and run's columns as the rows hold them, then its time and count."""
    return pa.schema(
        [
            *candidates,
            pa.field(INDEX_AT, pa.float64(), nullable=False),
            pa.field(INDEX_HELD, pa.int64(), nullable=False),
        ]
    )


def _codes(tables: Sequence[pa.Table], group: tuple[str, ...]) -> list[np.ndarray]:
    """each table's rows' group codes (``arrow_keys.key_codes``); every row the one group when it has no column."""
    if group:
        return key_codes(tables, group)
    return [np.zeros(table.num_rows, dtype=np.int64) for table in tables]


def _seconds(rows: pa.Table, time_column: str) -> np.ndarray:
    """each row's run time in seconds as ``volume_fulls._cut_pieces`` reads it (a null as -inf), a NaN as a null."""
    at = np.array(
        pc.fill_null(instant_seconds(rows.column(time_column)), -np.inf).to_numpy(zero_copy_only=False),
        dtype=np.float64,
    )
    at[np.isnan(at)] = -np.inf
    return at
