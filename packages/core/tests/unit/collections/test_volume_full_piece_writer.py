"""The piece writer (``volume_fulls.write_state_pieces``, decision 59): a full is the previous full plus what was added.

The contract this pins (build plan ``build-plan-full-is-previous-plus-added.md``, section F order 7, sections B and G):

- a state written as pieces-2 has no whole file: its part names only its pieces' store and side files and its index
  files, and the volume holds nothing else of it;
- each piece's fingerprint is its side rows', and the part's (their sum) equals ``rows_fingerprint`` of all the
  state's rows at once, fold after fold;
- each store piece is the fold's ``_as_stored`` of its side rows, its column tokens stamped;
- the rows written are the plan's written pieces only (counted): kept pieces keep their files untouched, rows outside
  the written pieces or other counts than the plan's are refused before anything is written;
- newest flags come from the newest index, a kept piece's only gaining.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402
import pyarrow.compute as pc  # noqa: E402

from threetears.core.collections.copy_parts import newest_runs, part_name, tier_of  # noqa: E402
from threetears.core.collections.delta_files import read_volume_file  # noqa: E402
from threetears.core.collections.delta_fold import FoldedTable  # noqa: E402
from threetears.core.collections.full_newest import newest_index  # noqa: E402
from threetears.core.arrow_keys import instant_seconds  # noqa: E402
from threetears.core.collections import full_pieces, run_pieces  # noqa: E402
from threetears.core.collections.full_pieces import PiecesPlan, plan, reach  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    PIECES_2_LAYOUT,
    FullManifest,
    FullPart,
    FullTable,
    pieces_of,
    rows_fingerprint,
    write_state_pieces,
)
from threetears.core.shared_arrow import COLUMN_TOKENS_KEY  # noqa: E402

_TABLE = "projections"
_SCOPE = "state:VA"
_PART = part_name("VA")
_KEY = ("state", "race", "run_id")
_RUNS = ("run_id", "run_at")
#: the fold's columns: NUMERIC as text, a bookkeeping column the store leaves out
_FOLD = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("race", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("run_at", pa.timestamp("us", tz="UTC")),
        pa.field("votes", pa.string()),
        pa.field("gone", pa.bool_()),
    ]
)
#: the copy's store columns
_STORE = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("race", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("run_at", pa.timestamp("us", tz="UTC")),
        pa.field("votes", pa.decimal128(12, 2)),
    ]
)
_FOLDED = FoldedTable(
    name=_TABLE,
    key=_KEY,
    columns=tuple(_FOLD.names),
    scope=("state", "state:"),
    runs=_RUNS,
    store=_STORE,
)
_RACES = ("gov", "sen", "house")
#: a run's store bytes as the test's fold judges them, and the caps the test plans with: two runs fit a piece, three do
#: not, so a state of a few rows is cut into many pieces; and every written file (IPC framing and checksum, ~2,000 bytes
#: at the least) is over half a cap, so no piece is small and nothing merges unasked
_RUN_BYTES = 1_000
_CAP = 2_500
#: every piece young: the cut is by the young cap alone
_YOUNG = 1e12
_BASE = np.datetime64("2026-12-07T01:00:00", "us")


@pytest.fixture(autouse=True)
def _small_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(full_pieces, "YOUNG_PIECE_BYTES", _CAP)
    monkeypatch.setattr(run_pieces, "YOUNG_PIECE_BYTES", _CAP)  # the shared planner cuts and merges by it
    monkeypatch.setattr(full_pieces, "SETTLED_PIECE_BYTES", _CAP)
    monkeypatch.setattr(run_pieces, "SETTLED_PIECE_BYTES", _CAP)  # the shared planner cuts and merges by it


def _rows(runs: Sequence[int], races: Sequence[str] = _RACES, votes: int = 1) -> Any:
    """the state's rows of ``runs``: one a race a run, its time a minute a run after the base."""
    run = np.repeat(np.asarray(runs, dtype=np.int64), len(races))
    race = np.tile(np.asarray(races), len(runs))
    count = len(run)
    return pa.table(
        {
            "state": pa.array(np.full(count, "VA"), pa.string()),
            "race": pa.array(race, pa.string()),
            "run_id": pa.array(run),
            "run_at": pa.array(_BASE + run * np.timedelta64(60, "s"), pa.timestamp("us", tz="UTC")),
            "votes": pa.array(np.char.add((run * 10 + votes).astype(str), ".25"), pa.string()),
            "gone": pa.array(np.zeros(count, dtype=bool)),
        },
        schema=_FOLD,
    )


def _held(rows: Any) -> Any:
    """the fold's runs as the planner takes them: one row a run, its rows, store bytes and newest time."""
    runs, counts = np.unique(rows.column("run_id").to_numpy(), return_counts=True)
    at = (_BASE + runs * np.timedelta64(60, "s")).astype("datetime64[us]").astype(np.int64) / 1e6
    return pa.table(
        {
            "run": pa.array(runs, pa.int64()),
            "rows": pa.array(counts, pa.int64()),
            "bytes": pa.array(np.full(len(runs), _RUN_BYTES), pa.int64()),
            "at": pa.array(at, pa.float64()),
        }
    )


def _in_runs(rows: Any, ranges: Sequence[tuple[int, int]], above: int | None) -> Any:
    """the rows whose run lies in one of ``ranges``, or above ``above``."""
    run = rows.column("run_id")
    mask = pa.array(np.zeros(rows.num_rows, dtype=bool))
    for low, high in ranges:
        mask = pc.or_(mask, pc.and_(pc.greater_equal(run, low), pc.less_equal(run, high)))
    if above is not None:
        mask = pc.or_(mask, pc.greater(run, above))
    return rows.filter(mask)


def _fold(
    root: Path, previous: FullPart | None, state: Any, runs: Sequence[int], newest: Any = None
) -> tuple[FullPart | None, PiecesPlan, Any]:
    """one fold of the state as the fold's builder will make it: reach the change's runs, take the state's rows of the
    reached ranges and of the new runs (here from ``state``, the state after the change, in place of reading the side
    pieces), plan, write. Answers the part, the plan and the rows handed."""
    pieces = () if previous is None else pieces_of(previous)
    reached = reach(pieces, pa.array(runs, pa.int64()))
    top = pieces[-1].last if pieces else None
    handed = _in_runs(state, reached.ranges, top) if pieces else state
    planned = plan(_PART, reached, _held(handed), _YOUNG)
    if planned.merged_in:
        # a merge takes pieces the change did not reach: the fold reads their side pieces too
        handed = pa.concat_tables([handed, _in_runs(state, [(one.first, one.last) for one in planned.merged_in], None)])
    part = write_state_pieces(
        root,
        _TABLE,
        _SCOPE,
        "inc:1",
        handed,
        planned,
        part=_PART,
        previous=previous,
        key=_KEY,
        runs=_RUNS,
        stored=_FOLDED.as_stored,
        newest=newest_index(state, _KEY, _RUNS) if newest is None else newest,
    )
    return part, planned, handed


def _files(root: Path) -> set[str]:
    """every file under the fulls' parts directory, relative to the root."""
    return {str(path.relative_to(root)) for path in (root / ".fulls").rglob("*") if path.is_file()}


def _bare(rows: Any) -> Any:
    return rows.replace_schema_metadata(None)


def _sorted(rows: Any) -> Any:
    return rows.sort_by([(column, "ascending") for column in _KEY])


def _three_folds(root: Path) -> tuple[list[FullPart], Any]:
    """a state's first fold (ten runs), a fold of one new run, then a fold that rewrites run 10 and adds run 12."""
    state = _rows(range(1, 11))
    first, _, _ = _fold(root, None, state, range(1, 11))
    assert first is not None
    state = pa.concat_tables([state, _rows([11])])
    second, _, _ = _fold(root, first, state, [11])
    assert second is not None
    state = pa.concat_tables(
        [state.filter(pc.not_equal(state.column("run_id"), 10)), _rows([10], votes=7), _rows([12])]
    )
    third, _, _ = _fold(root, second, state, [10, 12])
    assert third is not None
    return [first, second, third], state


def test_a_state_written_as_pieces_2_has_no_whole_file(tmp_path: Path) -> None:
    part, planned, _ = _fold(tmp_path, None, _rows(range(1, 11)), range(1, 11))
    assert part is not None
    assert part.layout == PIECES_2_LAYOUT
    assert part.file is None
    assert part.newest_index is not None and part.keep is None
    assert len(part.pieces) == len(planned.written) > 1
    # the volume holds the pieces' store and side files and the newest index: nothing else, no whole file
    assert _files(tmp_path) == set(part.own_files())
    assert len(part.own_files()) == 2 * len(part.pieces) + 1
    # highest range first, each named as the plan named it, and the manifest round-trips it as format 2
    assert [piece.part for piece in part.pieces] == [one.piece.part for one in reversed(planned.written)]
    manifest = FullManifest(term=1, seq=1, previous=None, tables={_TABLE: FullTable("inc:1", (part,))})
    assert b'"format": 2' in manifest.encode()
    assert FullManifest.decode(manifest.encode()) == manifest


def test_the_sum_of_the_pieces_fingerprints_is_the_fingerprint_of_all_the_rows(tmp_path: Path) -> None:
    parts, state = _three_folds(tmp_path)
    for part in parts:
        for piece in part.pieces:
            assert piece.side is not None
            assert piece.fingerprint == rows_fingerprint(read_volume_file(tmp_path / piece.side))
    held = pa.concat_tables([read_volume_file(tmp_path / str(piece.side)) for piece in parts[-1].pieces])
    assert _bare(_sorted(held)).equals(_bare(_sorted(state)))
    assert parts[-1].fingerprint == rows_fingerprint(state)
    assert parts[-1].rows == state.num_rows


def test_each_store_piece_is_its_side_rows_as_stored(tmp_path: Path) -> None:
    parts, _ = _three_folds(tmp_path)
    for piece in parts[-1].pieces:
        side = read_volume_file(tmp_path / str(piece.side))
        store = read_volume_file(tmp_path / piece.file)
        assert _bare(store).equals(_bare(_FOLDED.as_stored(side)))
        assert store.schema.metadata[COLUMN_TOKENS_KEY]
        assert COLUMN_TOKENS_KEY not in side.schema.metadata
        # its bytes and its side's from the write, as the volume holds them
        assert piece.bytes == (tmp_path / piece.file).stat().st_size
        assert piece.side_bytes == (tmp_path / str(piece.side)).stat().st_size
        assert piece.at == pc.max(pc.cast(side.column("run_at"), pa.int64())).as_py() / 1e6


def test_the_rows_written_are_the_plans_pieces_only(tmp_path: Path) -> None:
    state = _rows(range(1, 11))
    first, _, _ = _fold(tmp_path, None, state, range(1, 11))
    assert first is not None
    before = _files(tmp_path)
    stamps = {file: (tmp_path / file).stat().st_mtime_ns for file in before}
    state = pa.concat_tables(
        [state.filter(pc.not_equal(state.column("run_id"), 10)), _rows([10], votes=7), _rows([11])]
    )
    second, planned, handed = _fold(tmp_path, first, state, [10, 11])
    assert second is not None
    new = _files(tmp_path) - before
    # two files a written piece and the newest index; every kept piece's files named as before, untouched
    assert len(new) == 2 * len(planned.written) + 1
    assert planned.kept and planned.written
    kept = {piece.file for piece in planned.kept}
    for piece in second.pieces:
        if piece.file in kept:
            assert piece in first.pieces
            assert (tmp_path / piece.file).stat().st_mtime_ns == stamps[piece.file]
            assert (tmp_path / str(piece.side)).stat().st_mtime_ns == stamps[str(piece.side)]
    # the rows written: the plan's written pieces' and the rows handed, no more
    written = [piece for piece in second.pieces if piece.file in new]
    assert len(written) == len(planned.written)
    planned_rows = sum(one.piece.rows for one in planned.written)
    assert sum(read_volume_file(tmp_path / str(piece.side)).num_rows for piece in written) == planned_rows
    assert sum(read_volume_file(tmp_path / piece.file).num_rows for piece in written) == planned_rows
    assert handed.num_rows == planned_rows < state.num_rows


def test_rows_outside_the_plans_pieces_or_off_its_counts_are_refused_before_any_write(tmp_path: Path) -> None:
    state = _rows(range(1, 11))
    first, _, _ = _fold(tmp_path, None, state, range(1, 11))
    assert first is not None
    state = pa.concat_tables([state, _rows([11])])
    pieces = pieces_of(first)
    reached = reach(pieces, pa.array([11], pa.int64()))
    planned = plan(_PART, reached, _held(_rows([11])), _YOUNG)
    before = _files(tmp_path)
    arguments: dict[str, Any] = {
        "part": _PART,
        "previous": first,
        "key": _KEY,
        "runs": _RUNS,
        "stored": _FOLDED.as_stored,
        "newest": newest_index(state, _KEY, _RUNS),
    }
    with pytest.raises(ValueError, match="no piece the plan writes"):
        # a kept piece's run handed too: it would be written twice
        write_state_pieces(tmp_path, _TABLE, _SCOPE, "inc:1", _rows([1, 11]), planned, **arguments)
    with pytest.raises(ValueError, match="not the plan's"):
        write_state_pieces(tmp_path, _TABLE, _SCOPE, "inc:1", _rows([11], races=_RACES[:2]), planned, **arguments)
    assert _files(tmp_path) == before


def test_newest_flags_hold_every_groups_newest_and_a_kept_pieces_only_gain(tmp_path: Path) -> None:
    state = _rows(range(1, 11))
    # a race last run in run 3: its newest stays in an old piece
    state = pa.concat_tables([state, _rows([3], races=("mayor",))])
    first, _, _ = _fold(tmp_path, None, state, range(1, 11))
    assert first is not None
    state = pa.concat_tables([state, _rows([11])])
    # an index naming run 5 too (as a renewal after a delete would): the kept piece holding it gains its flag
    newest = pa.concat_tables([newest_index(state, _KEY, _RUNS), newest_index(_rows([5]), _KEY, _RUNS)])
    second, planned, _ = _fold(tmp_path, first, state, [11], newest=newest)
    assert second is not None
    at = instant_seconds(state.column("run_at"))
    truth = np.unique(newest_runs(state, _KEY, "run_id", at).to_numpy())
    for run in truth:
        assert any(piece.newest and piece.first <= run <= piece.last for piece in second.pieces), run
    by_file = {piece.file: piece for piece in first.pieces}
    for piece in second.pieces:
        old = by_file.get(piece.file)
        assert piece.first is not None and piece.last is not None
        if old is not None:
            assert piece.newest >= old.newest
        holds = any(piece.first <= run <= piece.last for run in (*truth, 5))
        assert piece.newest == (holds or (old is not None and old.newest))
    gained = [piece for piece in second.pieces if piece.first is not None and piece.first <= 5 <= int(piece.last or 0)]
    assert gained and gained[0].newest and not by_file[gained[0].file].newest


def test_a_keep_index_is_written_beside_the_pieces_and_read_back(tmp_path: Path) -> None:
    state = _rows(range(1, 5))
    reached = reach((), pa.array(range(1, 5), pa.int64()))
    planned = plan(_PART, reached, _held(state), _YOUNG)
    keep = pa.table({"run_id": pa.array([1, 2, 3, 4], pa.int64()), "kind": pa.array(["run"] * 4)})
    newest = newest_index(state, _KEY, _RUNS)
    part = write_state_pieces(
        tmp_path,
        _TABLE,
        _SCOPE,
        "inc:1",
        state,
        planned,
        part=_PART,
        previous=None,
        key=_KEY,
        runs=_RUNS,
        stored=_FOLDED.as_stored,
        newest=newest,
        keep=keep,
    )
    assert part is not None and part.keep is not None and part.newest_index is not None
    assert _bare(read_volume_file(tmp_path / part.keep)).equals(keep)
    assert _bare(read_volume_file(tmp_path / part.newest_index)).equals(newest)
    assert part.keep in part.own_files() and part.newest_index in part.own_files()


def test_a_plan_that_leaves_no_piece_writes_nothing(tmp_path: Path) -> None:
    state = _rows([1, 2])
    first, _, _ = _fold(tmp_path, None, state, [1, 2])
    assert first is not None
    before = _files(tmp_path)
    pieces = pieces_of(first)
    reached = reach(pieces, pa.array([1, 2], pa.int64()))
    planned = plan(_PART, reached, _held(state.slice(0, 0)), _YOUNG)
    assert planned.dropped and not planned.written and not planned.kept
    part = write_state_pieces(
        tmp_path,
        _TABLE,
        _SCOPE,
        "inc:1",
        state.slice(0, 0),
        planned,
        part=_PART,
        previous=first,
        key=_KEY,
        runs=_RUNS,
        stored=_FOLDED.as_stored,
        newest=newest_index(state.slice(0, 0), _KEY, _RUNS),
    )
    assert part is None
    assert _files(tmp_path) == before


def test_pieces_of_gives_the_planner_each_piece_from_the_manifest(tmp_path: Path) -> None:
    part, _, _ = _fold(tmp_path, None, _rows(range(1, 11)), range(1, 11))
    assert part is not None
    pieces = pieces_of(part)
    assert [piece.first for piece in pieces] == sorted(int(piece.first or 0) for piece in part.pieces)
    for planned_piece in pieces:
        (piece,) = [one for one in part.pieces if one.file == planned_piece.file]
        tier = tier_of(piece.part)
        assert tier is not None
        assert (planned_piece.part, planned_piece.level, planned_piece.rows) == (piece.part, tier[1], piece.rows)
        assert (planned_piece.bytes, planned_piece.at) == (piece.bytes, piece.at)
    with pytest.raises(ValueError, match="not cut by the stable cut"):
        pieces_of(FullPart(scope=_SCOPE, file="x.arrow", version="inc:1", rows=0))
