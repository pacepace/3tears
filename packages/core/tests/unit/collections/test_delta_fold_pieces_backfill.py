"""A newest-first backfill folded by pieces (design ``design-copy-writes-only-what-changed.md`` section 4 and test T9;
owner ruling 2026-12-07: a run below a state's lowest piece becomes a new piece of its own, never joins the lowest).

Run 16 (2026-12-07): a backfill brings runs older than every run a state holds. The writer's planner joined such a run
to the state's lowest piece (``full_pieces.reach``, a run below every piece), so each fold rewrote that piece, up to
its cap (24 MiB settled), to add one run. The contract here, counted at the volume's front door (the files the fold
reads and renames into place) over 30 folds, each adding one run older than every held run:

- the change reaches no piece: the fold reads no side piece but those its one merge takes, and the previous lowest
  piece keeps its files unless that merge takes it;
- the fold writes the new run's piece, at most one band merge of small pieces (at most its class's cap) and the newest
  index, nothing else;
- the piece count stays within the planner's bound (``SMALL_PIECES_MERGE_AT + 1`` small pieces a (class, band) after
  a fold, the writer making one merge a fold), and the full is a fresh fold of every change, every file it names there.

Rows carry a 1,000-byte note so a piece's bytes follow its rows, as at real size.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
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
from threetears.core.collections.copy_parts import part_name  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_fold import FoldedTable, fold_round  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule  # noqa: E402
from threetears.core.collections.full_newest import newest_index  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullPart,
    FullTable,
    current_full_manifest,
    pieces_of,
    publish_full_manifest,
    write_state_pieces,
)

_TABLE = "projections"
_SCOPE = "state:VA"
_PART = part_name("VA")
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
#: the caps planned with, as ``test_delta_fold_pieces_merge``: about ten runs a young piece, a lone run's piece small;
#: settled three times young, as the planner's 24 MiB is three times its 8 MiB
_YOUNG_CAP = 32_000
_SETTLED_CAP = 3 * _YOUNG_CAP
#: a run's store bytes as the seed's plan judges them
_SEED_RUN_BYTES = 3_100
#: the held runs before the backfill: their lowest piece is what the old rule rewrote each fold
_HELD = range(1_001, 1_031)
_FOLDS = 30


class _Young(DeltaKeepRule):
    """keeps every row, with a young horizon of 20 minutes (runs a minute apart): backfilled runs are settled."""

    young_seconds = 20 * 60.0


def _caps(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (full_pieces, run_pieces):
        monkeypatch.setattr(module, "YOUNG_PIECE_BYTES", _YOUNG_CAP)
        monkeypatch.setattr(module, "SETTLED_PIECE_BYTES", _SETTLED_CAP)


def _rows(runs: Sequence[int]) -> Any:
    run = np.repeat(np.asarray(runs, dtype=np.int64), len(_RACES))
    count = len(run)
    at = np.datetime64(_BASE.replace(tzinfo=None), "us") + run * np.timedelta64(60, "s")
    notes = pc.utf8_rpad(pc.cast(pa.array(run * 10), pa.string()), width=_NOTE_BYTES, padding=".")
    return pa.table(
        {
            "state": pa.array(np.full(count, "VA"), pa.string()),
            "run_id": pa.array(run),
            "race": pa.array(np.tile(np.asarray(_RACES), len(runs)), pa.string()),
            "run_at": pa.array(at, pa.timestamp("us", tz="UTC")),
            "votes": pa.array(run * 10),
            "note": notes,
        },
        schema=_SCHEMA,
    )


_FOLDED = FoldedTable(
    name=_TABLE,
    key=_KEY,
    columns=tuple(_SCHEMA.names),
    scope=("state", "state:"),
    runs=_RUNS,
    store=_SCHEMA,
    keep=_Young,
)


def _seed(root: Path) -> FullPart:
    rows = _rows(_HELD)
    numbers, counts = np.unique(rows.column("run_id").to_numpy(), return_counts=True)
    at = np.asarray([(_BASE + timedelta(minutes=int(run))).timestamp() for run in numbers])
    held = pa.table(
        {
            "run": pa.array(numbers, pa.int64()),
            "rows": pa.array(counts, pa.int64()),
            "bytes": pa.array(np.full(len(numbers), _SEED_RUN_BYTES), pa.int64()),
            "at": pa.array(at, pa.float64()),
        }
    )
    planned = full_pieces.plan(_PART, full_pieces.reach((), pa.array([], pa.int64())), held, _Young.young_seconds)
    part = write_state_pieces(
        root,
        _TABLE,
        _SCOPE,
        "inc:1",
        rows,
        planned,
        part=_PART,
        previous=None,
        key=_KEY,
        runs=_RUNS,
        stored=_FOLDED.as_stored,
        newest=newest_index(rows, _KEY, _RUNS),
    )
    assert part is not None
    publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version="inc:1", parts=(part,))})
    return part


def _asked(root: Path, rows: Any, count: int, token: str) -> None:
    delta = TableDelta(name=_TABLE, types={field.name: field.type for field in _SCHEMA}, key=_KEY)
    delta.arrow(rows, ["run_at", "votes", "note"])
    file = write_delta_file(root, delta, versioned_write_id(5, f"w{count:04d}"))
    share = (_TABLE, _SCOPE, file, token, (root / file).stat().st_size)
    answer = as_the_pool(
        fold_round,
        str(root),
        1,
        (_FOLDED.plain(),),
        (),
        (share,),
        (),
        (),
        (),
        (),
        "keep",
        None,
        (),
        ((_TABLE, (_SCOPE,)),),
    )
    assert answer[3] == "folded", answer


def _current(root: Path) -> FullPart:
    manifest = current_full_manifest(root)
    assert manifest is not None
    return next(part for part in manifest.tables[_TABLE].parts if part.scope == _SCOPE)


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


class _Plans:
    """every plan the fold makes (``full_pieces.plan``, public), kept by a spy, in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[full_pieces.PiecesPlan] = []
        planning = full_pieces.plan

        def spying(*args: Any, **kwargs: Any) -> full_pieces.PiecesPlan:
            made = planning(*args, **kwargs)
            self.made.append(made)
            return made

        monkeypatch.setattr(full_pieces, "plan", spying)


def _held(root: Path, part: FullPart) -> list[dict[str, Any]]:
    rows = [read_volume_file(root / str(piece.side)).select(list(_SCHEMA.names)) for piece in part.pieces]
    return sorted(pa.concat_tables(rows).to_pylist(), key=lambda row: (row["race"], row["run_id"]))


def _bounded(part: FullPart) -> None:
    """the planner's bound: at most ``SMALL_PIECES_MERGE_AT + 1`` small pieces a (class, band), judged as the planner
    judges them (``run_pieces.shapes``), and the state's pieces at most that many a (class, band) present besides its
    big ones."""
    pieces = pieces_of(part)
    shaped = run_pieces.shapes(
        pa.table(
            {
                "rows": pa.array([piece.rows for piece in pieces], pa.int64()),
                "bytes": pa.array([piece.bytes for piece in pieces], pa.int64()),
                "at": pa.array([piece.at for piece in pieces], pa.float64()),
            }
        ),
        _Young.young_seconds,
        None,
    ).to_pylist()
    counts: dict[tuple[bool, int], int] = {}
    for one in shaped:
        if not one["full"]:
            counts[(one["young"], one["band"])] = counts.get((one["young"], one["band"]), 0) + 1
    bound = run_pieces.SMALL_PIECES_MERGE_AT + 1
    assert all(count <= bound for count in counts.values()), counts
    big = sum(1 for one in shaped if one["full"])
    assert len(pieces) <= bound * len(counts) + big


def test_a_newest_first_backfill_writes_each_run_s_own_piece_and_never_the_lowest_piece(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a fold adding a run older than every held run reaches a held piece (the old rule joined it to the
    lowest piece and rewrote that piece each fold, up to its cap), reads a side piece its one merge does not take,
    writes anything but the new run's piece, one band merge of small pieces (at most its class's cap) and the newest
    index, or lets the piece count pass the planner's bound; or if the full is not a fresh fold of every change."""
    _caps(monkeypatch)
    _seed(tmp_path)
    plans = _Plans(monkeypatch)
    volume = _Volume(monkeypatch, tmp_path)
    held = list(_HELD)
    merges = 0
    for step in range(1, _FOLDS + 1):
        run = _HELD[0] - step  # older than every held run
        before = _current(tmp_path)
        lowest = min(before.pieces, key=lambda piece: piece.first or 0)
        volume.reads.clear()
        volume.writes.clear()

        _asked(tmp_path, _rows([run]), step, f"inc:{step + 1}")

        after = _current(tmp_path)
        made = plans.made[-1]
        held.insert(0, run)
        assert _held(tmp_path, after) == sorted(_rows(held).to_pylist(), key=lambda row: (row["race"], row["run_id"]))
        manifest = current_full_manifest(tmp_path)
        assert manifest is not None and all((tmp_path / file).exists() for file in manifest.files())
        assert not [one for one in made.written if one.why == "rewritten"], f"fold {step} rewrote a held piece"
        merged = [one for one in made.written if one.why == "merged"]
        assert len(merged) <= 1, f"fold {step} made {len(merged)} merges"
        merges += len(merged)
        taken = {piece.file for one in merged for piece in one.takes}
        assert lowest.file in {piece.file for piece in after.pieces} or lowest.file in taken, (
            f"fold {step}: the previous lowest piece was rewritten"
        )
        sides = {str(piece.file): str(piece.side) for piece in before.pieces}
        read_sides = {file for file in volume.reads if file in set(sides.values())}
        assert read_sides == {sides[str(file)] for file in taken}, f"fold {step} read {read_sides}"
        old_files = {piece.file for piece in before.pieces}
        fresh = [piece for piece in after.pieces if piece.file not in old_files]
        own = [piece for piece in fresh if piece.first == piece.last == run]
        merged_pieces = [piece for piece in fresh if piece not in own]
        assert len(own) + len(merged_pieces) == len(fresh) and len(merged_pieces) == len(merged)
        assert len(own) == 1 or (merged and merged[0].piece.first <= run <= merged[0].piece.last), (
            f"fold {step}: the new run is in its own piece or the one merge"
        )
        for piece in merged_pieces:
            cap = _YOUNG_CAP if merged[0].piece.level == full_pieces.YOUNG_LEVEL else _SETTLED_CAP
            assert int(piece.bytes or 0) <= cap, f"fold {step}: a merge of {piece.bytes} bytes over its cap {cap}"
        assert all(piece.bytes < (_SETTLED_CAP // 2) for one in merged for piece in one.takes), "a big piece merged"
        written_files = {str(piece.file) for piece in fresh} | {str(piece.side) for piece in fresh}
        assert set(volume.writes) == written_files | {str(after.newest_index)}, f"fold {step} wrote {volume.writes}"
        _bounded(after)
    assert merges > 0, "the backfill's small pieces merged by band"
