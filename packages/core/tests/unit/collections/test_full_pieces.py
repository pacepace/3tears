"""The stable cut of a per-run state's full into pieces (:mod:`threetears.core.collections.full_pieces`, decision 59):
a full is the previous full plus what was added.

The contract this pins (build plan ``build-plan-full-is-previous-plus-added.md``, section A):

- over any sequence of changes, a state's pieces have disjoint run ranges, every held run lies in exactly one, and
  each piece's rows and bytes are its runs' (the copy refuses overlapping tiers, ``shared_copy._adds_apart``);
- a new run leaves every other piece unchanged, file and name (today ``volume_fulls._cut_pieces`` renames them all);
- a run no piece holds (in a gap, below the lowest piece) is a new piece of its own, and ranges stay disjoint while
  the readers find runs by range (owner ruling 2026-12-07; it used to join the piece below it);
- a rewritten piece over its cap is cut by run, a run never split;
- merges take only small pieces of one class, never a big one;
- a piece emptied by drops leaves the plan with nothing written;
- at run 15's size (51 states growing to ~12M rows, 20-40 runs a state each load, thinning keeping ~25% past 2 h) the
  table holds no more store files than today's cut gives (12 at most in a state, measured), and a fold writes at most its change
  plus the band thinning reached and three young caps (plus one merge), the same bytes in a state ten times bigger;
  over six hours no state reaches the copy's merge threshold; planning 51 states takes under 50 ms.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.collections.copy_follower import START_SEGMENT_ROWS
from threetears.core.collections.copy_parts import TIER_BYTES, TIER_MERGE_AT, tier_of, tier_part
from threetears.core.collections.full_pieces import (
    SETTLED_LEVEL,
    YOUNG_LEVEL,
    Piece,
    PiecesPlan,
    Reach,
    plan,
    reach,
)
from threetears.core.collections.run_pieces import (
    PIECE_ROWS,
    SETTLED_PIECE_BYTES,
    SMALL_PIECES_MERGE_AT,
    YOUNG_PIECE_BYTES,
    shapes,
)
from threetears.core.collections.volume_fulls import piece_bytes
from threetears.core.testing.calibrate import best_cpu_seconds
from threetears.core.testing.host_factor import HostFactor, limit_for

_SCOPE = "TX"
_MIB = 1 << 20


def _piece(first: int, last: int, size: int, at: float, *, rows: int | None = None, level: int = 0) -> Piece:
    return Piece(
        first=first,
        last=last,
        rows=size // 120 if rows is None else rows,
        bytes=size,
        at=at,
        level=level,
        part=tier_part(_SCOPE, level, first, last),
        file=f"pieces/{first}-{last}-{level}.arrow",
    )


def _held(runs: Any, rows: Any, sizes: Any, times: Any) -> pa.Table:
    return pa.table(
        {
            "run": pa.array(np.asarray(runs, np.int64)),
            "rows": pa.array(np.asarray(rows, np.int64)),
            "bytes": pa.array(np.asarray(sizes, np.int64)),
            "at": pa.array(np.asarray(times, np.float64)),
        }
    )


@dataclass
class _State:
    """the test's oracle of one state: its runs (NumPy, ascending) and its pieces as the plans left them."""

    runs: Any = field(default_factory=lambda: np.zeros(0, np.int64))
    rows: Any = field(default_factory=lambda: np.zeros(0, np.int64))
    sizes: Any = field(default_factory=lambda: np.zeros(0, np.int64))
    times: Any = field(default_factory=lambda: np.zeros(0, np.float64))
    pieces: tuple[Piece, ...] = ()
    written: int = 0  # files named so far, for unique file names

    def fold(self, change: pa.Table, let_go: Any, young_seconds: float | None) -> PiecesPlan:
        """apply a change (each changed run's rows, bytes and time after it; 0 rows empties it) and let runs go, then
        plan the state's pieces as the fold would and take them."""
        changed = np.asarray(change.column("run").to_numpy(), np.int64)
        gone = np.concatenate([changed, np.asarray(let_go, np.int64)])
        stays = ~np.isin(self.runs, gone)
        live = np.asarray(change.column("rows").to_numpy()) > 0
        self.runs = np.concatenate([self.runs[stays], changed[live]])
        self.rows = np.concatenate([self.rows[stays], change.column("rows").to_numpy()[live]])
        self.sizes = np.concatenate([self.sizes[stays], change.column("bytes").to_numpy()[live]])
        self.times = np.concatenate([self.times[stays], change.column("at").to_numpy()[live]])
        order = np.argsort(self.runs)
        self.runs, self.rows, self.sizes, self.times = (
            self.runs[order],
            self.rows[order],
            self.sizes[order],
            self.times[order],
        )
        reached = reach(self.pieces, gone)
        taken = _handed(self.runs, reached)
        made = plan(
            _SCOPE,
            reached,
            _held(self.runs[taken], self.rows[taken], self.sizes[taken], self.times[taken]),
            young_seconds,
        )
        named = []
        for one in made.written:
            self.written += 1
            named.append(_named(one.piece, f"pieces/new-{self.written}.arrow"))
        self.pieces = (*made.kept, *named)
        return made


def _handed(runs: Any, reached: Reach) -> Any:
    """the runs a fold hands the planner: every run of a piece the change reached, and every run no piece holds (new,
    whatever its number); never a run of a piece the change did not reach."""
    untouched = [piece for at, piece in enumerate(reached.pieces) if at not in reached.touched]
    taken = np.ones(len(runs), bool)
    for piece in untouched:
        taken &= ~((runs >= piece.first) & (runs <= piece.last))
    return taken


def _named(piece: Piece, file: str) -> Piece:
    return Piece(piece.first, piece.last, piece.rows, piece.bytes, piece.at, piece.level, piece.part, file)


def _holds(state: _State, before: tuple[Piece, ...], made: PiecesPlan) -> None:
    """the invariants every plan keeps: ranges disjoint, every run in exactly one piece, rows and bytes summed equal,
    no empty piece, names the copy's tiers of their ranges, kept pieces the state's own unchanged."""
    pieces = sorted(state.pieces, key=lambda piece: piece.first)
    firsts = np.array([piece.first for piece in pieces], np.int64)
    lasts = np.array([piece.last for piece in pieces], np.int64)
    assert (firsts <= lasts).all()
    assert (firsts[1:] > lasts[:-1]).all(), f"ranges overlap: {[(p.first, p.last) for p in pieces]}"
    where = np.searchsorted(firsts, state.runs, side="right") - 1
    assert (where >= 0).all() and (state.runs <= lasts[where]).all(), "a held run lies in no piece"
    rows = np.bincount(where, weights=state.rows, minlength=len(pieces))
    sizes = np.bincount(where, weights=state.sizes, minlength=len(pieces))
    assert [int(n) for n in rows] == [piece.rows for piece in pieces]
    assert [int(n) for n in sizes] == [piece.bytes for piece in pieces]
    assert sum(piece.rows for piece in pieces) == int(state.rows.sum())
    assert all(piece.rows > 0 for piece in pieces)
    for piece in pieces:
        assert tier_of(piece.part) == (_SCOPE, piece.level, piece.first, piece.last)
    assert set(made.kept) <= set(before), "a kept piece is not one the state held"
    assert not set(made.dropped) & set(made.kept)


class TestInvariantsOverRandomChanges:
    @pytest.mark.parametrize("seed", range(24))
    def test_ranges_stay_disjoint_every_run_is_covered_once_and_rows_sum_equal(self, seed: int) -> None:
        """Flips if any sequence of changes (new runs, gap and out-of-order runs, runs below the lowest piece, changed
        and emptied runs, runs let go) leaves two pieces overlapping, a run in no piece or two, a piece's rows or
        bytes not its runs', or a kept piece other than one the state held."""
        rng = np.random.default_rng(seed)
        young = (None, 1_800.0, 8_100.0)[seed % 3]
        state = _State()
        clock = 0.0
        top = 1_000
        for _step in range(60):
            clock += float(rng.uniform(30, 600))
            parts = []
            fresh = int(rng.integers(0, 12))
            if fresh:
                parts.append(top + 10 * np.arange(1, fresh + 1))
                top += 10 * fresh
            if len(state.runs) and rng.random() < 0.4:
                # gap or out-of-order runs: numbers between or below the held ones, never held
                odd = rng.integers(int(state.runs.min()) - 50, int(state.runs.max()), size=int(rng.integers(1, 4)))
                parts.append(odd[~np.isin(odd, state.runs)])
            changed_old = np.zeros(0, np.int64)
            if len(state.runs) and rng.random() < 0.5:
                changed_old = rng.choice(state.runs, size=min(len(state.runs), int(rng.integers(1, 4))), replace=False)
                parts.append(changed_old)
            runs = np.unique(np.concatenate(parts)) if parts else np.zeros(0, np.int64)
            size = rng.integers(10_000, 6 * _MIB, size=len(runs))
            rows = size // 120
            if rng.random() < 0.1:
                rows = rows * 40  # narrow rows: PIECE_ROWS binds before the bytes cap
            rows[np.isin(runs, changed_old) & (rng.random(len(runs)) < 0.3)] = 0  # emptied runs
            times = clock - (top - runs) * 0.5 + rng.uniform(-300, 300, size=len(runs))
            let_go = np.zeros(0, np.int64)
            if len(state.runs) and rng.random() < 0.5:
                old = state.runs[state.times < clock - (young or 3_600.0)]
                let_go = old[rng.random(len(old)) < 0.6]
                if rng.random() < 0.15 and state.pieces:
                    # a whole piece's runs let go (the window rule's common case)
                    lowest = min(state.pieces, key=lambda piece: piece.first)
                    let_go = np.concatenate(
                        [let_go, state.runs[(state.runs >= lowest.first) & (state.runs <= lowest.last)]]
                    )
            before = state.pieces
            made = state.fold(_held(runs, rows, size, times), let_go, young)
            _holds(state, before, made)


class TestTheCut:
    def test_a_new_run_leaves_every_other_piece_unchanged_file_and_name(self) -> None:
        """Flips if a change bringing one new run rewrites or renames any piece it does not reach: every other piece
        keeps its file and its name (today ``_cut_pieces`` names each piece by its rank, renaming all)."""
        state = _State()
        runs = np.arange(1, 41)
        state.fold(_held(runs, np.full(40, 17_000), np.full(40, 2 * _MIB), runs * 60.0), [], 8_100.0)
        before = state.pieces
        assert len(before) > 3
        made = state.fold(_held([41], [17_000], [2 * _MIB], [41 * 60.0]), [], 8_100.0)
        assert set(made.kept) == set(before), "a piece the new run never reached was rewritten"
        assert [one.why for one in made.written] == ["cut"]
        assert made.written[0].piece.first == made.written[0].piece.last == 41
        assert {piece.file for piece in made.kept} == {piece.file for piece in before}

    def test_new_runs_join_the_newest_piece_when_it_is_rewritten_anyway(self) -> None:
        """Flips if new runs that fit under the newest piece's cap are cut into a piece of their own when the change
        rewrites the newest piece anyway (the holding rule's drop of the previous run's figures)."""
        old = (_piece(1, 10, 20 * _MIB, 600.0, level=1), _piece(11, 20, 3 * _MIB, 1_200.0))
        reached = reach(old, [20, 21, 22])
        made = plan(
            _SCOPE,
            reached,
            _held(np.arange(11, 23), np.full(12, 2_000), np.full(12, 300_000), np.arange(11, 23) * 60.0),
            8_100.0,
        )
        assert made.kept == (old[0],)
        assert len(made.written) == 1
        joined = made.written[0]
        assert (joined.why, joined.piece.first, joined.piece.last, joined.takes) == ("rewritten", 11, 22, (old[1],))

    def test_a_gap_run_is_a_new_piece_of_its_own_and_ranges_stay_disjoint(self) -> None:
        """Flips if a run in a gap between pieces reaches a held piece (the piece below used to take it, widened and
        rewritten), or any held piece is touched: it is a new piece of its own (owner ruling 2026-12-07)."""
        old = (_piece(100, 199, 3 * _MIB, 100.0), _piece(300, 399, 3 * _MIB, 300.0), _piece(400, 499, 9 * _MIB, 400.0))
        reached = reach(old, [250])
        assert reached.touched == () and reached.ranges == ()
        made = plan(_SCOPE, reached, _held([250], [5], [4_096], [500]), None)
        assert set(made.kept) == set(old)
        (one,) = made.written
        assert (one.why, one.piece.first, one.piece.last, one.piece.rows, one.takes) == ("cut", 250, 250, 5, ())

    def test_a_run_below_the_lowest_piece_is_a_new_piece_of_its_own(self) -> None:
        """Flips if a run below every piece (an older time under a new number, or a run behind) reaches the lowest
        piece: in a newest-first backfill that rewrote the lowest piece, up to its cap, at every fold (owner ruling
        2026-12-07). It is a new piece; the lowest piece keeps its file and name."""
        old = (_piece(100, 199, 3 * _MIB, 100.0), _piece(300, 399, 9 * _MIB, 300.0))
        reached = reach(old, [7])
        assert reached.touched == () and reached.ranges == ()
        made = plan(_SCOPE, reached, _held([7], [10], [4_096], [1.0]), None)
        assert made.kept == old
        (one,) = made.written
        assert (one.why, one.piece.first, one.piece.last, one.takes) == ("cut", 7, 7, ())

    def test_an_out_of_order_run_inside_a_range_rewrites_only_that_piece_keeping_its_name(self) -> None:
        """Flips if a run inside a piece's range (out of order, never held) reaches another piece, or the piece's
        name changes though its range did not."""
        old = (_piece(100, 199, 3 * _MIB, 100.0, level=1), _piece(300, 399, 9 * _MIB, 300.0))
        reached = reach(old, [150])
        made = plan(_SCOPE, reached, _held([100, 150, 199], [10, 3, 10], [1 * _MIB, 4_096, 2 * _MIB], [1, 2, 3]), None)
        assert made.kept == (old[1],)
        (one,) = made.written
        assert (one.why, one.piece.part, one.piece.level) == ("rewritten", old[0].part, 1)

    def test_a_rewritten_piece_over_its_cap_is_cut_by_run_and_a_run_is_never_split(self) -> None:
        """Flips if a reached piece grown past its cap is written whole, a run is split between pieces, the cuts do
        not cover the piece's whole range, or a run larger than the cap is not a piece of its own."""
        old = (_piece(1, 30, 6 * _MIB, 100.0, level=2),)
        runs = np.arange(1, 31)
        sizes = np.full(30, 1 * _MIB)
        sizes[10] = 11 * _MIB  # run 11 alone is over the young cap
        made = plan(_SCOPE, reach(old, runs), _held(runs, sizes // 120, sizes, np.full(30, 100.0)), None)
        cuts = sorted((one.piece for one in made.written), key=lambda piece: piece.first)
        assert len(cuts) > 1
        assert cuts[0].first == 1 and cuts[-1].last == 30
        assert all(lower.last + 1 == upper.first for lower, upper in zip(cuts, cuts[1:], strict=False))
        for piece in cuts:
            inside = (runs >= piece.first) & (runs <= piece.last)
            assert piece.bytes == int(sizes[inside].sum())
            assert piece.bytes <= YOUNG_PIECE_BYTES or int(inside.sum()) == 1
            assert piece.level == 2, "a cut of a rewritten piece keeps its level"
        assert any(piece.first == piece.last == 11 for piece in cuts)

    def test_rows_bind_a_piece_as_well_as_bytes(self) -> None:
        """Flips if a piece of narrow rows takes past PIECE_ROWS rows because its bytes are under the cap."""
        runs = np.arange(1, 11)
        made = plan(_SCOPE, reach((), runs), _held(runs, np.full(10, 60_000), np.full(10, 600_000), runs * 1.0), None)
        assert all(one.piece.rows <= PIECE_ROWS for one in made.written)
        assert sum(one.piece.rows for one in made.written) == 600_000


class TestMerges:
    def test_merges_take_only_small_pieces_of_one_class_and_never_a_big_one(self) -> None:
        """Flips if a merge takes a big piece or pieces of two classes, or merges when a class holds fewer than
        SMALL_PIECES_MERGE_AT small pieces."""
        now = 20_000.0
        settled = [_piece(10 * n, 10 * n + 9, 1 * _MIB, 100.0 + n, level=1) for n in range(1, 4)]  # 3 small settled
        big_settled = _piece(40, 49, 20 * _MIB, 200.0, level=1)
        young_small = [_piece(10 * n, 10 * n + 9, 1 * _MIB, now - 100 + n) for n in range(5, 9)]  # 4 small young
        big_young = _piece(90, 99, 7 * _MIB, now - 50)
        newest = _piece(100, 109, 1 * _MIB, now)
        old = (*settled, big_settled, *young_small, big_young, newest)
        # the change touches the newest piece only
        made = plan(_SCOPE, reach(old, [105]), _held([105], [9_000], [1 * _MIB], [now]), 8_100.0)
        merges = [one for one in made.written if one.why == "merged"]
        assert merges, "four small young pieces were not merged"
        for one in merges:
            assert all(piece.bytes < YOUNG_PIECE_BYTES // 2 for piece in one.takes)
            assert all(piece.at > now - 8_100.0 for piece in one.takes), "a merge took a settled piece"
            assert one.piece.level == YOUNG_LEVEL
            assert one.piece.bytes <= YOUNG_PIECE_BYTES
        assert big_settled in made.kept and big_young in made.kept
        assert set(settled) <= set(made.kept), "three small settled pieces are under the merge count"
        assert set(made.merged_in) <= set(young_small)

    def test_small_settled_pieces_merge_into_a_settled_level_piece_up_to_the_settled_cap(self) -> None:
        """Flips if small settled pieces merge past the settled cap or at the young level."""
        settled = tuple(_piece(10 * n, 10 * n + 9, 5 * _MIB, 100.0 + n, level=0) for n in range(1, 7))
        newest = _piece(100, 109, 1 * _MIB, 50_000.0)
        made = plan(_SCOPE, reach((*settled, newest), [105]), _held([105], [9_000], [1 * _MIB], [50_000.0]), 8_100.0)
        merges = [one for one in made.written if one.why == "merged"]
        assert merges
        for one in merges:
            assert one.piece.level == SETTLED_LEVEL
            assert one.piece.bytes <= SETTLED_PIECE_BYTES
            assert len(one.takes) >= 2

    def test_three_small_pieces_are_not_merged(self) -> None:
        """Flips if a merge is made below SMALL_PIECES_MERGE_AT small pieces of a class (merge by count only)."""
        assert SMALL_PIECES_MERGE_AT == 4
        old = tuple(_piece(10 * n, 10 * n + 9, 1 * _MIB, 1_000.0 + n) for n in range(1, 4))
        made = plan(_SCOPE, reach(old, [35]), _held([35], [10], [4_096], [1_004.0]), 8_100.0)
        assert not [one for one in made.written if one.why == "merged"]


class TestDrops:
    def test_an_emptied_piece_leaves_the_plan_with_nothing_written(self) -> None:
        """Flips if a piece whose every run is let go is written (empty) or named, or another piece is touched."""
        old = (_piece(1, 10, 3 * _MIB, 100.0), _piece(11, 20, 3 * _MIB, 200.0), _piece(21, 30, 3 * _MIB, 300.0))
        made = plan(_SCOPE, reach(old, np.arange(1, 11)), _held([], [], [], []), 1_800.0)
        assert made.dropped == (old[0],)
        assert made.written == ()
        assert made.kept == old[1:]
        assert made.written_bytes == 0


def test_a_piece_holds_fewer_rows_than_a_starts_step() -> None:
    """Flips if PIECE_ROWS reaches START_SEGMENT_ROWS: a start stages a piece whole, never cut, in steps of at most
    START_SEGMENT_ROWS rows."""
    assert PIECE_ROWS < START_SEGMENT_ROWS
    assert YOUNG_PIECE_BYTES == 4 * TIER_BYTES == 8 * _MIB
    assert SETTLED_PIECE_BYTES == 12 * TIER_BYTES == 24 * _MIB


# --- the night at run 15's size ---------------------------------------------------------------------------------

#: lsf_projections at run 15: 51 states, 5.4M rows at 01:45 and 12.4M at 03:28, the largest state 663k rows at 03:20
_STATES = 51
_ROW_BYTES = 120
_LOAD_SECONDS = 540.0  # an ask about every 9 minutes
_RUN15_SECONDS = 8_880.0  # 01:00 to 03:28
_SIX_HOURS = 21_600.0  # the same night run on to 07:00
#: lsf_projections' keep rule: every run for 120 minutes, then 15-minute buckets (about 25% of a run's bytes kept)
_RECENT_SECONDS = 7_200.0
_YOUNG_SECONDS = 10_800.0  # lsf_projections: (120 + 60) min, its County thinning's first tier 60 minutes
_STATE_SHARE = ((np.arange(1, _STATES + 1) / _STATES) ** 1.7) / float(
    ((np.arange(1, _STATES + 1) / _STATES) ** 1.7).mean()
)
_RUN_ROWS = 580  # an average state's run: ~500 runs a state over the night, ~12.4M rows in the table at 03:28
_RUN_STEP = 7  # run numbers rise by this; a run whose number over it is a multiple of 4 is its bucket's keeper


def _today_files(sizes: Any) -> int:
    """the pieces today's cut makes of a state (``volume_fulls._cut_pieces``: greedily from the newest run down, each
    up to ``piece_bytes`` of the state), by the runs' bytes."""
    bound = piece_bytes(int(sizes.sum()))
    files, at = 0, len(sizes)
    while at > 0:
        end, held = at, 0
        while at > 0 and (end == at or held + int(sizes[at - 1]) <= bound):
            held += int(sizes[at - 1])
            at -= 1
        files += 1
    return files


def _band_most(state: _State) -> int:
    """the most small pieces one (class, band) of a state holds, judged as the planner judges them
    (``run_pieces.shapes``)."""
    if not state.pieces:
        return 0
    shaped = shapes(
        pa.table(
            {
                "rows": pa.array([piece.rows for piece in state.pieces], pa.int64()),
                "bytes": pa.array([piece.bytes for piece in state.pieces], pa.int64()),
                "at": pa.array([piece.at for piece in state.pieces], pa.float64()),
            }
        ),
        _YOUNG_SECONDS,
        None,
    )
    small = ~np.asarray(shaped.column("full").to_numpy(zero_copy_only=False), bool)
    groups = np.stack([shaped.column("young").to_numpy(zero_copy_only=False), shaped.column("band").to_numpy()], 1)
    _, counts = np.unique(groups[small].astype(np.int64), axis=0, return_counts=True)
    return int(counts.max()) if len(counts) else 0


def _load(state: _State, share: float, clock: float, rng: Any, number: int) -> tuple[pa.Table, Any, int]:
    """one load's change of one state: 20-40 new runs over the last load's time, the holding rule halving the
    previous run's rows (its figures go to the new run), and thinning letting go every run past 2 h but its bucket's
    keeper (every fourth: ~25% kept). Returns the change, the runs let go, and the next free run number."""
    count = int(rng.integers(20, 41))
    runs = number + np.arange(1, count + 1) * _RUN_STEP
    times = clock - _LOAD_SECONDS + (np.arange(1, count + 1) / count) * _LOAD_SECONDS
    rows = np.maximum(1, (_RUN_ROWS * share * rng.uniform(0.8, 1.2, count)).astype(np.int64))
    if len(state.runs):
        runs = np.concatenate([[int(state.runs[-1])], runs])
        rows = np.concatenate([[int(state.rows[-1]) // 2], rows])
        times = np.concatenate([[float(state.times[-1])], times])
    let_go = state.runs[(state.times < clock - _RECENT_SECONDS) & ((state.runs // _RUN_STEP) % 4 != 0)]
    return _held(runs, rows, rows * _ROW_BYTES, times), let_go, number + count * _RUN_STEP


def _fold(state: _State, change: pa.Table, let_go: Any) -> dict[str, int]:
    """fold one change into a state, check the invariants, and say what it wrote."""
    before = state.pieces
    made = state.fold(change, let_go, _YOUNG_SECONDS)
    _holds(state, before, made)
    band = 0
    if len(let_go):
        # the band: the run range thinning reached, and the rows the state still holds in it (its keepers)
        inside = (state.runs >= int(let_go.min())) & (state.runs <= int(let_go.max()))
        band = int(state.sizes[inside].sum())
    merges = [one for one in made.written if one.why == "merged"]
    return {
        "written": made.written_bytes,
        "change": int(np.asarray(change.column("bytes").to_numpy()).sum()),
        "band": band,
        "merges": len(merges),
        "merge_cap": max(
            (YOUNG_PIECE_BYTES if one.piece.level == YOUNG_LEVEL else SETTLED_PIECE_BYTES for one in merges),
            default=0,
        ),
        # today's fold writes the whole state's store pieces again (``volume_fulls._cut_pieces``), the same accounting
        "today": int(state.sizes.sum()),
    }


@dataclass
class _Night:
    states: list[_State]
    loads: list[dict[str, int]]
    folds: list[dict[str, int]]
    changes: list[tuple[pa.Table, Any]]
    clock: float
    number: int


def _night(seconds: float) -> _Night:
    """lsf_projections over run 15's night (01:00 on), every state folded at every load."""
    rng = np.random.default_rng(15)
    states = [_State() for _ in range(_STATES)]
    loads: list[dict[str, int]] = []
    folds: list[dict[str, int]] = []
    clock, number = 0.0, 1_000_000
    changes: list[tuple[pa.Table, Any]] = []
    while clock < seconds:
        clock += _LOAD_SECONDS
        changes = []
        for at, state in enumerate(states):
            change, let_go, number = _load(state, float(_STATE_SHARE[at]), clock, rng, number)
            changes.append((change, let_go))
            folds.append(_fold(state, change, let_go))
        loads.append(
            {
                "clock": int(clock),
                "rows": sum(int(state.rows.sum()) for state in states),
                "files": sum(len(state.pieces) for state in states),
                "most": max(len(state.pieces) for state in states),
                "today": sum(_today_files(state.sizes) for state in states),
                "band_most": max(_band_most(state) for state in states),
            }
        )
    return _Night(states, loads, folds, changes, clock, number)


def _said(night: _Night) -> str:
    return "\n".join(
        f"{load['clock'] / 60:5.0f} min {load['rows']:>11,} rows: {load['files']:4} files (most {load['most']:2} "
        f"a state), today {load['today']:4}"
        for load in night.loads
    )


#: the most store bytes a fold writes beyond its change and the band's rows, from the rule (not from a measurement):
#:
#: - a fold writes only reached pieces, new runs and merges (step 3-5). New runs and the reached runs the change
#:   names are the change's bytes;
#: - thinning reaches the pieces holding its let-go runs. Run numbers follow time, so those runs are one contiguous
#:   run range, the band, as wide as the time since the state's last fold (so, the change). Every piece reached by
#:   it lies inside the band but for at most the two pieces at its edges; an inside piece holds only band rows; each
#:   edge piece holds at most one young cap of rows outside the band (the band lies between 120 and 180 minutes old
#:   while a state folds at least every 60 minutes, so its edges are young: under ``_YOUNG_SECONDS``);
#: - the holding rule reaches the piece of the previous run, the newest; it holds at most a young cap besides the
#:   change (new runs fill it only up to that cap; the rest are cut on their own, the change's bytes again);
#: - a merge writes at most one class's cap, and a fold makes at most one.
#:
#: So: written <= change + band + 3 young caps + one merge's cap. No term grows with the state.
_BEYOND_CHANGE_AND_BAND = 3 * YOUNG_PIECE_BYTES


class TestTheNightAtRun15Size:
    def test_store_files_stay_under_todays_count_at_run_15(self) -> None:
        """Flips if at any load of run 15's night the table holds more store files than today's cut gives (file
        count bounds a copy's start: 8,300 files made it 5 times slower, 2026-11-29), or the night is not run 15's
        size. Measured 2026-12-07 (10,800 s horizon): at most 12 files in a state, 239 in the table at 03:28 against
        today's 347."""
        night = _night(_RUN15_SECONDS)
        said = _said(night)
        print(said)
        assert night.loads[-1]["rows"] > 11_000_000, said
        assert max(state.rows.sum() for state in night.states) > 600_000, said
        assert all(load["most"] < TIER_MERGE_AT for load in night.loads), said
        assert all(load["files"] <= load["today"] for load in night.loads), said

    def test_store_files_stay_under_the_copys_merge_threshold_over_six_hours(self) -> None:
        """Flips if, the night run on to six hours (old runs aging into settled pieces and merging), any state holds
        ``TIER_MERGE_AT`` store files or more (the copy would merge it at once), any (class, band) of a state holds
        more small pieces than the planner's bound, or the table holds more store files than measured under the band
        rule.

        Measured 2026-12-07 at lsf_projections' 10,800 s horizon, the shared band rule (owner ruling 2026-12-07) with
        one merge a fold: at most 19 files in a state; the table 418 at six hours (446 at most, at 324 minutes),
        against today's cut's 368, and over it at 14 of 40 loads past minute 234 (run 15's own window, 148 minutes,
        stays under today's cut: ``test_store_files_stay_under_todays_count_at_run_15``). Under the old merge rule
        (step 5: the oldest adjacent small pieces of a class whose sum fits) it was 356 at six hours and 17 in a state.
        Why more: the band rule holds up to 3 small pieces a (class, band) where step 5 held 3 a class, the price of
        never rewriting a growing small piece again and again (each row is copied once per band it climbs) and of
        never rewriting the lowest piece to take an older run."""
        night = _night(_SIX_HOURS)
        said = _said(night)
        print(said)
        assert all(load["most"] < TIER_MERGE_AT for load in night.loads), said
        # one merge a fold, the fullest band first: a due band holds its count and the one a merge below may add
        assert all(load["band_most"] <= SMALL_PIECES_MERGE_AT + 1 for load in night.loads), said
        # pinned at the measured figures, so a change that makes them worse fails
        assert night.loads[-1]["files"] <= 418, said
        assert all(load["files"] <= 446 for load in night.loads), said

    @pytest.mark.parametrize("seconds", [_RUN15_SECONDS, _SIX_HOURS], ids=["run-15", "six-hours"])
    def test_a_fold_writes_its_change_and_band_plus_three_young_caps_and_one_merge_at_most(
        self, seconds: float
    ) -> None:
        """Flips if any fold of the night writes more than its change, the band's rows and three young caps (plus
        one merge's cap when it merges; :data:`_BEYOND_CHANGE_AND_BAND` says why), or makes two merges."""
        night = _night(seconds)
        over = [
            fold
            for fold in night.folds
            if fold["merges"] > 1
            or fold["written"] > fold["change"] + fold["band"] + _BEYOND_CHANGE_AND_BAND + fold["merge_cap"]
        ]
        worst = max(night.folds, key=lambda fold: fold["written"])
        print(
            f"folds {len(night.folds)}, merges {sum(fold['merges'] for fold in night.folds)}; written "
            f"{sum(fold['written'] for fold in night.folds) / _MIB:,.0f} MiB (today's cut "
            f"{sum(fold['today'] for fold in night.folds) / _MIB:,.0f} MiB) for changes "
            f"{sum(fold['change'] for fold in night.folds) / _MIB:,.0f} MiB; worst fold {worst['written'] / _MIB:.1f} "
            f"MiB (today's worst {max(fold['today'] for fold in night.folds) / _MIB:.1f} MiB)"
        )
        assert not over, over[:5]

    def test_the_same_change_writes_the_same_bytes_in_a_state_ten_times_bigger(self) -> None:
        """Flips if a fold's cost grows with the state: the largest state at the end of run 15's night, and the same
        state under ten times its bytes of older settled history, take the same next change and write exactly the
        same pieces."""
        night = _night(_RUN15_SECONDS)
        small = night.states[-1]
        # the older history: settled runs, each its bucket's keeper (thinning has nothing left to let go), in pieces
        # over half the settled cap (never small, so never merged)
        per_piece, run_bytes = 10, 2 * _MIB
        pieces = -(-9 * int(small.sizes.sum()) // (per_piece * run_bytes))
        old_runs = (np.arange(1, pieces * per_piece + 1) * 4 * _RUN_STEP).astype(np.int64)
        assert old_runs[-1] < small.runs[0]
        old_times = np.full(len(old_runs), -86_400.0)
        old_pieces = tuple(
            Piece(
                first=int(old_runs[at * per_piece]),
                last=int(old_runs[at * per_piece + per_piece - 1]),
                rows=per_piece * (run_bytes // _ROW_BYTES),
                bytes=per_piece * run_bytes,
                at=-86_400.0,
                level=SETTLED_LEVEL,
                part=tier_part(
                    _SCOPE, SETTLED_LEVEL, int(old_runs[at * per_piece]), int(old_runs[at * per_piece + per_piece - 1])
                ),
                file=f"pieces/old-{at}.arrow",
            )
            for at in range(pieces)
        )
        big = _State(
            runs=np.concatenate([old_runs, small.runs]),
            rows=np.concatenate([np.full(len(old_runs), run_bytes // _ROW_BYTES), small.rows]),
            sizes=np.concatenate([np.full(len(old_runs), run_bytes), small.sizes]),
            times=np.concatenate([old_times, small.times]),
            pieces=(*old_pieces, *small.pieces),
        )
        assert big.sizes.sum() >= 10 * small.sizes.sum()
        clock = night.clock + _LOAD_SECONDS
        small_change = _load(small, float(_STATE_SHARE[-1]), clock, np.random.default_rng(7), night.number)
        big_change = _load(big, float(_STATE_SHARE[-1]), clock, np.random.default_rng(7), night.number)
        assert small_change[0].equals(big_change[0]) and np.array_equal(small_change[1], big_change[1])
        small_fold = _fold(small, small_change[0], small_change[1])
        big_fold = _fold(big, big_change[0], big_change[1])
        assert big_fold["written"] == small_fold["written"] > 0
        assert set(old_pieces) <= set(big.pieces), "a fold rewrote the older history"
        assert {piece.part for piece in big.pieces} - {piece.part for piece in old_pieces} == {
            piece.part for piece in small.pieces
        }


def _asked() -> list[tuple[tuple[Piece, ...], Any, pa.Table]]:
    """each state's pieces at the end of run 15's night, with its last change's runs and the runs it holds of them."""
    night = _night(_RUN15_SECONDS)
    asked = []
    for state, (change, let_go) in zip(night.states, night.changes, strict=True):
        gone = np.concatenate([change.column("run").to_numpy(), let_go])
        reached = reach(state.pieces, gone)
        taken = _handed(state.runs, reached)
        asked.append(
            (state.pieces, gone, _held(state.runs[taken], state.rows[taken], state.sizes[taken], state.times[taken]))
        )
    return asked


# plans 51 states and bounds the time on this host: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_planning_51_states_at_run_15_size_takes_under_50_ms() -> None:
    """Flips if reaching and planning one fold of every state of lsf_projections at the end of run 15's night (51
    states, ~12M rows) takes past 50 ms of CPU (scaled by the host's factor): the planner is per change, never per
    row."""
    # the night is set up off the loop: only the planning is timed
    asked = await asyncio.to_thread(_asked)

    def one_round() -> None:
        for pieces, gone, held in asked:
            plan(_SCOPE, reach(pieces, gone), held, _YOUNG_SECONDS)

    async def timed() -> None:
        one_round()

    took = await best_cpu_seconds(timed)
    host = HostFactor()
    host.sample_if_due()
    limit = limit_for(0.050, host.reading())
    assert took < limit.seconds, f"planning 51 states took {took * 1000:.1f} ms (limit {limit.told()})"
