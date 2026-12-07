"""The writer's planner on the shared band rule (``full_pieces`` over ``run_pieces``; design
``design-copy-writes-only-what-changed.md`` section 4, tests T9 and T10; owner rulings 2026-12-07).

The contract this pins:

- a run no piece holds is a new piece of its own, whatever its number: in a newest-first backfill a fold writes only
  the new run's piece and at most one band merge, never the lowest piece (T9, the planner's half);
- small pieces merge by size band, so a row is copied a bounded number of times however small the arrivals: 1,000
  arrivals of 20 rows and of 3,000 rows a state (T10). The old rule (step 5: the oldest adjacent small pieces whose
  sum fits) took the growing small piece again with each few arrivals;
- a fold makes one merge at most; a merge left due is made by the state's next folds, even folds with no new data;
- read by run list (``by_runs``), a piece holds the runs its list names, ranges may overlap, and a run no list names
  is a new piece even inside another piece's range; read by range (today's readers), ranges stay apart;
- each written piece carries its run list, and with the fold's ``seq`` a marked name (``-w<seq>.<ordinal>``).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.collections.copy_parts import tier_of, tier_scope
from threetears.core.collections.full_pieces import (
    Piece,
    PiecesPlan,
    plan,
    reach,
)
from threetears.core.collections.run_pieces import (
    SETTLED_PIECE_BYTES,
    SMALL_PIECES_MERGE_AT,
    YOUNG_PIECE_BYTES,
    shapes,
)

_SCOPE = "TX"
_ROW_BYTES = 120


def _held(runs: Any, rows: Any, times: Any) -> pa.Table:
    rows = np.asarray(rows, np.int64)
    return pa.table(
        {
            "run": pa.array(np.asarray(runs, np.int64)),
            "rows": pa.array(rows),
            "bytes": pa.array(rows * _ROW_BYTES),
            "at": pa.array(np.asarray(times, np.float64)),
        }
    )


def _listed(first: int, last: int, runs: Any, at: float, *, rows: int = 100, level: int = 0) -> Piece:
    """a piece carrying its run list."""
    numbers = np.asarray(runs, np.int64)
    each = np.full(len(numbers), rows // max(len(numbers), 1), np.int64)
    listed = pa.table(
        {
            "run": pa.array(numbers, pa.int64()),
            "rows": pa.array(each, pa.int64()),
            "at": pa.array(np.full(len(numbers), at), pa.float64()),
        }
    )
    return Piece(
        first=first,
        last=last,
        rows=int(each.sum()),
        bytes=int(each.sum()) * _ROW_BYTES,
        at=at,
        level=level,
        part=f"{_SCOPE}-r{first:012d}-{last:012d}-{level}-w1.{first}",
        file=f"pieces/{first}-{last}.arrow",
        runs=listed,
    )


@dataclass
class _State:
    """the test's oracle of one state: its runs (NumPy, by run) and its pieces as the plans left them, each piece
    carrying the run list the plan gave it."""

    runs: Any = field(default_factory=lambda: np.zeros(0, np.int64))
    rows: Any = field(default_factory=lambda: np.zeros(0, np.int64))
    times: Any = field(default_factory=lambda: np.zeros(0, np.float64))
    pieces: tuple[Piece, ...] = ()
    named: int = 0
    copies: dict[int, int] = field(default_factory=dict)  # the test's own: writes of each run beyond its first

    def fold(self, runs: Any, rows: Any, times: Any, young_seconds: float | None) -> PiecesPlan:
        """add new runs (held by no piece), plan the state as the fold would, take the plan, count each run's
        writes."""
        runs = np.asarray(runs, np.int64)
        self.runs = np.concatenate([self.runs, runs])
        self.rows = np.concatenate([self.rows, np.asarray(rows, np.int64)])
        self.times = np.concatenate([self.times, np.asarray(times, np.float64)])
        order = np.argsort(self.runs)
        self.runs, self.rows, self.times = self.runs[order], self.rows[order], self.times[order]
        reached = reach(self.pieces, runs)
        assert reached.touched == (), "new runs reach no piece"
        new = np.isin(self.runs, runs)
        made = plan(_SCOPE, reached, _held(self.runs[new], self.rows[new], self.times[new]), young_seconds)
        named = []
        for one in made.written:
            self.named += 1
            named.append(replace(one.piece, file=f"pieces/{self.named}.arrow"))
            for run in self.runs[(self.runs >= one.piece.first) & (self.runs <= one.piece.last)]:
                self.copies[int(run)] = self.copies.get(int(run), -1) + 1
        self.pieces = (*made.kept, *named)
        assert sum(piece.rows for piece in self.pieces) == int(self.rows.sum())
        return made


def _band_counts(pieces: Any, young_seconds: float | None) -> dict[tuple[bool, int], int]:
    shaped = shapes(
        pa.table(
            {
                "rows": pa.array([piece.rows for piece in pieces], pa.int64()),
                "bytes": pa.array([piece.bytes for piece in pieces], pa.int64()),
                "at": pa.array([piece.at for piece in pieces], pa.float64()),
            }
        ),
        young_seconds,
        None,
    ).to_pylist()
    counts: dict[tuple[bool, int], int] = {}
    for one in shaped:
        if not one["full"]:
            counts[(one["young"], one["band"])] = counts.get((one["young"], one["band"]), 0) + 1
    return counts


class TestBandAmortization:
    @pytest.mark.parametrize(
        ("arrival", "most"),
        # measured 2026-12-07 (in-order arrivals, a run each, no keep rule): 20 rows at most 4 copies (3.7 on
        # average), 3,000 rows at most 3 (2.9); the bound for any merge of 4 is ``log4(full rows / arrival rows)`` plus a copy where a cap binds
        # (``run_pieces``), and by range a merge may also take the small pieces between its own (``_apart``)
        [(20, 4), (3_000, 3)],
        ids=["20-rows", "3000-rows"],
    )
    def test_a_thousand_arrivals_copy_each_row_a_bounded_number_of_times(self, arrival: int, most: int) -> None:
        """Flips if 1,000 arrivals of one run a fold copy a row more than the band rule's measured bound, or a
        (class, band) ever holds more than ``SMALL_PIECES_MERGE_AT + 1`` small pieces after a fold. The old rule
        (step 5) took the growing small piece again with every few arrivals: hundreds of copies of the 20-row
        arrivals' first rows."""
        state = _State()
        for step in range(1, 1_001):
            state.fold([step], [arrival], [step * 55.0], None)
            counts = _band_counts(state.pieces, None)
            assert all(count <= SMALL_PIECES_MERGE_AT + 1 for count in counts.values()), (step, counts)
        copies = np.fromiter(state.copies.values(), np.int64)
        print(
            f"{arrival} rows: copies at most {copies.max()}, {copies.mean():.1f} on average; pieces {len(state.pieces)}"
        )
        assert copies.max() <= most

    def test_a_backfill_writes_each_run_s_own_piece_and_at_most_one_merge_a_fold(self) -> None:
        """Flips if a fold of a run older than every held run reaches a held piece or rewrites it, or writes more
        than that run's own piece and one band merge of small pieces (at most its class's cap). The old rule joined
        the run to the lowest piece and rewrote it each fold, up to its cap."""
        state = _State()
        state.fold(np.arange(10_001, 10_041), np.full(40, 17_000), np.arange(10_001, 10_041) * 60.0, 10_800.0)
        for step in range(1, 301):
            run = 10_001 - step
            lowest = min(state.pieces, key=lambda piece: piece.first)
            made = state.fold([run], [2_000], [run * 60.0], 10_800.0)
            merged = [one for one in made.written if one.why == "merged"]
            assert len(merged) <= 1
            assert all(one.why in ("cut", "merged") for one in made.written)
            assert lowest in made.kept or lowest in made.merged_in or any(lowest in one.takes for one in merged)
            for one in merged:
                cap = YOUNG_PIECE_BYTES if one.piece.level == 0 else SETTLED_PIECE_BYTES
                assert one.piece.bytes <= cap
                assert all(piece.bytes < cap // 2 for piece in one.takes)
            assert made.written_bytes <= 2_000 * _ROW_BYTES + sum(one.piece.bytes for one in merged)
            counts = _band_counts(state.pieces, 10_800.0)
            assert all(count <= SMALL_PIECES_MERGE_AT + 1 for count in counts.values()), (step, counts)


def test_merges_left_due_are_made_by_the_next_folds_even_with_no_new_data() -> None:
    """Flips if a fold makes more than one merge, or merges left due are not made by the state's next folds: two
    (class, band) groups due at once (four small settled pieces, four small young ones), then folds of no new data;
    each makes one merge, and within two folds no (class, band) holds ``SMALL_PIECES_MERGE_AT`` small pieces."""
    young_seconds = 3_600.0
    settled = [_listed(10 * n, 10 * n + 9, range(10 * n, 10 * n + 10), 1_000.0 + n, rows=500) for n in range(1, 5)]
    young = [_listed(10 * n, 10 * n + 9, range(10 * n, 10 * n + 10), 9_000.0 + n, rows=60) for n in range(5, 9)]
    big = _listed(90, 99, range(90, 100), 10_000.0, rows=100_000)
    pieces: tuple[Piece, ...] = (*settled, *young, big)
    due = _band_counts(pieces, young_seconds)
    assert sorted(due.values()) == [4, 4], due
    made_each = []
    for _fold in range(3):
        made = plan(_SCOPE, reach(pieces, []), _held([], [], []), young_seconds)
        made_each.append(sum(1 for one in made.written if one.why == "merged"))
        pieces = (*made.kept, *(replace(one.piece, file=f"pieces/m{_fold}.arrow") for one in made.written))
        assert sum(piece.rows for piece in pieces) == 4 * 500 + 4 * 60 + 100_000
    assert made_each == [1, 1, 0], made_each
    assert all(count < SMALL_PIECES_MERGE_AT for count in _band_counts(pieces, young_seconds).values())


class TestRunLists:
    def test_by_run_list_a_run_no_list_names_is_a_new_piece_even_inside_another_s_range(self) -> None:
        """Flips if, read by run list, a run inside a piece's range that its list does not name reaches that piece,
        or the plan refuses the overlapping range it then makes: it is a new piece, and the held piece keeps its
        file and name."""
        held = _listed(100, 200, [100, 150, 200], 100.0)
        reached = reach((held,), [120], by_runs=True)
        assert reached.touched == () and reached.by_runs
        made = plan(_SCOPE, reached, _held([120], [5], [120.0]), None)
        assert made.kept == (held,)
        (one,) = made.written
        assert (one.why, one.piece.first, one.piece.last) == ("cut", 120, 120)
        # read by range, the same run lies in the piece's range: it reaches the piece
        assert reach((held,), [120]).touched == (0,)

    def test_by_run_list_a_run_a_list_names_reaches_its_piece_whatever_the_ranges(self) -> None:
        """Flips if, read by run list, a run reaches a piece other than the one whose list names it, when two pieces'
        ranges overlap."""
        low = _listed(100, 200, [100, 200], 100.0)
        high = _listed(150, 300, [150, 300], 300.0)
        assert reach((low, high), [150], by_runs=True).touched == (1,)
        assert reach((low, high), [200], by_runs=True).touched == (0,)

    def test_a_piece_with_no_list_is_refused_by_run_list_and_a_run_in_two_pieces_always(self) -> None:
        """Flips if a piece carrying no run list is read by run list (it would be read as holding nothing), or a run
        two pieces hold is taken (the writer keeps a run in one piece)."""
        listless = replace(_listed(100, 200, [100], 100.0), runs=None)
        with pytest.raises(ValueError, match="carry none"):
            reach((listless,), [100], by_runs=True)
        twice = (_listed(100, 200, [150], 100.0), _listed(150, 300, [150], 300.0))
        with pytest.raises(ValueError, match="both hold run 150"):
            reach(twice, [150], by_runs=True)

    def test_by_range_new_runs_in_two_gaps_are_cut_apart_so_ranges_never_overlap(self) -> None:
        """Flips if, read by range, new runs in two gaps (and below the lowest piece) are cut into one piece whose
        range covers a held piece: today's readers find a run's piece by its range."""
        old = (_listed(100, 199, [100, 199], 100.0), _listed(300, 399, [300, 399], 300.0))
        made = plan(_SCOPE, reach(old, [50, 250, 450]), _held([50, 250, 450], [5, 5, 5], [1.0, 2.0, 3.0]), None)
        ranges = sorted((piece.first, piece.last) for piece in made.pieces)
        assert ranges == [(50, 50), (100, 199), (250, 250), (300, 399), (450, 450)]

    def test_each_written_piece_carries_its_run_list(self) -> None:
        """Flips if a written piece (cut, rewritten or merged) carries no run list, or a list other than the runs it
        holds with their rows and newest times."""
        state = _State()
        whys: set[str] = set()
        for step in range(1, 41):
            made = state.fold([step], [20], [step * 55.0], None)
            for one in made.written:
                whys.add(one.why)
                assert one.piece.runs is not None, f"{one.why} piece {one.piece.part} carries no run list"
                inside = (state.runs >= one.piece.first) & (state.runs <= one.piece.last)
                assert one.piece.runs.column("run").to_numpy().tolist() == state.runs[inside].tolist()
                assert one.piece.runs.column("rows").to_numpy().tolist() == state.rows[inside].tolist()
                assert one.piece.runs.column("at").to_numpy().tolist() == state.times[inside].tolist()
        assert whys == {"cut", "merged"}, whys

    def test_written_pieces_get_marked_names_with_the_fold_s_seq(self) -> None:
        """Flips if a plan given the fold's ``seq`` names a written piece other than a marked tier of its range and
        the writer's mark (``-w<seq>.<ordinal>``), or names two pieces alike."""
        made = plan(_SCOPE, reach((), []), _held([1, 2, 3], [100_000, 100_000, 5], [1.0, 2.0, 3.0]), None, seq=812)
        names = [one.piece.part for one in made.written]
        assert len(set(names)) == len(names) > 1
        for ordinal, one in enumerate(made.written):
            assert one.piece.part.endswith(f"-w812.{ordinal}")
            assert tier_of(one.piece.part) == (_SCOPE, one.piece.level, one.piece.first, one.piece.last)
            assert tier_scope(one.piece.part) == _SCOPE
