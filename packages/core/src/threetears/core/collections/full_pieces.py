"""the stable cut of a per-run state's full into pieces (decision 59): a full is the previous full plus what was added.

**Why.** Run 15 (2026-12-07): when a copy asked the writer for a full, the fold rewrote every whole state of the table,
33-45 s per million rows, 8-11 minutes for ``lsf_projections`` at 10-12 million rows. Today's cut
(``volume_fulls._cut_pieces``) is made greedily from the newest run down, each piece named by its rank, and its size
grows with the state (``volume_fulls.piece_bytes``: the state over 8): one new run renames every piece, so every fold
writes every piece again. Here a piece is a fixed run range with a fixed size cap: a change writes only the pieces it
reaches, and every other piece keeps its file and its name. What a fold of one state costs then follows its change,
never the state's size.

**The rule** (build plan ``build-plan-full-is-previous-plus-added.md``, section A, as the shared planner
``run_pieces`` changed it: ``design-copy-writes-only-what-changed.md`` section 4, owner rulings of 2026-12-07). One
fold of one state:

1. :func:`reach` maps the change's runs, the runs the keep rule lets go and any runs it asks to read to the pieces
   holding them. A run a piece holds reaches that piece; **a run no piece holds reaches none: it is new, whatever its
   number** (below the lowest piece, in a gap, or above the highest). A run lives in one piece only (refused
   otherwise). Run 16 (2026-12-07) is why: a run below the lowest piece used to join it, so in a newest-first
   backfill each fold rewrote every touched state's lowest piece, up to its cap (24 MiB settled), to add one older
   run (``diagnosis-copy-apply-rewrites-unchanged-rows-run16-2026-12-07.md`` section 5).
2. The fold reads the reached (touched) pieces, applies the change, and hands :func:`plan` each of their runs' rows,
   bytes and newest time after it, plus the new runs'.
3. :func:`plan` rewrites each touched piece with its own range and level, so its name stays. A piece left with no
   rows is named no more and nothing is written for it. A rewritten piece over its class's cap is cut by run, oldest
   first (``run_pieces.arrival_cut``); a run is never split (one larger than the cap alone is a piece of its own).
4. New runs above every piece join the newest piece when it is rewritten anyway and young (for lsf_projections the
   holding rule drops the previous run's figures there), while they fit under its cap, at no extra read. Every other
   new run is cut into new pieces of its own (``run_pieces.arrival_cut``): no held piece is opened to take it.
5. Small pieces merge by the shared band rule (``run_pieces.merges``, one rule for the copy and the writer): when one
   (class, band) holds :data:`SMALL_PIECES_MERGE_AT` or more pieces under half their class's cap, its oldest by
   newest time merge into one, fewer when a cap binds (by range, its small pieces side by side: ``_apart``). A merge
   reads and writes only those small pieces; a full piece never takes part. By band, a row is rewritten once per
   band it climbs, whatever the arrival size; the old rule (merge the oldest adjacent small pieces whose sum fits)
   took a growing small piece again and again. By count only, never on a clock. A fold makes one merge at most, the
   fullest (class, band)'s it can make; any other waits for the state's next fold, so what a fold writes stays its
   change plus one class's cap of merge.

**Two ways a piece holds runs** (:attr:`Reach.by_runs`). By range (today's readers: ``volume_fulls.pieces_of`` gives
no run list, and the piece writer, the newest flags and the fold's ``held`` reader find a run's piece by its range): a
piece holds every run in its range, so the plan keeps ranges apart: new runs are cut per gap between pieces and in run
order, and a merge takes small pieces lying side by side. By run list (``Piece.runs``, the list each
piece carries in its footer, ``copy_parts.run_list_of``): a piece holds the runs its list names, ranges may overlap,
new runs are cut by time, and every merge the band rule names is made. The fold moves to run lists when its readers do
(order C11); until then nothing here writes an overlapping range.

**Young and settled.** A piece is young when its newest run's time (``at``) lies within the young horizon of the
state's newest time (``H``, the product's keep rule's ``young_seconds``: for lsf_projections 120 + 60 min =
10,800 s, its County thinning's first tier being 60 minutes; for lsf_feed_race and lsf_feed_county 8,100 s; for the
30-minute window feeds 1,800 s), else settled (``run_pieces.shapes``). Young pieces are what the keep rule still
thins, so they are kept small (a thinning step rewrites them); settled ones change rarely, so they may be bigger and
fewer. A table with no keep rule has no horizon: its newest piece is young and every other settled. The class is
judged each fold from ``at``, never from a name: a piece nothing touches keeps its file, name and level forever, even
as it ages.

**Names.** A piece is the copy's tier of its range (``copy_parts.tier_part``), or, with the fold's ``seq``, a marked
tier (``-w<seq>.<ordinal>``), so two pieces of one range keep two names. Its level is only the copy's merge hint: 0 for
pieces cut from new runs or merged young, 1 for pieces merged settled; a rewritten piece keeps its own.

**Two calls, for the fold's builder.** The fold calls :func:`reach` with every run it must read (the change's, the
ones let go, the ones the keep rule or the newest index asks for), reads :meth:`Reach.read` (those pieces' side
files only), applies the change, then calls :func:`plan` with each held run of the reached pieces and each new run:
its rows, store bytes and newest time after the change. It is two calls because a rewritten piece over its cap is cut
by run, never splitting one, and only the fold knows each run's size after the change, once it has read them.

**What a fold writes**, from the rule: its change; the rows still held in the run range thinning reached (the band,
as wide as the time since the state's last fold); at most three young caps of other rows (the piece at each edge of
the band, and the newest piece, which new runs fill only up to its cap); and at most one merge (one class's cap).
None of it grows with the state (``test_full_pieces``: the same change writes the same bytes in a state ten times
bigger).

Pure: no file is read or written here. Runs are Arrow or NumPy arrays, never a Python object per row or per run; one
small immutable object per piece. The caps and the merge count live in ``run_pieces``, the shared planner, and are
named here too.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

import numpy as np
import pyarrow as pa

from threetears.core.collections.copy_parts import RUN_LIST_SCHEMA, tier_part, united_run_lists
from threetears.core.collections.run_pieces import (
    HELD_COLUMNS,
    PIECE_ROWS,
    SETTLED_PIECE_BYTES,
    SMALL_PIECES_MERGE_AT,
    YOUNG_PIECE_BYTES,
    Merge,
    arrival_cut,
    merges,
    shapes,
)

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

#: a piece's level when cut from new runs or merged young (the copy's merge hint, ``copy_parts.tier_part``)
YOUNG_LEVEL: Final = 0

#: a piece's level when merged settled
SETTLED_LEVEL: Final = 1


@dataclass(frozen=True, slots=True)
class Piece:
    """one store piece of a state: a range of run numbers, as the manifest names it, and the runs it holds.

    :ivar first: its lowest run number (the range's start: it may hold no row of that run)
    :ivar last: its highest run number (the range's end)
    :ivar rows: its rows
    :ivar bytes: its store file's bytes
    :ivar at: its newest run's time, in seconds: what judges it young or settled
    :ivar level: its tier level (the copy's merge hint)
    :ivar part: its name, the copy's tier of the range (``copy_parts.tier_part``)
    :ivar file: its file; None for a piece a plan writes and the writer has not named yet
    :ivar runs: its run list (``copy_parts.RUN_LIST_SCHEMA``: run, rows, newest time), read-only; None for a piece
        whose list is not known (read by range). Not part of the piece's identity
    """

    first: int
    last: int
    rows: int
    bytes: int
    at: float
    level: int
    part: str
    file: str | None
    runs: pa.Table | None = field(default=None, compare=False, hash=False)


@dataclass(frozen=True, slots=True)
class Reach:
    """which of a state's pieces a change reaches (step 1 of the rule): the fold reads these, applies the change and
    hands their runs to :func:`plan`.

    :ivar pieces: the state's pieces, lowest range first
    :ivar touched: the reached pieces' places in :attr:`pieces`, ascending
    :ivar ranges: each reached piece's own range, in :attr:`touched`'s order
    :ivar by_runs: whether a piece holds the runs its run list names (ranges may overlap), or every run in its range
    """

    pieces: tuple[Piece, ...]
    touched: tuple[int, ...]
    ranges: tuple[tuple[int, int], ...]
    by_runs: bool = False

    def read(self) -> tuple[Piece, ...]:
        """the pieces the fold reads for this change.

        :return: the reached pieces, lowest range first
        :rtype: tuple[Piece, ...]
        """
        return tuple(self.pieces[at] for at in self.touched)


@dataclass(frozen=True, slots=True)
class Written:
    """one piece a plan writes.

    :ivar piece: the piece (its ``file`` None: the writer names it; its ``runs`` the runs the plan put in it, None when
        a merge takes a piece whose list is not known)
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


@dataclass(frozen=True, slots=True, eq=False)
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
    runs: pa.Table | None


def _ints(values: Any) -> Any:
    """run numbers as a NumPy int64 array, from Arrow or NumPy, refusing nulls."""
    if isinstance(values, pa.ChunkedArray):
        values = values.combine_chunks()
    if isinstance(values, pa.Array):
        if values.null_count:
            raise ValueError("a run number is null")
        return values.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    return np.asarray(values, dtype=np.int64)


def _ordered(pieces: Sequence[Piece], by_runs: bool) -> tuple[Piece, ...]:
    """the pieces lowest range first (ranges may overlap: a piece's runs are found by :func:`_holders`), refused when
    a range runs backwards, or, read by run list, a piece has none."""
    ordered = tuple(sorted(pieces, key=lambda piece: piece.first))
    if any(piece.first > piece.last for piece in ordered):
        raise ValueError("a piece's range runs backwards")
    if by_runs:
        missing = [piece.part for piece in ordered if piece.runs is None]
        if missing:
            raise ValueError(f"pieces read by run list carry none: {missing}")
    return ordered


def _holders(pieces: Sequence[Piece], numbers: Any, by_runs: bool) -> Any:
    """per run, the place of the piece holding it (its run list names it, or, by range, its range holds it), or -1
    for a run no piece holds. One NumPy step a piece, never a step a run.

    :raises ValueError: when two pieces hold one run: the writer keeps a run in one piece, so a fold's per-run sizes
        place every run's rows
    """
    holder = np.full(len(numbers), -1, np.int64)
    for at, piece in enumerate(pieces):
        if by_runs:
            inside = np.isin(numbers, _ints(piece.runs.column("run")))  # type: ignore[union-attr]  # _ordered checked
        else:
            inside = (numbers >= piece.first) & (numbers <= piece.last)
        twice = inside & (holder >= 0)
        if bool(twice.any()):
            other = pieces[int(holder[np.flatnonzero(twice)[0]])]
            raise ValueError(f"pieces {other.part} and {piece.part} both hold run {int(numbers[twice][0])}")
        holder[inside] = at
    return holder


def reach(pieces: Sequence[Piece], runs: Any, *, by_runs: bool = False) -> Reach:
    """the pieces a change reaches, by run (step 1 of the rule).

    ``runs`` are every run the fold must read for this change: the change's own, the ones the keep rule lets go, the
    ones it asks to read, and the ones the newest index must read. A run a piece holds reaches that piece; a run no
    piece holds reaches none (it is new: :func:`plan` puts it in a new piece, whatever its number). A change with no
    run column reaches every piece: pass each piece's runs (by range, each piece's ``first`` is enough).

    :param pieces: the state's pieces, in any order
    :ptype pieces: Sequence[Piece]
    :param runs: the run numbers (Arrow or NumPy; repeats are fine)
    :ptype runs: Any
    :param by_runs: a piece holds the runs its run list (``Piece.runs``) names, and ranges may overlap; by default a
        piece holds every run in its range, as today's readers find them
    :ptype by_runs: bool
    :return: the reach
    :rtype: Reach
    :raises ValueError: when two pieces hold one run asked, a range runs backwards, a run is null, or (by run list) a
        piece carries no list
    """
    ordered = _ordered(pieces, by_runs)
    numbers = np.unique(_ints(runs))
    if not ordered or not len(numbers):
        return Reach(ordered, (), (), by_runs)
    holder = _holders(ordered, numbers, by_runs)
    touched = np.unique(holder[holder >= 0])
    return Reach(
        ordered,
        tuple(int(at) for at in touched),
        tuple((ordered[int(at)].first, ordered[int(at)].last) for at in touched),
        by_runs,
    )


@dataclass(frozen=True, slots=True)
class _Runs:
    """the runs a fold holds after its change, by run ascending (function-local, read-only)."""

    run: Any
    rows: Any
    bytes: Any
    at: Any

    def list_of(self, places: Any) -> pa.Table:
        """the run list of the runs at ``places`` (``copy_parts.RUN_LIST_SCHEMA``)."""
        return pa.table(
            {
                "run": pa.array(self.run[places], pa.int64()),
                "rows": pa.array(self.rows[places], pa.int64()),
                "at": pa.array(self.at[places], pa.float64()),
            },
            schema=RUN_LIST_SCHEMA,
        )


def _groups(held: _Runs, places: Any, newest: float, young_seconds: float | None, by_run: bool) -> list[Any]:
    """runs (their ``places``, ascending by run) cut into pieces by the shared cut (``run_pieces.arrival_cut``):
    oldest first, settled runs into settled caps and young ones into young caps, a run never split. ``by_run`` keeps
    the cut in run order (each run timed as the newest up to it), so the pieces' ranges stay apart; else by time.

    With no young horizon (a table with no keep rule) the runs are cut as one class, the class of the newest among
    them: the shared rule's "the newest part is young, the rest settled" judges a piece, and judged per run it would
    leave the newest run of every change of several runs a piece of its own (a seed of 40 runs cut 12, 12, 12, 3 and
    1 instead of 12, 12, 12 and 4).

    :return: each piece's runs (places), lowest run first within each, pieces by their lowest run
    """
    times = held.at[places]
    if young_seconds is None:
        times = np.full(len(places), float(times.max()))
    elif by_run:
        times = np.maximum.accumulate(times)
    cut = arrival_cut(
        pa.table(
            {
                HELD_COLUMNS[0]: pa.array(held.run[places], pa.int64()),
                HELD_COLUMNS[1]: pa.array(held.rows[places], pa.int64()),
                HELD_COLUMNS[2]: pa.array(held.bytes[places], pa.int64()),
                HELD_COLUMNS[3]: pa.array(times, pa.float64()),
            }
        ),
        newest,
        young_seconds,
    )
    group = np.asarray(cut.group, np.int64)
    found = [places[group == part] for part in range(len(cut.rows))]  # function-local: one array a piece
    return sorted(found, key=lambda one: int(held.run[one[0]]))


def _draft(
    held: _Runs,
    places: Any,
    first: int,
    last: int,
    level: int,
    why: Literal["rewritten", "cut"],
    piece: Piece | None,
) -> _Draft:
    """one piece to write of the held runs at ``places``."""
    return _Draft(
        first=first,
        last=last,
        rows=int(held.rows[places].sum()),
        bytes=int(held.bytes[places].sum()),
        at=float(held.at[places].max()),
        level=level,
        why=why,
        takes=(piece,) if piece is not None else (),
        kept=None,
        runs=held.list_of(places),
    )


def _rewritten(
    held: _Runs,
    own: Any,
    joined: Any,
    piece: Piece,
    young: bool,
    newest: float,
    young_seconds: float | None,
) -> list[_Draft]:
    """a reached piece's runs after the change (``own``), with any new runs joining it (``joined``, step 4), as
    drafts. One draft of the piece's own range, so its name, while it fits its class's cap; else cut by run, the cuts
    covering its whole range (it neither shrinks nor leaves a gap), each cut holding none of its own runs a new piece
    (``cut``)."""
    places = np.concatenate([own, joined])
    rows, size = int(held.rows[places].sum()), int(held.bytes[places].sum())
    cap = YOUNG_PIECE_BYTES if young else SETTLED_PIECE_BYTES
    if not len(joined) and size <= cap and rows <= PIECE_ROWS:
        return [_draft(held, places, piece.first, piece.last, piece.level, "rewritten", piece)]
    groups = _groups(held, places, newest, young_seconds, by_run=True)
    ownset = np.zeros(len(held.run), bool)
    ownset[own] = True
    drafts: list[_Draft] = []  # function-local
    for place, group in enumerate(groups):
        first = piece.first if place == 0 else int(held.run[group[0]])
        last = (
            int(held.run[groups[place + 1][0]]) - 1
            if place + 1 < len(groups)
            else max(piece.last, int(held.run[group[-1]]))
        )
        holds_own = bool(ownset[group].any())
        drafts.append(
            _draft(
                held,
                group,
                first,
                last,
                piece.level if holds_own else YOUNG_LEVEL,
                "rewritten" if holds_own else "cut",
                piece if holds_own else None,
            )
        )
    return drafts


def _new(
    held: _Runs, places: Any, pieces: Sequence[Piece], newest: float, young_seconds: float | None, by_runs: bool
) -> list[_Draft]:
    """new runs (held by no piece) cut into new pieces of their own. By range, per gap between the state's pieces and
    in run order, so no new range covers a held piece or another new one; by run list, all at once by time."""
    if not len(places):
        return []
    if by_runs:
        parts = [places]
    else:
        firsts = np.fromiter((piece.first for piece in pieces), np.int64, len(pieces))
        gap = np.searchsorted(firsts, held.run[places], side="right")
        edges = np.flatnonzero(gap[1:] != gap[:-1]) + 1
        parts = np.split(places, edges)
    drafts: list[_Draft] = []  # function-local
    for part in parts:
        for group in _groups(held, part, newest, young_seconds, by_run=not by_runs):
            drafts.append(
                _draft(held, group, int(held.run[group].min()), int(held.run[group].max()), YOUNG_LEVEL, "cut", None)
            )
    return drafts


def _apart(merge: Merge, drafts: Sequence[_Draft], small: Any, young: Any, band: Any) -> Any:
    """by range, the drafts a merge of the band rule's takes so that its merged range covers no piece outside it.

    The band rule picks a (class, band)'s oldest parts by age, not by place, so by range their joined range may cover
    other pieces: in an in-order night a band's oldest pieces lie between another band's, and a lone small piece may
    lie between two big ones (the cut of a rewritten piece over its cap, a run in a gap). So: the small pieces of the
    merge's (class, band) taken side by side in range order, :data:`SMALL_PIECES_MERGE_AT` of them, else three, else
    two (the oldest such first), each with the pieces between them, when every piece between is small and of the
    merge's class and the whole fits the class's cap (bytes and :data:`PIECE_ROWS`). None when no two can be taken.

    Measured 2026-12-07 on ``test_full_pieces``' six-hour night (lsf_projections at run 15's shape, 51 states):
    with the band rule's parts alone (a merge covering another piece waits) no settled merge was ever made, 20 small
    settled pieces a state, 514 store files at six hours; with small neighbours of one band only, 454 files and 20 in
    a state (the copy's merge threshold); as here, 418 files at six hours (446 at most, at 324 minutes) and at most 19
    in a state. Today's cut gives 368 and the old merge rule (step 5) gave 356 and 17 in a state: the band rule holds
    up to 3 small pieces a (class, band) where step 5 held 3 a class, the price of never rewriting a growing small
    piece again and again and of never rewriting the lowest piece to take an older run. Run 15's own window (148
    minutes) is unchanged: 239 files, 12 in a state, no merge.

    **Retires with order C11** (the fold's readers find a piece's runs by its run list): ranges may then overlap and
    every merge is made as the band rule names it.
    """
    cap = YOUNG_PIECE_BYTES if merge.young else SETTLED_PIECE_BYTES
    firsts = np.fromiter((draft.first for draft in drafts), np.int64, len(drafts))
    lasts = np.fromiter((draft.last for draft in drafts), np.int64, len(drafts))
    sizes = np.fromiter((draft.bytes for draft in drafts), np.int64, len(drafts))
    rows = np.fromiter((draft.rows for draft in drafts), np.int64, len(drafts))
    ages = np.fromiter((draft.at for draft in drafts), np.float64, len(drafts))
    # drafts are lowest range first: the (class, band)'s small pieces in range order
    placed = np.flatnonzero(small & (young == merge.young) & (band == merge.band))
    for width in range(min(len(placed), SMALL_PIECES_MERGE_AT), 1, -1):
        windows = [placed[start : start + width] for start in range(len(placed) - width + 1)]
        for window in sorted(windows, key=lambda one: float(ages[one].min())):
            low, high = int(firsts[window].min()), int(lasts[window].max())
            between = np.flatnonzero((firsts <= high) & (lasts >= low))
            if (
                small[between].all()
                and (young[between] == merge.young).all()
                and int(sizes[between].sum()) <= cap
                and int(rows[between].sum()) <= PIECE_ROWS
            ):
                return between
    return None


def _merged(drafts: list[_Draft], young_seconds: float | None, by_runs: bool) -> list[_Draft]:
    """step 5: the first merge the shared band rule names now (``run_pieces.merges``) that can be made.

    **One merge a fold.** A fold's write stays its change plus one class's cap of merge; a merge due in another
    (class, band) is made at the state's next fold (a fold with no new data makes it too).

    **By range** (the readers find a run's piece by its range, so ranges must stay apart) a merge takes small pieces of
    its (class, band) side by side with any small pieces of its class between them (:func:`_apart`, retiring with
    order C11, where the measured file counts are); none such, it waits. By run list, ranges may overlap and a merge
    is made as the rule names it.
    """
    if len(drafts) < SMALL_PIECES_MERGE_AT:
        return drafts
    parts = pa.table(
        {
            "rows": pa.array([draft.rows for draft in drafts], pa.int64()),
            "bytes": pa.array([draft.bytes for draft in drafts], pa.int64()),
            "at": pa.array([draft.at for draft in drafts], pa.float64()),
        }
    )
    due = merges(parts, young_seconds, None)
    if not due:
        return drafts
    shaped = shapes(parts, young_seconds, None)
    young = np.asarray(shaped.column("young").to_numpy(zero_copy_only=False), bool)
    small = ~np.asarray(shaped.column("full").to_numpy(zero_copy_only=False), bool)
    band = np.asarray(shaped.column("band").to_numpy(zero_copy_only=False), np.int64)
    # the fullest (class, band) first: one merge a fold, so the band furthest over the count goes first
    waiting = {
        (merge.young, merge.band): int((small & (young == merge.young) & (band == merge.band)).sum()) for merge in due
    }
    for merge in sorted(due, key=lambda one: -waiting[(one.young, one.band)]):
        members = np.asarray(merge.parts, np.int64) if by_runs else _apart(merge, drafts, small, young, band)
        if members is None:
            continue
        taken = [drafts[int(at)] for at in members]
        takes = tuple(
            dict.fromkeys(
                piece for draft in taken for piece in ((draft.kept,) if draft.kept is not None else draft.takes)
            )
        )
        lists = [draft.runs for draft in taken]
        merged = _Draft(
            first=min(draft.first for draft in taken),
            last=max(draft.last for draft in taken),
            rows=sum(draft.rows for draft in taken),
            bytes=sum(draft.bytes for draft in taken),
            at=max(draft.at for draft in taken),
            level=YOUNG_LEVEL if merge.young else SETTLED_LEVEL,
            why="merged",
            takes=takes,
            kept=None,
            runs=None
            if any(one is None for one in lists)
            else united_run_lists([one for one in lists if one is not None]),
        )
        gone = {int(at) for at in members}  # function-local: a few places
        return sorted([*(draft for at, draft in enumerate(drafts) if at not in gone), merged], key=lambda d: d.first)
    return drafts


def plan(
    scope_part: str, reached: Reach, held: pa.Table, young_seconds: float | None, *, seq: int | None = None
) -> PiecesPlan:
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
    :param seq: the fold's number: each written piece is then named a marked tier (``-w<seq>.<ordinal>``,
        ``copy_parts.tier_part``); None names it the tier of its range, as today
    :ptype seq: int | None
    :return: the plan
    :rtype: PiecesPlan
    :raises ValueError: when a run is held twice, or lies in a piece the change did not reach
    """
    pieces = reached.pieces
    runs = _ints(held.column("run"))
    order = np.argsort(runs, kind="stable")
    runs = runs[order]
    if len(runs) > 1 and bool((runs[1:] == runs[:-1]).any()):
        raise ValueError("a run is held twice")
    rows = _ints(held.column("rows"))[order]
    sizes = _ints(held.column("bytes"))[order]
    times = held.column("at").combine_chunks().to_numpy(zero_copy_only=False).astype(np.float64)[order]
    present = rows > 0
    state = _Runs(run=runs[present], rows=rows[present], bytes=sizes[present], at=times[present])
    holder = _holders(pieces, state.run, reached.by_runs)
    touched = frozenset(reached.touched)
    if any(int(at) not in touched for at in np.unique(holder[holder >= 0])):
        raise ValueError("a held run lies in a piece the change did not reach")
    untouched = [piece for at, piece in enumerate(pieces) if at not in touched]  # function-local
    # the state's newest time after the change: what judges each piece young or settled
    newest = max((piece.at for piece in untouched), default=-np.inf)
    if len(state.at):
        newest = max(newest, float(state.at.max()))
    live = [at for at in reached.touched if bool((holder == at).any())]  # function-local: reached pieces left rows
    # each live reached piece's class, judged by the shared rule among the state's pieces after the change
    young = (
        np.asarray(
            shapes(
                pa.table(
                    {
                        "rows": pa.array([int(state.rows[holder == at].sum()) for at in live] + [0], pa.int64()),
                        "bytes": pa.array([int(state.bytes[holder == at].sum()) for at in live] + [0], pa.int64()),
                        "at": pa.array([float(state.at[holder == at].max()) for at in live] + [newest], pa.float64()),
                    }
                ),
                young_seconds,
                None,
            )
            .column("young")
            .to_numpy(zero_copy_only=False),
            bool,
        )[:-1]
        if live
        else np.zeros(0, bool)
    )
    new = np.flatnonzero(holder < 0)
    # step 4: new runs above every piece join the newest piece while it is rewritten anyway and young
    top = max(range(len(pieces)), key=lambda at: (pieces[at].last, pieces[at].first)) if pieces else None
    joined = np.zeros(0, np.int64)
    if top is not None and top in live and bool(young[live.index(top)]):
        joined = new[state.run[new] > pieces[top].last]
        new = new[state.run[new] <= pieces[top].last]
    drafts: list[_Draft] = [  # function-local
        _Draft(piece.first, piece.last, piece.rows, piece.bytes, piece.at, piece.level, "kept", (), piece, piece.runs)
        for piece in untouched
    ]
    dropped = tuple(pieces[at] for at in reached.touched if at not in live)
    for place, at in enumerate(live):
        drafts.extend(
            _rewritten(
                state,
                np.flatnonzero(holder == at),
                joined if at == top else np.zeros(0, np.int64),
                pieces[at],
                bool(young[place]),
                newest,
                young_seconds,
            )
        )
    drafts.extend(_new(state, new, pieces, newest, young_seconds, reached.by_runs))
    drafts.sort(key=lambda draft: draft.first)
    drafts = _merged(drafts, young_seconds, reached.by_runs)
    kept = tuple(draft.kept for draft in drafts if draft.kept is not None)
    fresh = [draft for draft in drafts if draft.kept is None]  # function-local
    written = tuple(
        Written(
            piece=Piece(
                first=draft.first,
                last=draft.last,
                rows=draft.rows,
                bytes=draft.bytes,
                at=draft.at,
                level=draft.level,
                part=(
                    tier_part(scope_part, draft.level, draft.first, draft.last)
                    if seq is None
                    else tier_part(
                        scope_part, draft.level, draft.first, draft.last, origin="w", seq=seq, ordinal=ordinal
                    )
                ),
                file=None,
                runs=draft.runs,
            ),
            why=draft.why,  # type: ignore[arg-type]  # never "kept": those are the kept pieces
            takes=draft.takes,
        )
        for ordinal, draft in enumerate(fresh)
    )
    merged_in = tuple(
        sorted(
            {piece for one in written if one.why == "merged" for piece in one.takes}.difference(reached.read()),
            key=lambda piece: piece.first,
        )
    )
    return PiecesPlan(kept=kept, written=written, dropped=dropped, merged_in=merged_in)
