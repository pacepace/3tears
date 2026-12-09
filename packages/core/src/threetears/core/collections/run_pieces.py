"""the shared planner of a per-run table's parts, for the copy and the writer alike (design
``design-copy-writes-only-what-changed.md``, sections 2.3-2.5): where a change's rows go, how runs are cut into parts,
and which small parts merge.

**Why.** Run 16 (2026-12-07): the copy wrote 2,952,105 rows in one late pass for about 69,860 changed, because a run
landed in whichever held tier's run range covered it and that tier was written again whole (``shared_copy._covered``).
In a newest-first backfill every older run falls inside a wide, merged range, so every change rewrote it, and the tier
grew with the state's history. The writer's ``full_pieces.reach`` did the same (a run below the lowest piece joined
it). Here a part is found by the runs it holds (its run list), never by its range, and a run no part holds goes to a
part of its own. The decisions are the same pure functions for both sides; what differs is each side's bytes (the copy's
Arrow bytes, the writer's store bytes), which the caller passes in.

**The rules.**

1. :func:`route`: a change's rows of one state, by run, against the state's run index (each part's run list, one row
   a (part, run), :data:`INDEX_COLUMNS`). A row of a run the index does not hold goes to the change's arrival part,
   whatever the run's number: no held part is opened for it. A row of a held run is probed in only the parts the index
   names for it (:attr:`Route.probe`); :meth:`Route.places` sends a key found to the part holding it (rewritten, the
   change's row replacing the held one) and a key not found to the arrival part. So a run may sit in more than one
   part and run ranges may overlap, and still every key lives in exactly one part. This holds when a key never moves
   between runs (the run column is part of the key, as in every per-run table today): a key's old row is then in a
   part whose list names the key's run.
2. :func:`arrival_cut`, :func:`whole_cut`: runs ordered by time, cut oldest first into parts filled to their class's
   cap (young or settled, :data:`YOUNG_PIECE_BYTES`,
   :data:`SETTLED_PIECE_BYTES`) and to
   :data:`PIECE_ROWS`, a run never split (one larger alone is a part of its
   own). The arrival cut is a change's never-held runs (one part, unless the change is over a cap); the whole cut is a
   state's every run (a cold start, a reload, a checkpoint load).
3. :func:`shapes`: each part's class, judged from its newest time ``at`` every time, never from a name: young when
   ``at`` lies within the young horizon of the state's newest time (the product's keep rule's ``young_seconds``; for
   lsf_projections 10,800 s), else settled; no horizon: the newest part is young, the rest settled. A part at or over
   half its class's cap, in bytes or rows, is full. A small part's band is ``floor(log4(rows))``; a young part's
   thinning bucket is ``floor(at / bucket_seconds)`` (reports' ``LetGo.bucket``, aligned as the thinning aligns them).
4. :func:`merges`: when one (class, band, bucket) holds 4 or more small parts, its oldest 4 by ``at`` merge into one,
   fewer when a cap binds (two at least). Full parts never merge; settled parts merge across buckets.

**Why bands of ``floor(log4(rows))``, with no floor.** Merging 4 parts of one band ``[4^k, 4^(k+1))`` gives at least
``4^(k+1)`` rows: the merged part is a band higher, so a row is copied at most once per band it climbs, whatever the
arrival size. When a cap binds, the oldest parts that fit are taken: each is under half the cap and the next did not
fit, so what was taken is over half the cap: the merged part is full and never merges again in its class. The band
factor is the merge count (:data:`SMALL_PIECES_MERGE_AT`, 4), never a number
of its own. The design's sketch had band 0 hold every part under 4,096 rows; arrivals of about 20 rows a state a pass
(run 16's ``lsf_settle_runs``, 890 rows over 43 states, L134934) then merge 4 into 80 rows, still band 0, and that part
is taken again with the next three: the growing part rewritten every few changes (``full_pieces``' old step 5 did the
same). Measured with that floor, 1,000 arrivals of 20 rows copy a row up to 30 times (14.7 on average), against 4 here. The design's ceilings 4,096 x 4^k are this rule's band 6 + k boundaries.

**What it costs in files and copies** (``test_run_pieces``' simulation, 245 bytes a row as the copy's
lsf_projections, 27.6 MB / 112,674 rows at L134934; one pass every 55 s as run 16's 82 passes in 75 minutes;
lsf_projections' 10,800 s horizon and a 3,600 s bucket): at most 3 small parts per (class, band, bucket) after the
merges a check asks for. A row is copied once per band it climbs, plus at most one merge per class that reaches full
without climbing. Measured over 1,000 arrivals a state: arrivals of 3,000 rows copy a row at most 3 times (2.7 on
average); arrivals of 20 rows at most 4 (3.7), the state then holding 20,000 rows and no full part. A state that grows
on: 8,000 arrivals of 20 rows copy a row at most 6 times (5.4 on average), band 2 up to a settled full part
(12 MiB / 245 B, about 51,000 rows): ``log4`` of full over arrival is the floor for any merge of 4. Small parts a
state: 9-14 with no bucket, 25-32 with young parts held to their hour's bucket (the young buckets in the horizon each
keep their own bands).

**Merges, one call a check.** :func:`merges` answers every merge due among a state's parts now, each over parts that
exist (never a merge of another's output). A merge raises its parts' band, so the band above may then be due: the
caller asks again after the swap publishes (the lane asks after each publish, design 2.6 step 1).

Pure: no file, clock or module state is read or written here; times are arguments (the parts' and runs' ``at``).
Runs and parts are Arrow or NumPy arrays, never a Python object per row, key or run; one small object per part or
merge.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import pyarrow as pa

from threetears.core.collections.copy_parts import TIER_BYTES

__all__ = [
    "ARRIVAL",
    "HELD_COLUMNS",
    "INDEX_COLUMNS",
    "PART_COLUMNS",
    "PIECE_ROWS",
    "SETTLED_PIECE_BYTES",
    "SMALL_PIECES_MERGE_AT",
    "YOUNG_PIECE_BYTES",
    "Cut",
    "Merge",
    "Route",
    "arrival_cut",
    "merges",
    "route",
    "shapes",
    "whole_cut",
]

#: the most store bytes a young piece holds (a single run larger than it is a piece of its own). **Why 8 MiB**:
#: 4 x ``copy_parts.TIER_BYTES`` (2 MiB, the copy's own tier), about 70,000 rows at lsf_projections' ~120 bytes a row
#: in the store (cobalt 2026-12-01). A young piece is what each fold may rewrite: the newest one (the holding rule
#: drops the previous run's figures there) and the one holding the runs crossing the thinning band, so a fold of a
#: state writes its change plus at most about 2 x 8 MiB, whatever the state's size. At run 15's shape that makes a
#: 51-state ask about 1/3 of today's bytes, and keeps the largest state (663k rows at 03:20) at about 10-11 store
#: files, under the copy's merge threshold (``copy_parts.TIER_MERGE_AT``, 20). Chosen over 4 MiB (an ask ~1/5 of
#: today but files ~1.15 x today, the largest state near 20) in the plan's owner question 2
YOUNG_PIECE_BYTES: Final = 4 * TIER_BYTES

#: the most store bytes a settled piece holds. **Why 24 MiB**: 12 x ``TIER_BYTES``. Settled runs are past the keep
#: rule's thinning, so they are rewritten rarely and may be few and big: a month of lsf_projections ("a few GiB",
#: ``pod/tables.py``) is then about 100-250 settled pieces, near today's file count, and a copy's start loads no more
#: files than today. 24 MiB at ~120 bytes a row is ~210,000 rows, so :data:`PIECE_ROWS` binds first at that width
SETTLED_PIECE_BYTES: Final = 12 * TIER_BYTES

#: the most rows a piece holds, young or settled (a single run larger than it is a piece of its own). **Why 200,000**:
#: under ``copy_follower.START_SEGMENT_ROWS`` (250,000), the most rows a copy's start stages in one step, and a start
#: stages a piece whole, never cut (``volume_fulls.take_segment``); so a step stays near that bound, which run 2 set
#: after a reload of 52 states (5,185,587 rows) died staging at once. A test holds it under that bound
PIECE_ROWS: Final = 200_000

#: how many small pieces (under half their class's cap) of one class a state holds before they are merged. **Why 4**:
#: each fold that does not rewrite the newest piece adds one small piece, so merging at 4 keeps a state's small
#: pieces at 3 or fewer of each class and its store files near 12 at run 15's size (the night simulation in
#: ``test_full_pieces``), while a merge reads and writes only those few small pieces (at most one class's cap). By
#: count only, never on a clock: nothing here runs unless a change came
SMALL_PIECES_MERGE_AT: Final = 4

#: the columns the cuts (and ``full_pieces.plan``) read of the runs they are handed, one row a run: its number, its
#: rows and store bytes after the change, and its newest time in seconds
HELD_COLUMNS: Final = ("run", "rows", "bytes", "at")

#: the place :meth:`Route.places` gives a row bound for the change's arrival part (a new part of its own)
ARRIVAL: Final = -1

#: the columns of a state's run index, one row a (part, run): the part's place among the state's parts (int32) and a
#: run its run list names (int64). A run may appear under more than one part
INDEX_COLUMNS: Final = ("part", "run")

#: the columns :func:`shapes` and :func:`merges` read, one row a part of one state: its rows, its bytes (each side's
#: own) and its newest run's time in seconds
PART_COLUMNS: Final = ("rows", "bytes", "at")

#: the highest power of the band factor kept: past it a part's rows would overflow int64 (4^31 is about 4.6e18)
_BAND_ROOM: Final = 1 << 62


def _ints(values: Any) -> np.ndarray:
    """integers as a NumPy int64 array, from Arrow or NumPy, refusing nulls."""
    if isinstance(values, pa.ChunkedArray):
        values = values.combine_chunks()
    if isinstance(values, pa.Array):
        if values.null_count:
            raise ValueError("a run, part or count is null")
        return np.asarray(values.to_numpy(zero_copy_only=False), dtype=np.int64)
    return np.asarray(values, dtype=np.int64)


def _floats(values: Any) -> np.ndarray:
    """times as a NumPy float64 array, from Arrow or NumPy, refusing nulls."""
    if isinstance(values, pa.ChunkedArray):
        values = values.combine_chunks()
    if isinstance(values, pa.Array):
        if values.null_count:
            raise ValueError("a time is null")
        return np.asarray(values.to_numpy(zero_copy_only=False), dtype=np.float64)
    return np.asarray(values, dtype=np.float64)


def _young(at: np.ndarray, newest: float, young_seconds: float | None) -> np.ndarray:
    """whether each time is young in a state whose newest time is ``newest`` (the class rule of both sides)."""
    if young_seconds is None:
        return np.asarray(at >= newest)
    return np.asarray(at > newest - young_seconds)


def _caps(young: np.ndarray) -> np.ndarray:
    """each class's byte cap."""
    return np.where(young, YOUNG_PIECE_BYTES, SETTLED_PIECE_BYTES).astype(np.int64)


def _bands(rows: np.ndarray) -> np.ndarray:
    """each part's band: ``floor(log_F(rows))``, F the merge count, by integer powers (never a float log, which
    misplaces exact powers). A part of no row is band 0."""
    powers = [1]  # function-local: about 31 powers of 4
    while powers[-1] * SMALL_PIECES_MERGE_AT <= _BAND_ROOM:
        powers.append(powers[-1] * SMALL_PIECES_MERGE_AT)
    places: np.ndarray = np.searchsorted(np.asarray(powers, np.int64), np.maximum(rows, 1), side="right")
    return places.astype(np.int64) - 1


@dataclass(frozen=True, slots=True)
class Route:
    """where a change's rows of one state go, by run (rule 1).

    :ivar held: per change row, whether the state's run index holds its run
    :ivar probe: the places of the parts the index names for the held runs, ascending: the only parts the change's
        keys are looked for in
    """

    held: np.ndarray
    probe: np.ndarray

    def places(self, found: Any) -> np.ndarray:
        """each change row's part: the part its key was found in, or :data:`ARRIVAL`.

        :param found: per change row, the place of the probed part holding its key, or :data:`ARRIVAL` (-1) when the
            probe found none or the row's run is not held (never probed)
        :ptype found: Any
        :return: per change row, its part's place or :data:`ARRIVAL` (int32)
        :rtype: np.ndarray
        :raises ValueError: when a key is found for a row whose run the index does not hold, or in a part not probed:
            the run index disagrees with the parts, which is refused, never rebuilt
        """
        places = _ints(found)
        if len(places) != len(self.held):
            raise ValueError(f"{len(places)} found places for {len(self.held)} change rows")
        hit = places != ARRIVAL
        if bool((hit & ~self.held).any()):
            raise ValueError("a key was found for a row whose run no part's run list names")
        if bool((hit & ~np.isin(places, self.probe)).any()):
            raise ValueError("a key was found in a part not probed")
        return places.astype(np.int32)


def route(index: pa.Table, runs: Any) -> Route:
    """a change's rows of one state, routed by run against the state's run index (rule 1).

    :param index: the state's run index (:data:`INDEX_COLUMNS`): every part's run list, concatenated
    :ptype index: pa.Table
    :param runs: each change row's run (Arrow or NumPy; repeats are fine). Deleted keys are routed the same way
    :ptype runs: Any
    :return: which rows' runs are held, and the parts to probe for them
    :rtype: Route
    :raises ValueError: when a run or part is null
    """
    numbers = _ints(runs)
    listed = _ints(index.column("run"))
    owners = _ints(index.column("part"))
    held = np.isin(numbers, listed)
    asked = np.unique(numbers[held])
    probe = np.unique(owners[np.isin(listed, asked)]).astype(np.int32)
    return Route(held=held, probe=probe)


@dataclass(frozen=True, slots=True)
class Cut:
    """runs cut into parts (rule 2).

    :ivar group: per run (in the order given), the place of its part among the cut's parts
    :ivar rows: each part's rows
    :ivar bytes: each part's bytes
    :ivar at: each part's newest run time, in seconds
    :ivar first: each part's lowest run number (its range is informative only)
    :ivar last: each part's highest run number
    :ivar young: each part's class when cut: young, or settled
    """

    group: np.ndarray
    rows: np.ndarray
    bytes: np.ndarray
    at: np.ndarray
    first: np.ndarray
    last: np.ndarray
    young: np.ndarray


def _groups(rows: np.ndarray, sizes: np.ndarray, cap: int) -> list[tuple[int, int]]:
    """consecutive runs cut in order into groups each filled to ``cap`` bytes and ``PIECE_ROWS`` rows, a run never split
    (one over either alone is a group of its own): ``(start, end)`` places, end exclusive. One step a group, by
    cumulative sums, never a step a run (both sides' cut)."""
    total_rows, total_bytes = np.cumsum(rows), np.cumsum(sizes)
    groups: list[tuple[int, int]] = []  # function-local
    start, count = 0, len(rows)
    while start < count:
        before_rows = int(total_rows[start - 1]) if start else 0
        before_bytes = int(total_bytes[start - 1]) if start else 0
        by_rows = int(np.searchsorted(total_rows, before_rows + PIECE_ROWS, side="right"))
        by_bytes = int(np.searchsorted(total_bytes, before_bytes + cap, side="right"))
        end = max(min(by_rows, by_bytes), start + 1)
        groups.append((start, end))
        start = end
    return groups


def _cut(runs: pa.Table, newest: float | None, young_seconds: float | None) -> Cut:
    """runs (:data:`HELD_COLUMNS`) ordered by time, cut oldest first: settled runs into settled caps, then young
    runs into young caps."""
    numbers = _ints(runs.column(HELD_COLUMNS[0]))
    rows = _ints(runs.column(HELD_COLUMNS[1]))
    sizes = _ints(runs.column(HELD_COLUMNS[2]))
    times = _floats(runs.column(HELD_COLUMNS[3]))
    if len(np.unique(numbers)) != len(numbers):
        raise ValueError("a run is given twice")
    count = len(numbers)
    if not count:
        empty = np.zeros(0, np.int64)
        return Cut(empty.astype(np.int32), empty, empty, empty.astype(np.float64), empty, empty, empty.astype(bool))
    order = np.lexsort((numbers, times))
    state_newest = float(times.max()) if newest is None else max(newest, float(times.max()))
    young = _young(times[order], state_newest, young_seconds)
    # times ascend along ``order`` and the class follows the time, so the settled runs come first
    settled_end = int(np.searchsorted(young, True, side="left"))
    spans = [(0, settled_end, SETTLED_PIECE_BYTES), (settled_end, count, YOUNG_PIECE_BYTES)]
    starts: list[int] = []  # function-local: one a part
    for low, high, cap in spans:
        starts.extend(low + start for start, _ in _groups(rows[order][low:high], sizes[order][low:high], cap))
    bounds = np.asarray(starts, np.int64)
    placed = (np.searchsorted(bounds, np.arange(count), side="right") - 1).astype(np.int32)
    group = np.empty(count, np.int32)
    group[order] = placed
    ordered_numbers = numbers[order]
    return Cut(
        group=group,
        rows=np.add.reduceat(rows[order], bounds),
        bytes=np.add.reduceat(sizes[order], bounds),
        at=np.maximum.reduceat(times[order], bounds),
        first=np.minimum.reduceat(ordered_numbers, bounds),
        last=np.maximum.reduceat(ordered_numbers, bounds),
        young=young[bounds],
    )


def arrival_cut(runs: pa.Table, newest: float, young_seconds: float | None) -> Cut:
    """a change's never-held runs of one state cut into its arrival part (rule 2): one part, unless the change is over
    its class's cap.

    :param runs: one row a run (:data:`HELD_COLUMNS`: run, rows, bytes, newest time in seconds)
    :ptype runs: pa.Table
    :param newest: the state's newest time before the change (its parts' newest ``at``); the change's own may be newer
    :ptype newest: float
    :param young_seconds: the table's young horizon; None for a table with no keep rule
    :ptype young_seconds: float | None
    :return: the cut
    :rtype: Cut
    :raises ValueError: when a run is given twice or a value is null
    """
    return _cut(runs, newest, young_seconds)


def whole_cut(runs: pa.Table, young_seconds: float | None) -> Cut:
    """a state's every run cut into parts (rule 2): a cold start, a reload, a whole settle or a checkpoint load.

    :param runs: one row a run (:data:`HELD_COLUMNS`: run, rows, bytes, newest time in seconds)
    :ptype runs: pa.Table
    :param young_seconds: the table's young horizon; None for a table with no keep rule
    :ptype young_seconds: float | None
    :return: the cut
    :rtype: Cut
    :raises ValueError: when a run is given twice or a value is null
    """
    return _cut(runs, None, young_seconds)


def _shape(
    rows: np.ndarray, sizes: np.ndarray, times: np.ndarray, young_seconds: float | None, bucket_seconds: float | None
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """each part's class, fullness, band and bucket (rule 3)."""
    newest = float(times.max()) if len(times) else 0.0
    young = _young(times, newest, young_seconds)
    full = (sizes * 2 >= _caps(young)) | (rows * 2 >= PIECE_ROWS)
    if bucket_seconds is None:
        bucket = np.zeros(len(times), np.int64)
    else:
        bucket = np.where(young, np.floor(times / bucket_seconds), 0).astype(np.int64)
    return young, full, _bands(rows), bucket


def shapes(parts: pa.Table, young_seconds: float | None, bucket_seconds: float | None) -> pa.Table:
    """each of a state's parts' class, fullness, band and thinning bucket (rule 3), as :func:`merges` judges them.

    :param parts: one row a part of one state (:data:`PART_COLUMNS`), every part of it, full ones included: the
        state's newest time is theirs
    :ptype parts: pa.Table
    :param young_seconds: the table's young horizon; None for a table with no keep rule
    :ptype young_seconds: float | None
    :param bucket_seconds: the thinning bucket young parts merge inside; None for no such bound
    :ptype bucket_seconds: float | None
    :return: one row a part, in order: ``young`` (bool), ``full`` (bool), ``band`` (int64), ``bucket`` (int64; 0 for a
        settled part)
    :rtype: pa.Table
    :raises ValueError: when a value is null
    """
    young, full, band, bucket = _shape(
        _ints(parts.column("rows")),
        _ints(parts.column("bytes")),
        _floats(parts.column("at")),
        young_seconds,
        bucket_seconds,
    )
    return pa.table({"young": young, "full": full, "band": band, "bucket": bucket})


@dataclass(frozen=True, slots=True)
class Merge:
    """one merge of a state's small parts (rule 4).

    :ivar parts: the merged parts' places among the state's parts, oldest first
    :ivar young: their class
    :ivar band: their band
    :ivar rows: the merged part's rows
    :ivar bytes: the merged part's bytes (the side's own measure, as given)
    :ivar at: the merged part's newest time
    """

    parts: tuple[int, ...]
    young: bool
    band: int
    rows: int
    bytes: int
    at: float


def merges(parts: pa.Table, young_seconds: float | None, bucket_seconds: float | None) -> tuple[Merge, ...]:
    """every merge due among one state's parts now (rule 4): each (class, band, bucket) of 4 or more small parts gives
    up its oldest parts by ``at``, 4 at a time (fewer when a cap binds, two at least), until fewer than 4 are left.
    Every merge is over parts that exist; a merged part may make the band above due, which the next check answers.

    :param parts: one row a part of one state (:data:`PART_COLUMNS`), every part of it
    :ptype parts: pa.Table
    :param young_seconds: the table's young horizon; None for a table with no keep rule
    :ptype young_seconds: float | None
    :param bucket_seconds: the thinning bucket young parts merge inside; None for no such bound
    :ptype bucket_seconds: float | None
    :return: the merges, by class (young first), band, bucket and age
    :rtype: tuple[Merge, ...]
    :raises ValueError: when a value is null
    """
    rows = _ints(parts.column("rows"))
    sizes = _ints(parts.column("bytes"))
    times = _floats(parts.column("at"))
    if not len(rows):
        return ()
    young, full, band, bucket = _shape(rows, sizes, times, young_seconds, bucket_seconds)
    small = np.flatnonzero(~full)
    small = small[np.lexsort((small, times[small], bucket[small], band[small], ~young[small]))]
    key = np.stack([young[small].astype(np.int64), band[small], bucket[small]], axis=1)
    edges = np.flatnonzero((key[1:] != key[:-1]).any(axis=1)) + 1
    found: list[Merge] = []  # function-local
    for group in np.split(small, edges):
        if not len(group):
            continue
        cap = int(_caps(young[group[:1]])[0])
        start = 0
        while len(group) - start >= SMALL_PIECES_MERGE_AT:
            end, total_rows, total_bytes = start, 0, 0
            while (
                end < start + SMALL_PIECES_MERGE_AT
                and total_bytes + int(sizes[group[end]]) <= cap
                and total_rows + int(rows[group[end]]) <= PIECE_ROWS
            ):
                total_rows += int(rows[group[end]])
                total_bytes += int(sizes[group[end]])
                end += 1
            # each small part is under half of both caps, so two always fit
            taken = group[start:end]
            found.append(
                Merge(
                    parts=tuple(int(place) for place in taken),
                    young=bool(young[taken[0]]),
                    band=int(band[taken[0]]),
                    rows=total_rows,
                    bytes=total_bytes,
                    at=float(times[taken].max()),
                )
            )
            start = end
    return tuple(found)
