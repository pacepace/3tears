"""the stable cut of a per-run state's full into pieces (decision 59): a full is the previous full plus what was added.

**Why.** Run 15 (2026-12-07): when a copy asked the writer for a full, the fold rewrote every whole state of the table,
33-45 s per million rows, 8-11 minutes for ``lsf_projections`` at 10-12 million rows. Today's cut
(``volume_fulls._cut_pieces``) is made greedily from the newest run down, each piece named by its rank, and its size
grows with the state (``volume_fulls.piece_bytes``: the state over 8): one new run renames every piece, so every fold
writes every piece again. Here a piece is a fixed run range with a fixed size cap: a change writes only the pieces it
reaches, and every other piece keeps its file and its name. What a fold of one state costs then follows its change,
never the state's size.

**The rule** (build plan ``build-plan-full-is-previous-plus-added.md``, section A). One fold of one state:

1. :func:`reach` maps the change's runs, the runs the keep rule lets go and any runs it asks to read to pieces. A run
   inside a piece's range belongs to it; a run above every piece is new; a run in a gap, or below the lowest piece,
   joins the piece just below it (or the lowest), which widens that piece's range. Ranges stay disjoint, which the
   copy requires (``shared_copy._adds_apart`` refuses tiers whose run ranges overlap). Run numbers mostly follow time,
   but not always (``volume_fulls._cut_pieces``: 2 of 203 adjacent runs went back in time in one of four captures).
2. The fold reads the reached (touched) pieces, applies the change, and hands :func:`plan` each of their runs' rows,
   bytes and newest time after it, plus the new runs'.
3. :func:`plan` rewrites each touched piece with its own range and level, so its name stays unless its range widened.
   A piece left with no rows is named no more and nothing is written for it. A rewritten piece over its cap is cut by
   run, oldest first; a run is never split (one larger than the cap alone is a piece of its own).
4. New runs are cut oldest first into pieces filled to the young cap, except that when the newest piece is rewritten
   anyway (for lsf_projections the holding rule drops the previous run's figures there) new runs join it while they
   fit under its cap, at no extra read.
5. Small pieces of one class merge, by count only, never on a clock: while a state holds
   :data:`SMALL_PIECES_MERGE_AT` or more pieces of one class under half that class's cap, the oldest adjacent ones
   whose sum fits the cap (two at least) become one. A merge reads and writes only those small pieces; a big piece
   never takes part.

**Young and settled.** A piece is young when its newest run's time (``at``) lies within the young horizon of the
state's newest time (``H``, the product's keep rule's ``young_seconds``: for lsf_projections 120 + 60 min =
10,800 s, its County thinning's first tier being 60 minutes; for lsf_feed_race and lsf_feed_county 8,100 s; for the
30-minute window feeds 1,800 s), else settled. Young pieces are what the keep rule still thins, so they are
kept small (a thinning step rewrites them); settled ones change rarely, so they may be bigger and fewer. A table with
no keep rule has no horizon: its newest piece is young and every other settled. The class is judged each fold from
``at``, never from a name: a piece nothing touches keeps its file, name and level forever, even as it ages.

**Names.** A piece is the copy's tier of its range (``copy_parts.tier_part``). Its level is only the copy's merge hint
(``shared_copy`` merges by level): 0 for pieces cut from new runs or merged young, 1 for pieces merged settled; a
rewritten piece keeps its own.

**Two calls, for the fold's builder.** The fold calls :func:`reach` with every run it must read (the change's, the
ones let go, the ones the keep rule or the newest index asks for), reads :meth:`Reach.read` (those pieces' side
files only), applies the change, then calls :func:`plan` with each held run of the reached ranges and each new run:
its rows, store bytes and newest time after the change. It is two calls because a rewritten piece over its cap is cut
by run, never splitting one, and only the fold knows each run's size after the change, once it has read them.

**What a fold writes**, from the rule: its change; the rows still held in the run range thinning reached (the band,
as wide as the time since the state's last fold); at most three young caps of other rows (the piece at each edge of
the band, and the newest piece, which new runs fill only up to its cap); and at most one merge (one class's cap).
None of it grows with the state (``test_full_pieces``: the same change writes the same bytes in a state ten times
bigger). The band's edges are young while a state folds at least every 60 minutes (the band then lies between 120
and 180 minutes old, inside lsf_projections' 10,800 s horizon); a longer gap may make an edge settled, a settled cap.

Pure: no file is read or written here. Runs are Arrow or NumPy arrays, never a Python object per row or per run; one
small immutable object per piece.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

import numpy as np
import pyarrow as pa

from threetears.core.collections.copy_parts import TIER_BYTES, tier_part

__all__ = [
    "HELD_COLUMNS",
    "PIECE_ROWS",
    "SETTLED_LEVEL",
    "SETTLED_PIECE_BYTES",
    "SMALL_PIECES_MERGE_AT",
    "YOUNG_LEVEL",
    "YOUNG_PIECE_BYTES",
    "Piece",
    "PiecesPlan",
    "Reach",
    "Written",
    "plan",
    "reach",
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

#: a piece's level when cut from new runs or merged young (the copy's merge hint, ``copy_parts.tier_part``)
YOUNG_LEVEL: Final = 0

#: a piece's level when merged settled
SETTLED_LEVEL: Final = 1

#: the columns :func:`plan` reads of the runs it is handed, one row a run: its number, its rows and store bytes after
#: the change, and its newest time in seconds
HELD_COLUMNS: Final = ("run", "rows", "bytes", "at")


@dataclass(frozen=True, slots=True)
class Piece:
    """one store piece of a state: a range of run numbers, as the manifest names it.

    :ivar first: its lowest run number (the range's start: it may hold no row of that run)
    :ivar last: its highest run number (the range's end)
    :ivar rows: its rows
    :ivar bytes: its store file's bytes
    :ivar at: its newest run's time, in seconds: what judges it young or settled
    :ivar level: its tier level (the copy's merge hint)
    :ivar part: its name, the copy's tier of the range (``copy_parts.tier_part``)
    :ivar file: its file; None for a piece a plan writes and the writer has not named yet
    """

    first: int
    last: int
    rows: int
    bytes: int
    at: float
    level: int
    part: str
    file: str | None


@dataclass(frozen=True, slots=True)
class Reach:
    """which of a state's pieces a change reaches (step 1 of the rule): the fold reads these, applies the change and
    hands their runs to :func:`plan`.

    :ivar pieces: the state's pieces, lowest range first
    :ivar touched: the reached pieces' places in :attr:`pieces`, ascending
    :ivar ranges: each reached piece's range, widened by the gap or lower runs that joined it, in :attr:`touched`'s
        order
    """

    pieces: tuple[Piece, ...]
    touched: tuple[int, ...]
    ranges: tuple[tuple[int, int], ...]

    def read(self) -> tuple[Piece, ...]:
        """the pieces the fold reads for this change.

        :return: the reached pieces, lowest range first
        :rtype: tuple[Piece, ...]
        """
        return tuple(self.pieces[at] for at in self.touched)


@dataclass(frozen=True, slots=True)
class Written:
    """one piece a plan writes.

    :ivar piece: the piece (its ``file`` None: the writer names it)
    :ivar why: ``rewritten`` (a reached piece, or a cut of one), ``cut`` (new runs only) or ``merged``
    :ivar takes: the state's pieces whose rows it holds (their side pieces are read); none for new runs alone
    """

    piece: Piece
    why: Literal["rewritten", "cut", "merged"]
    takes: tuple[Piece, ...]


@dataclass(frozen=True, slots=True)
class PiecesPlan:
    """what one fold writes of one state, and what it names unchanged.

    :ivar kept: the pieces named unchanged (same file, same name), lowest range first
    :ivar written: the pieces written, lowest range first
    :ivar dropped: reached pieces left with no rows: named no more, nothing written for them
    :ivar merged_in: pieces the change did not reach that a merge takes: read whole besides the reached ones
    """

    kept: tuple[Piece, ...]
    written: tuple[Written, ...]
    dropped: tuple[Piece, ...]
    merged_in: tuple[Piece, ...]

    @property
    def pieces(self) -> tuple[Piece, ...]:
        """the state's pieces after the fold (kept and written), highest range first, as the manifest lists them.

        :return: the pieces
        :rtype: tuple[Piece, ...]
        """
        return tuple(
            sorted((*self.kept, *(one.piece for one in self.written)), key=lambda piece: piece.first, reverse=True)
        )

    @property
    def written_bytes(self) -> int:
        """the store bytes the plan writes.

        :return: the bytes
        :rtype: int
        """
        return sum(one.piece.bytes for one in self.written)


@dataclass(frozen=True, slots=True)
class _Draft:
    """a piece of the plan being made: either a state's piece kept as it is (``kept``) or one to write."""

    first: int
    last: int
    rows: int
    bytes: int
    at: float
    level: int
    why: Literal["kept", "rewritten", "cut", "merged"]
    takes: tuple[Piece, ...]
    kept: Piece | None


def _ints(values: Any) -> Any:
    """run numbers as a NumPy int64 array, from Arrow or NumPy, refusing nulls."""
    if isinstance(values, pa.ChunkedArray):
        values = values.combine_chunks()
    if isinstance(values, pa.Array):
        if values.null_count:
            raise ValueError("a run number is null")
        return values.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    return np.asarray(values, dtype=np.int64)


def _ordered(pieces: Sequence[Piece]) -> tuple[Piece, ...]:
    """the pieces lowest range first, refused when two ranges overlap (the copy refuses that too)."""
    ordered = tuple(sorted(pieces, key=lambda piece: piece.first))
    for lower, upper in zip(ordered, ordered[1:], strict=False):
        if upper.first <= lower.last:
            raise ValueError(f"pieces {lower.part} and {upper.part} overlap")
    if any(piece.first > piece.last for piece in ordered):
        raise ValueError("a piece's range runs backwards")
    return ordered


def reach(pieces: Sequence[Piece], runs: Any) -> Reach:
    """the pieces a change reaches, by run (step 1 of the rule).

    ``runs`` are every run the fold must read for this change: the change's own, the ones the keep rule lets go, the
    ones it asks to read, and the ones the newest index must read. A run inside a piece's range reaches that piece; a
    run above every piece reaches none (it is new); a run in a gap joins the piece just below it, and a run below the
    lowest piece joins the lowest, widening that piece's range, so ranges stay disjoint. A change with no run column
    reaches every piece: pass each piece's ``first``.

    :param pieces: the state's pieces, in any order
    :ptype pieces: Sequence[Piece]
    :param runs: the run numbers (Arrow or NumPy; repeats are fine)
    :ptype runs: Any
    :return: the reach
    :rtype: Reach
    :raises ValueError: when two pieces overlap, or a run is null
    """
    ordered = _ordered(pieces)
    numbers = np.unique(_ints(runs))
    if not ordered or not len(numbers):
        return Reach(ordered, (), ())
    firsts = np.fromiter((piece.first for piece in ordered), np.int64, len(ordered))
    lasts = np.fromiter((piece.last for piece in ordered), np.int64, len(ordered))
    held = numbers[numbers <= lasts[-1]]  # above every piece: new, reaching none
    # the piece whose range starts at or below each run (a gap run's is the piece below it); below the lowest: the lowest
    places = np.maximum(np.searchsorted(firsts, held, side="right") - 1, 0)
    lows, highs = firsts.copy(), lasts.copy()
    np.minimum.at(lows, places, held)
    np.maximum.at(highs, places, held)
    touched = np.unique(places)
    return Reach(
        ordered,
        tuple(int(at) for at in touched),
        tuple((int(lows[at]), int(highs[at])) for at in touched),
    )


def _groups(rows: Any, sizes: Any, cap: int) -> list[tuple[int, int]]:
    """consecutive runs cut oldest first into groups each filled to ``cap`` bytes and :data:`PIECE_ROWS` rows, a run
    never split (one over either alone is a group of its own): ``(start, end)`` places, end exclusive. One step a
    group, by cumulative sums, never a step a run."""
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


def _is_young(at: float, newest: float, young_seconds: float | None) -> bool:
    """whether a piece of this newest time is young in a state whose newest time is ``newest``."""
    if young_seconds is None:
        return at >= newest
    return at > newest - young_seconds


def _cap(young: bool) -> int:
    return YOUNG_PIECE_BYTES if young else SETTLED_PIECE_BYTES


def _cut(
    runs: Any,
    rows: Any,
    sizes: Any,
    times: Any,
    span: tuple[int, int] | None,
    own: int,
    level: int,
    cap: int,
    piece: Piece | None,
) -> list[_Draft]:
    """one reached piece's runs (the first ``own`` of them; any after are new runs joining it), or new runs alone
    (``piece`` None), cut by run into drafts. A reached piece's cuts cover its whole range (``span``), so a range
    neither shrinks nor leaves a gap: a piece neither cut nor widened keeps its name."""
    drafts: list[_Draft] = []  # function-local
    groups = _groups(rows, sizes, cap)
    for place, (start, end) in enumerate(groups):
        if span is None:
            first, last = int(runs[start]), int(runs[end - 1])
        else:
            first = span[0] if place == 0 else int(runs[start])
            last = int(runs[groups[place + 1][0]]) - 1 if place + 1 < len(groups) else max(span[1], int(runs[end - 1]))
        holds_own = piece is not None and start < own
        drafts.append(
            _Draft(
                first=first,
                last=last,
                rows=int(rows[start:end].sum()),
                bytes=int(sizes[start:end].sum()),
                at=float(times[start:end].max()),
                level=level if holds_own else YOUNG_LEVEL,
                why="rewritten" if holds_own else "cut",
                takes=(piece,) if holds_own and piece is not None else (),
                kept=None,
            )
        )
    return drafts


def _merged(drafts: list[_Draft], newest: float, young_seconds: float | None) -> list[_Draft]:
    """step 5: while a class holds :data:`SMALL_PIECES_MERGE_AT` or more small pieces, merge its oldest adjacent small
    ones whose sum fits its cap (two at least). Only small pieces of one class ever join; a big piece never does."""
    drafts = list(drafts)  # function-local, replaced in place as merges are made
    young = [_is_young(draft.at, newest, young_seconds) for draft in drafts]
    merging = True
    while merging:
        merging = False
        for kind in (True, False):
            cap = _cap(kind)
            small = [young[at] == kind and drafts[at].bytes < cap // 2 for at in range(len(drafts))]
            if sum(small) < SMALL_PIECES_MERGE_AT:
                continue
            for start in range(len(drafts) - 1):
                end, total_bytes, total_rows = start, 0, 0
                while (
                    end < len(drafts)
                    and small[end]
                    and total_bytes + drafts[end].bytes <= cap
                    and total_rows + drafts[end].rows <= PIECE_ROWS
                ):
                    total_bytes += drafts[end].bytes
                    total_rows += drafts[end].rows
                    end += 1
                if end - start < 2:
                    continue
                taken = drafts[start:end]
                takes = tuple(
                    dict.fromkeys(
                        piece for draft in taken for piece in ((draft.kept,) if draft.kept is not None else draft.takes)
                    )
                )
                drafts[start:end] = [
                    _Draft(
                        first=taken[0].first,
                        last=taken[-1].last,
                        rows=total_rows,
                        bytes=total_bytes,
                        at=max(draft.at for draft in taken),
                        level=YOUNG_LEVEL if kind else SETTLED_LEVEL,
                        why="merged",
                        takes=takes,
                        kept=None,
                    )
                ]
                young[start:end] = [kind]
                merging = True
                break
            if merging:
                break
    return drafts


def plan(scope_part: str, reached: Reach, held: pa.Table, young_seconds: float | None) -> PiecesPlan:
    """what one fold of one state writes (steps 3-5 of the rule), given what its change reached and the runs the
    fold now holds of them.

    :param scope_part: the state's part name (``copy_parts.part_name`` of its scope value): the pieces' names start
        with it
    :ptype scope_part: str
    :param reached: :func:`reach` of the change
    :ptype reached: Reach
    :param held: one row a run (:data:`HELD_COLUMNS`): every run the reached pieces hold after the change, and every
        new run, with its rows, store bytes and newest time in seconds. A run of no rows holds nothing (it is left
        out); a reached piece left with no run is dropped
    :ptype held: pa.Table
    :param young_seconds: the young horizon (the keep rule's ``young_seconds``); None for a table with no keep rule
    :ptype young_seconds: float | None
    :return: the plan
    :rtype: PiecesPlan
    :raises ValueError: when a run is held twice, or lies in no reached piece's range and is not new
    """
    pieces = reached.pieces
    runs = _ints(held.column("run"))
    order = np.argsort(runs, kind="stable")
    runs = runs[order]
    rows = _ints(held.column("rows"))[order]
    sizes = _ints(held.column("bytes"))[order]
    times = held.column("at").combine_chunks().to_numpy(zero_copy_only=False).astype(np.float64)[order]
    if len(runs) > 1 and bool((runs[1:] == runs[:-1]).any()):
        raise ValueError("a run is held twice")
    present = rows > 0
    runs, rows, sizes, times = runs[present], rows[present], sizes[present], times[present]
    top = pieces[-1].last if pieces else None
    # runs[new_from:] are new: above every piece (all of them, for a state of no piece yet)
    new_from = 0 if top is None else int(np.searchsorted(runs, top, side="right"))
    spans = [
        (int(np.searchsorted(runs, low, side="left")), int(np.searchsorted(runs, high, side="right")))
        for low, high in reached.ranges
    ]
    if sum(end - start for start, end in spans) != new_from:
        raise ValueError("a held run lies in no reached piece and is not new")
    touched = frozenset(reached.touched)
    untouched = [piece for at, piece in enumerate(pieces) if at not in touched]  # function-local
    # the state's newest time after the change: what judges each piece young or settled
    newest = max((piece.at for piece in untouched), default=-np.inf)
    if len(times):
        newest = max(newest, float(times.max()))
    drafts: list[_Draft] = [  # function-local
        _Draft(piece.first, piece.last, piece.rows, piece.bytes, piece.at, piece.level, "kept", (), piece)
        for piece in untouched
    ]
    dropped: list[Piece] = []  # function-local
    joined = False
    for (at, span), (start, end) in zip(zip(reached.touched, reached.ranges, strict=True), spans, strict=True):
        piece = pieces[at]
        if start == end:
            dropped.append(piece)
            continue
        young = _is_young(float(times[start:end].max()), newest, young_seconds)
        # the newest piece, rewritten anyway and young, takes the new runs while they fit under its cap (step 4)
        stop = len(runs) if at == len(pieces) - 1 and young else end
        joined = joined or stop > end
        drafts.extend(
            _cut(
                runs[start:stop],
                rows[start:stop],
                sizes[start:stop],
                times[start:stop],
                span,
                end - start,
                piece.level,
                _cap(young),
                piece,
            )
        )
    if not joined and new_from < len(runs):
        drafts.extend(
            _cut(
                runs[new_from:],
                rows[new_from:],
                sizes[new_from:],
                times[new_from:],
                None,
                0,
                YOUNG_LEVEL,
                YOUNG_PIECE_BYTES,
                None,
            )
        )
    drafts.sort(key=lambda draft: draft.first)
    drafts = _merged(drafts, newest, young_seconds)
    kept = tuple(draft.kept for draft in drafts if draft.kept is not None)
    written = tuple(
        Written(
            piece=Piece(
                first=draft.first,
                last=draft.last,
                rows=draft.rows,
                bytes=draft.bytes,
                at=draft.at,
                level=draft.level,
                part=tier_part(scope_part, draft.level, draft.first, draft.last),
                file=None,
            ),
            why=draft.why,  # type: ignore[arg-type]  # never "kept": those are the kept pieces
            takes=draft.takes,
        )
        for draft in drafts
        if draft.kept is None
    )
    merged_in = tuple(
        sorted(
            {piece for one in written if one.why == "merged" for piece in one.takes}.difference(reached.read()),
            key=lambda piece: piece.first,
        )
    )
    return PiecesPlan(kept=kept, written=written, dropped=tuple(dropped), merged_in=merged_in)
