"""The writer's readers find a piece's runs by its run list, not its range (design
``design-copy-writes-only-what-changed.md`` section 4, test T9's fold half, order C11; owner rulings 2026-12-07).

Run 16 (2026-12-07) was a newest-first backfill: each state's first load held each office's newest run, spread over
the night, so its pieces spanned wide run ranges, and every older run backfilled after lay inside one of them. Read by
range, a fold took such a run into the held piece whose range covers it and rewrote that piece whole, up to its cap,
at every fold (``diagnosis-copy-apply-rewrites-unchanged-rows-run16-2026-12-07.md`` section 5). Read by run list, a run
no piece's list names is a piece of its own whatever its number. The contract here:

- T9, the fold's half: a backfill of older runs, each inside a held piece's range, through the real fold over four
  states and 60 folds: no fold rewrites a held piece; a fold writes its run's own piece and at most one band merge of
  small pieces (each at most its class's cap), reads no side piece but those the merge takes, and the bytes it writes
  are its own piece's, the merge's and the newest index's, counted at the volume's front door;
- ``pieces_of`` gives each piece its run list from its side file's footer, refuses a list that does not match the
  manifest, and reads the level of every name form (a marked name past the 60-character scope has no range);
- ``write_state_pieces`` places a row by the written pieces' run lists, so two written pieces may overlap in range;
- ``newest_flags`` flags a piece by its run list: a wide piece is not flagged for a newest run a narrower piece inside
  its range holds;
- the keep rule's ``held`` reader reads only the pieces whose lists name a run asked, and a prefix clearing a whole
  state reaches every piece even when a piece's range starts on a run it no longer holds.

Rows carry a 1,000-byte note so a piece's bytes follow its rows, as at real size.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
import numpy as np  # noqa: E402

from threetears.core.collections import delta_fold, full_pieces, run_pieces  # noqa: E402
from threetears.core.collections.copy_parts import part_name, run_list, tier_of  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_fold import FoldedTable, fold_round  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule, KeptChange, Removed  # noqa: E402
from threetears.core.collections.full_newest import PIECES_SCHEMA, newest_flags, newest_index  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullPart,
    FullTable,
    current_full_manifest,
    pieces_of,
    publish_full_manifest,
    write_state_pieces,
)

_TABLE = "projections"
_KEY = ("state", "run_id", "race")
_RUNS = ("run_id", "run_at")
_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("race", pa.string()),
        pa.field("run_at", pa.timestamp("us", tz="UTC")),
        pa.field("votes", pa.int64()),
        pa.field("note", pa.string()),
    ]
)
_RACES = ("gov", "sen", "house")
_BASE = datetime(2026, 12, 7, 1, tzinfo=UTC)
_NOTE_BYTES = 1_000
#: the caps planned with, as ``test_delta_fold_pieces_backfill``: about ten runs a young piece, a lone run's piece
#: small; settled three times young, as the planner's 24 MiB is three times its 8 MiB
_YOUNG_CAP = 32_000
_SETTLED_CAP = 3 * _YOUNG_CAP
#: a run's store bytes as a seed's plan judges them
_SEED_RUN_BYTES = 3_100
#: the backfill's states, each folded at every fold
_STATES = ("VA", "TX", "OH", "PA")
#: each state's first load: each office's newest run, five run numbers apart (four older runs of each office's history
#: lie between two held ones), so the seed's pieces span ranges with the backfill's runs inside them
_OFFICES = 24
_SPACING = 5
_FIRST = 1_000
_FOLDS = 60


class _Young(DeltaKeepRule):
    """keeps every row, with a young horizon of 20 minutes (runs a minute apart): the backfilled runs are settled."""

    young_seconds = 20 * 60.0


def _folded(keep: type[DeltaKeepRule] | None = _Young) -> FoldedTable:
    return FoldedTable(
        name=_TABLE,
        key=_KEY,
        columns=tuple(_SCHEMA.names),
        scope=("state", "state:"),
        runs=_RUNS,
        store=_SCHEMA,
        keep=keep,
    )


def _caps(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (full_pieces, run_pieces):
        monkeypatch.setattr(module, "YOUNG_PIECE_BYTES", _YOUNG_CAP)
        monkeypatch.setattr(module, "SETTLED_PIECE_BYTES", _SETTLED_CAP)


def _rows(state: str, runs: Sequence[int], races: Sequence[str] = _RACES) -> Any:
    run = np.repeat(np.asarray(runs, dtype=np.int64), len(races))
    count = len(run)
    at = np.datetime64(_BASE.replace(tzinfo=None), "us") + run * np.timedelta64(60, "s")
    notes = pc.utf8_rpad(pc.cast(pa.array(run * 10), pa.string()), width=_NOTE_BYTES, padding=".")
    return pa.table(
        {
            "state": pa.array(np.full(count, state), pa.string()),
            "run_id": pa.array(run),
            "race": pa.array(np.tile(np.asarray(races), len(runs)), pa.string()),
            "run_at": pa.array(at, pa.timestamp("us", tz="UTC")),
            "votes": pa.array(run * 10),
            "note": notes,
        },
        schema=_SCHEMA,
    )


def _held_runs(rows: Any) -> Any:
    numbers, counts = np.unique(rows.column("run_id").to_numpy(), return_counts=True)
    at = np.asarray([(_BASE + timedelta(minutes=int(run))).timestamp() for run in numbers])
    return pa.table(
        {
            "run": pa.array(numbers, pa.int64()),
            "rows": pa.array(counts, pa.int64()),
            "bytes": pa.array(np.full(len(numbers), _SEED_RUN_BYTES), pa.int64()),
            "at": pa.array(at, pa.float64()),
        }
    )


def _write(
    root: Path,
    state: str,
    rows: Any,
    planned: full_pieces.PiecesPlan,
    previous: FullPart | None,
    state_rows: Any,
    *,
    folded: FoldedTable | None = None,
    keep: Any = None,
    version: str = "inc:1",
) -> FullPart:
    part = write_state_pieces(
        root,
        _TABLE,
        f"state:{state}",
        version,
        rows,
        planned,
        part=part_name(state),
        previous=previous,
        key=_KEY,
        runs=_RUNS,
        stored=(folded or _folded()).as_stored,
        newest=newest_index(state_rows, _KEY, _RUNS),
        keep=keep,
    )
    assert part is not None
    return part


def _seed(root: Path, state: str, runs: Sequence[int]) -> FullPart:
    """a state's first pieces, planned from nothing and written."""
    rows = _rows(state, runs)
    planned = full_pieces.plan(
        part_name(state), full_pieces.reach((), pa.array([], pa.int64())), _held_runs(rows), _Young.young_seconds
    )
    return _write(root, state, rows, planned, None, rows)


def _publish(root: Path, parts: Sequence[FullPart], version: str = "inc:1") -> None:
    publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version=version, parts=tuple(parts))})


def _asked(
    root: Path,
    rows: Any,
    count: int,
    token: str,
    states: Sequence[str],
    *,
    folded: FoldedTable | None = None,
    clears: Sequence[dict[str, Any]] = (),
) -> None:
    """one fold round of a delta of ``rows`` (and ``clears``), every state of ``states`` asked by a copy."""
    delta = TableDelta(name=_TABLE, types={field.name: field.type for field in _SCHEMA}, key=_KEY)
    if clears:
        delta.clears(list(clears))
    if rows is not None:
        delta.arrow(rows, ["run_at", "votes", "note"])
    file = write_delta_file(root, delta, versioned_write_id(5, f"w{count:04d}"))
    size = (root / file).stat().st_size
    shares = tuple((_TABLE, f"state:{state}", file, token, size) for state in states)
    answer = as_the_pool(
        fold_round,
        str(root),
        1,
        ((folded or _folded()).plain(),),
        (),
        shares,
        (),
        (),
        (),
        (),
        "keep",
        None,
        (),
        ((_TABLE, tuple(f"state:{state}" for state in states)),),
    )
    assert answer[3] == "folded", answer


def _current(root: Path, state: str) -> FullPart:
    manifest = current_full_manifest(root)
    assert manifest is not None
    return next(part for part in manifest.tables[_TABLE].parts if part.scope == f"state:{state}")


def _held(root: Path, part: FullPart) -> list[dict[str, Any]]:
    rows = [read_volume_file(root / str(piece.side)).select(list(_SCHEMA.names)) for piece in part.pieces]
    return sorted(pa.concat_tables(rows).to_pylist(), key=lambda row: (row["race"], row["run_id"]))


class _Volume:
    """the fold's reads of a full's files (``delta_fold.read_volume_file``) and the files it renames into place
    (``os.rename``), counted by spies on public names."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.reads: list[str] = []
        self.writes: list[str] = []
        read, rename = read_volume_file, os.rename

        def reading(path: Path, *args: Any, **kwargs: Any) -> Any:
            if Path(path).is_relative_to(root / ".fulls" / "parts"):
                self.reads.append(str(Path(path).relative_to(root)))
            return read(path, *args, **kwargs)

        def renaming(source: Any, final: Any, *args: Any, **kwargs: Any) -> None:
            rename(source, final, *args, **kwargs)
            if Path(final).is_relative_to(root / ".fulls" / "parts"):
                self.writes.append(str(Path(final).relative_to(root)))

        monkeypatch.setattr(delta_fold, "read_volume_file", reading)
        monkeypatch.setattr(os, "rename", renaming)

    def clear(self) -> None:
        self.reads.clear()
        self.writes.clear()


class _Plans:
    """every plan the fold makes (``full_pieces.plan``, public), kept by a spy, with the state its names say."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[tuple[str, full_pieces.PiecesPlan]] = []
        planning = full_pieces.plan

        def spying(scope_part: str, *args: Any, **kwargs: Any) -> full_pieces.PiecesPlan:
            made = planning(scope_part, *args, **kwargs)
            self.made.append((scope_part, made))
            return made

        monkeypatch.setattr(full_pieces, "plan", spying)


def _listed(piece: Any) -> list[int]:
    assert piece.runs is not None
    return [int(run) for run in piece.runs.column("run").to_pylist()]


# --- T9, the fold's half ------------------------------------------------------------------------------------------


def test_a_newest_first_backfill_inside_held_ranges_writes_each_run_s_own_piece_and_never_a_held_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a fold adding a run older than its state's newest, inside a held piece's run range, rewrites a held
    piece (read by range, the fold took the run into the piece covering it and rewrote that piece, up to its cap, at
    every fold: run 16's carry), reads a side piece its one merge does not take, or writes more than the run's own
    piece, one band merge of small pieces (each at most its class's cap) and the newest index; or if the full is not
    every change's rows. Four states, 60 folds each, every fold's bytes written counted at the volume."""
    _caps(monkeypatch)
    seeded = [_FIRST + _SPACING * office for office in range(_OFFICES)]
    parts = [_seed(tmp_path, state, seeded) for state in _STATES]
    _publish(tmp_path, parts)
    for part in parts:
        ranges = [(piece.first, piece.last) for piece in part.pieces]
        assert any(int(last or 0) - int(first or 0) >= _SPACING for first, last in ranges), ranges
    # the backfill: every run between two held ones, newest first (each older than the last)
    backfill = sorted(set(range(_FIRST, seeded[-1])) - set(seeded), reverse=True)[:_FOLDS]
    # most lie inside a held piece's range: read by range, each such fold would rewrite that piece
    inside = [run for run in backfill if any(int(p.first or 0) <= run <= int(p.last or 0) for p in parts[0].pieces)]
    assert len(inside) * 2 > len(backfill), (len(inside), [(p.first, p.last) for p in parts[0].pieces])
    plans = _Plans(monkeypatch)
    volume = _Volume(monkeypatch, tmp_path)
    held = list(seeded)
    merges = 0
    own_bytes = 0
    merge_bytes = 0
    for step, run in enumerate(backfill, start=1):
        befores = {state: _current(tmp_path, state) for state in _STATES}
        volume.clear()
        plans.made.clear()

        _asked(
            tmp_path,
            pa.concat_tables([_rows(state, [run]) for state in _STATES]),
            step,
            f"inc:{step + 1}",
            _STATES,
        )

        held.append(run)
        assert len(plans.made) == len(_STATES), "one plan a state"
        for state, made in plans.made:
            before, after = befores[state], _current(tmp_path, state)
            assert not [one for one in made.written if one.why == "rewritten"], f"fold {step} {state} rewrote a piece"
            merged = [one for one in made.written if one.why == "merged"]
            assert len(merged) <= 1, f"fold {step} {state} made {len(merged)} merges"
            merges += len(merged)
            for one in merged:
                cap = _YOUNG_CAP if one.piece.level == full_pieces.YOUNG_LEVEL else _SETTLED_CAP
                assert one.piece.bytes <= cap, f"fold {step} {state}: a merge planned over its cap"
                assert all(piece.bytes < cap // 2 for piece in one.takes), f"fold {step} {state}: a big piece merged"
            cut = [one for one in made.written if one.why == "cut"]
            # the run's own piece, or the run inside the one merge (its rows small)
            assert [_listed(one.piece) for one in cut] in ([[run]], []), f"fold {step} {state}: {cut}"
            if not cut:
                assert merged and run in _listed(merged[0].piece), f"fold {step} {state}: the run's piece is gone"
            # read: the merge's takes' side pieces, nothing else of the state's pieces
            sides = {str(piece.file): str(piece.side) for piece in before.pieces}
            taken = {str(piece.file) for one in merged for piece in one.takes}
            read_sides = {file for file in volume.reads if file in set(sides.values())}
            assert read_sides == {sides[file] for file in taken}, f"fold {step} {state} read {read_sides}"
            # written: the run's piece, the merge and the newest index, by the files renamed into place
            old_files = {piece.file for piece in before.pieces}
            fresh = [piece for piece in after.pieces if piece.file not in old_files]
            assert len(fresh) == len(cut) + len(merged)
            files = {str(piece.file) for piece in fresh} | {str(piece.side) for piece in fresh}
            assert files | {str(after.newest_index)} <= set(volume.writes), f"fold {step} {state}"
            for piece in fresh:
                size = int(piece.bytes or 0) + int(piece.side_bytes or 0)
                if piece.first == piece.last == run:
                    own_bytes += size
                    # the run's own piece holds its three rows only: what the fold writes follows its change
                    assert piece.rows == len(_RACES), f"fold {step} {state}: {piece.rows} rows in the run's piece"
                else:
                    merge_bytes += size
                    assert int(piece.bytes or 0) <= _SETTLED_CAP, f"fold {step} {state}: a merge over the cap"
            # every kept piece keeps its files and name
            kept = {(piece.file, piece.side, piece.part) for piece in after.pieces}
            for piece in before.pieces:
                if str(piece.file) not in taken:
                    assert (piece.file, piece.side, piece.part) in kept, f"fold {step} {state}: {piece.part} moved"
        # nothing written but the states' pieces and newest indexes
        written_states = {str(_current(tmp_path, state).newest_index) for state in _STATES}
        for state in _STATES:
            after = _current(tmp_path, state)
            before_files = {piece.file for piece in befores[state].pieces}
            for piece in after.pieces:
                if piece.file not in before_files:
                    written_states |= {str(piece.file), str(piece.side)}
        assert set(volume.writes) == written_states, f"fold {step}: wrote {set(volume.writes) - written_states}"
    for state in _STATES:
        assert _held(tmp_path, _current(tmp_path, state)) == sorted(
            _rows(state, held).to_pylist(), key=lambda row: (row["race"], row["run_id"])
        ), f"{state}: the full holds every change's rows"
    assert merges > 0, "the backfill's small pieces merged by band"
    print(f"{_FOLDS} folds x {len(_STATES)} states: own pieces {own_bytes:,} bytes, merges {merge_bytes:,} bytes")


# --- pieces_of: run lists and names --------------------------------------------------------------------------------


def test_pieces_of_gives_each_piece_its_run_list_from_its_side_footer_and_refuses_a_false_one(tmp_path: Path) -> None:
    """Flips if ``pieces_of`` with the volume's root does not give each piece the run list of its own rows (read from
    its side file's footer), gives one without the root, or takes a list that does not add up to the manifest's
    rows."""
    part = _seed(tmp_path, "VA", range(1, 41))
    assert len(part.pieces) > 1
    pieces = pieces_of(part, tmp_path)
    for piece in pieces:
        (entry,) = [one for one in part.pieces if one.file == piece.file]
        rows = read_volume_file(tmp_path / str(entry.side))
        truth = run_list(rows, "run_id", "run_at")
        assert piece.runs is not None and piece.runs.equals(truth), piece.part
    assert all(piece.runs is None for piece in pieces_of(part)), "no root: nothing read"
    # a manifest whose range no longer holds the list's first run: the list is refused, never routed by
    entry = part.pieces[0]
    damaged = replace(part, pieces=(replace(entry, first=int(entry.first or 0) + 1), *part.pieces[1:]))
    with pytest.raises(ValueError, match="run list"):
        pieces_of(damaged, tmp_path)


def test_pieces_of_reads_a_marked_name_past_the_ranged_scope_without_its_range(tmp_path: Path) -> None:
    """Flips if ``pieces_of`` refuses (or misreads the level of) a writer's marked piece whose scope's part name is
    over 60 characters, so its name carries no range (``copy_parts.tier_part``): the fold's pieces are named by the
    fold's ``seq`` and such a state could never be folded again."""
    state = "S" * 70
    rows = _rows(state, range(1, 6))
    planned = full_pieces.plan(
        part_name(state),
        full_pieces.reach((), pa.array([], pa.int64())),
        _held_runs(rows),
        _Young.young_seconds,
        seq=7,
    )
    part = _write(tmp_path, state, rows, planned, None, rows)
    assert all(tier_of(piece.part) is None for piece in part.pieces), "a long scope's marked name has no range"
    pieces = pieces_of(part, tmp_path)
    assert [piece.level for piece in pieces] == [one.piece.level for one in planned.written]
    assert [_listed(piece) for piece in pieces] == [_listed(one.piece) for one in planned.written]


# --- write_state_pieces: rows by run list --------------------------------------------------------------------------


def test_rows_are_placed_by_run_list_when_written_pieces_overlap_in_range(tmp_path: Path) -> None:
    """Flips if ``write_state_pieces`` places rows by range: a fold read by run list rewrites a piece of range 1-20
    (runs 1 and 20, run 20 changed) and writes run 10, which no piece held, as a piece of its own inside that range.
    By range, run 20's rows would land in run 10's piece, or be refused."""
    first_rows = _rows("VA", [1, 20])
    first = _seed(tmp_path, "VA", [1, 20])
    assert [(piece.first, piece.last) for piece in first.pieces] == [(1, 20)]
    # each piece's list as the fold has it (``pieces_of`` with the root): built here from the seed's rows
    pieces = tuple(replace(piece, runs=run_list(first_rows, "run_id", "run_at")) for piece in pieces_of(first))
    reached = full_pieces.reach(pieces, pa.array([20, 10], pa.int64()), by_runs=True)
    assert reached.touched == (0,)
    changed = pa.concat_tables([_rows("VA", [1]), _rows("VA", [20]), _rows("VA", [10])])
    planned = full_pieces.plan(part_name("VA"), reached, _held_runs(changed), _Young.young_seconds, seq=2)
    ranges = sorted((one.piece.first, one.piece.last) for one in planned.written)
    assert ranges == [(1, 20), (10, 10)], ranges
    part = _write(tmp_path, "VA", changed, planned, first, changed, version="inc:2")
    for piece in part.pieces:
        runs = sorted(set(read_volume_file(tmp_path / str(piece.side)).column("run_id").to_pylist()))
        assert runs == ([10] if (piece.first, piece.last) == (10, 10) else [1, 20]), (piece.part, runs)


# --- newest flags by run list ----------------------------------------------------------------------------------------


def test_newest_flags_judge_a_piece_with_a_run_list_by_its_list() -> None:
    """Flips if a piece with a run list is flagged for a newest run its range holds but its list does not (a wide
    piece of runs 1 and 100 around a narrow piece of run 50, which holds the newest): a start would load it before it
    serves for nothing. A piece with no list is still judged by its range."""
    index = pa.table({"race": ["gov"], "run_id": pa.array([50], pa.int64())})
    pieces = pa.table(
        {
            "first": pa.array([1, 50, 40], pa.int64()),
            "last": pa.array([100, 50, 60], pa.int64()),
            "at": [1.0, 2.0, 3.0],
        },
        schema=PIECES_SCHEMA,
    )

    def listed(runs: Sequence[int]) -> Any:
        return pa.table(
            {
                "run": pa.array(runs, pa.int64()),
                "rows": pa.array([1] * len(runs), pa.int64()),
                "at": pa.array([0.0] * len(runs)),
            }
        )

    flags = newest_flags(index, "run_id", pieces, lists=[listed([1, 100]), listed([50]), None])
    assert flags.to_pylist() == [False, True, True]
    assert newest_flags(index, "run_id", pieces).to_pylist() == [True, True, True], "by range with no lists"
    kept = pa.array([True, None, None], pa.bool_())
    assert newest_flags(index, "run_id", pieces, kept, lists=[listed([1, 100]), listed([50]), None]).to_pylist() == [
        True,
        True,
        True,
    ], "a kept piece's flag only gains"


# --- the fold's held reader and a whole-state clear, by run list ---------------------------------------------------


class _AsksHeld(DeltaKeepRule):
    """keeps every row; each change asks ``held`` for run 10, as a rule reading a figure's previous holder back would.
    Its index is the state's distinct runs."""

    @classmethod
    def index(cls, rows: Any) -> Any:
        return pa.table({"run_id": pc.unique(rows.column("run_id").combine_chunks())})

    @classmethod
    def settle(cls, index: Any, written: Any, removed: Removed, held: Callable[[Any], Any]) -> KeptChange:
        held(pa.array([10], pa.int64()))
        runs = pc.unique(
            pa.concat_arrays([index.column("run_id").combine_chunks(), written.column("run_id").combine_chunks()])
        )
        return KeptChange(index=pa.table({"run_id": runs}), let_go=None)


def _overlapping(root: Path, folded: FoldedTable, *, keep: bool) -> tuple[FullPart, Any]:
    """a state of two pieces whose ranges overlap: a wide one of runs 1 and 20 (range 1-20) and run 10's own, as a fold
    read by run list leaves a backfilled run 10. Published as the full."""
    wide_rows = _rows("VA", [1, 20])
    first = _write(
        root,
        "VA",
        wide_rows,
        full_pieces.plan(part_name("VA"), full_pieces.reach((), pa.array([], pa.int64())), _held_runs(wide_rows), None),
        None,
        wide_rows,
        folded=folded,
        keep=_AsksHeld.index(wide_rows) if keep else None,
    )
    pieces = tuple(replace(piece, runs=run_list(wide_rows, "run_id", "run_at")) for piece in pieces_of(first))
    late = _rows("VA", [10])
    state = pa.concat_tables([wide_rows, late])
    planned = full_pieces.plan(
        part_name("VA"),
        full_pieces.reach(pieces, pa.array([10], pa.int64()), by_runs=True),
        _held_runs(late),
        None,
        seq=2,
    )
    part = _write(
        root,
        "VA",
        late,
        planned,
        first,
        state,
        folded=folded,
        keep=_AsksHeld.index(state) if keep else None,
        version="inc:2",
    )
    assert sorted((int(piece.first or 0), int(piece.last or 0)) for piece in part.pieces) == [(1, 20), (10, 10)]
    _publish(root, [part], version="inc:2")
    return part, state


def test_held_reads_only_the_piece_whose_run_list_names_the_run_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the keep rule's ``held`` reader reads a piece whose range holds the run asked but whose run list does
    not: run 10 is asked, the wide piece (runs 1 and 20, range 1-20) must not be read, run 10's own piece must."""
    folded = _folded(_AsksHeld)
    before, state = _overlapping(tmp_path, folded, keep=True)
    wide = next(piece for piece in before.pieces if piece.first == 1)
    narrow = next(piece for piece in before.pieces if piece.first == 10)
    volume = _Volume(monkeypatch, tmp_path)

    _asked(tmp_path, _rows("VA", [30]), 3, "inc:3", ["VA"], folded=folded)

    assert str(narrow.side) in volume.reads, "run 10's piece read for held"
    assert str(wide.side) not in volume.reads, "the wide piece's range holds run 10, its list does not: not read"
    after = _current(tmp_path, "VA")
    assert _held(tmp_path, after) == sorted(
        pa.concat_tables([state, _rows("VA", [30])]).to_pylist(), key=lambda row: (row["race"], row["run_id"])
    )


def test_a_prefix_clearing_the_state_reaches_a_piece_whose_range_starts_on_a_run_it_no_longer_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a change clearing a whole state (a prefix naming no run) misses a piece: the wide piece's range starts
    at run 1, which it no longer holds after run 1 is deleted, so naming each piece by its range's first would name a
    run no list holds. After the clear and one new run, the full holds the new run's rows alone."""
    _caps(monkeypatch)
    folded = _folded(None)
    _overlapping(tmp_path, folded, keep=False)
    delta = TableDelta(name=_TABLE, types={field.name: field.type for field in _SCHEMA}, key=_KEY)
    delta.deletes([["VA", 1, race] for race in _RACES])
    file = write_delta_file(tmp_path, delta, versioned_write_id(5, "w0003"))
    share = (_TABLE, "state:VA", file, "inc:3", (tmp_path / file).stat().st_size)
    answer = as_the_pool(
        fold_round,
        str(tmp_path),
        1,
        (folded.plain(),),
        (),
        (share,),
        (),
        (),
        (),
        (),
        "keep",
        None,
        (),
        ((_TABLE, ("state:VA",)),),
    )
    assert answer[3] == "folded", answer
    wide = next(piece for piece in pieces_of(_current(tmp_path, "VA"), tmp_path) if piece.first == 1)
    assert _listed(wide) == [20], "the wide piece keeps its range 1-20 and holds run 20 alone"

    _asked(tmp_path, _rows("VA", [40]), 4, "inc:4", ["VA"], folded=folded, clears=[{"state": "VA"}])

    after = _current(tmp_path, "VA")
    assert _held(tmp_path, after) == sorted(_rows("VA", [40]).to_pylist(), key=lambda row: (row["race"], row["run_id"]))
