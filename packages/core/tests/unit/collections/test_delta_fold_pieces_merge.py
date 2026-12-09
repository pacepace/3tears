"""The fold's merge of a state's small pieces (decision 59: a full is the previous full plus what was added; build
plan ``build-plan-full-is-previous-plus-added.md``, order 9c; since order C10 the shared band rule,
``run_pieces.merges``, owner ruling 2026-12-07, which replaced step 5's merge of the oldest adjacent small pieces).

Each fold of a state that adds runs above its pieces adds one small piece. Left alone, a night of folds leaves a state
of hundreds of pieces, and file count bounds a copy's start (8,300 files made start 5 times slower on 2026-11-29). The
planner merges, by count only: when a (class, band) holds ``SMALL_PIECES_MERGE_AT`` small pieces (under half their
class's cap), its oldest merge into one, fewer when a cap binds; the writer makes one merge a fold, the fullest band
first. The fold reads the merged-in pieces' side files (``PiecesPlan.merged_in``) and writes the merged piece. The
contract here:

- at four small young pieces, the fold that makes the fourth merges them: it reads only the three kept small pieces'
  side files and the newest index, writes only the merged piece and the newest index, and every other piece keeps its
  files and name;
- over 200 folds of a state (new runs, rewrites, deletes and cleared runs; one sequence keeping every row with a young
  horizon, so pieces age from young to settled, and one under a keep rule that lets runs go), after every fold: each
  (class, band) holds at most ``SMALL_PIECES_MERGE_AT + 1`` small pieces (its count, and one a merge below may add
  while it waits a fold), so the state holds at most that many a (class, band) besides its big ones; the full holds
  what a from-scratch fold of every change holds, its newest and keep indexes are a fresh build's, and every file its
  manifest names exists; the fold read only the pieces its plan takes (reached, dropped, merged in) and wrote only
  the pieces its plan writes; and a merged piece's store bytes, planned and written, are at most its class's cap,
  every piece merged in being small.

Rows here carry a 1,000-byte note so a piece's bytes follow its rows, as at real size (a run's store bytes are judged
from the part's bytes a row; with tiny rows a file's framing, ~2,600 bytes, would be most of it).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping, Sequence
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
from threetears.core.collections.delta_keep import DeltaKeepRule, KeptChange, Removed  # noqa: E402
from threetears.core.collections.full_newest import newest_index  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    PIECES_2_LAYOUT,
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
_INDEX = pa.schema([("race", pa.string()), ("run_id", pa.int64()), ("run_at", pa.timestamp("us", tz="UTC"))])
_RACES = ("gov", "sen", "house")
_BASE = datetime(2026, 12, 7, 1, tzinfo=UTC)
#: each row's note: what makes a run's bytes (~3,100 store bytes, three rows) follow its rows
_NOTE_BYTES = 1_000
#: the young cap the tests plan with: about ten runs a young piece, a lone run's piece (~5,700 bytes with its framing)
#: small. The settled cap is three times it, as the planner's 24 MiB is three times its 8 MiB
_YOUNG_CAP = 32_000
_SETTLED_CAP = 3 * _YOUNG_CAP
#: a run's store bytes as the seed's plan judges them
_SEED_RUN_BYTES = 3_100
#: the window keep rule's: a race keeps its runs at most this many minutes older than its newest (runs a minute apart)
_WINDOW_MINUTES = 45
#: how many folds each long sequence makes
_FOLDS = 200


def _caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(full_pieces, "YOUNG_PIECE_BYTES", _YOUNG_CAP)
    monkeypatch.setattr(run_pieces, "YOUNG_PIECE_BYTES", _YOUNG_CAP)  # the shared planner cuts and merges by it
    monkeypatch.setattr(full_pieces, "SETTLED_PIECE_BYTES", _SETTLED_CAP)
    monkeypatch.setattr(run_pieces, "SETTLED_PIECE_BYTES", _SETTLED_CAP)  # the shared planner cuts and merges by it


def _rows(runs: Sequence[int], races: Sequence[str] = _RACES, votes: int = 0) -> Any:
    """the state's rows of ``runs``: one a race a run, its time a minute a run after the base, a note of
    :data:`_NOTE_BYTES` naming its run and votes."""
    run = np.repeat(np.asarray(runs, dtype=np.int64), len(races))
    count = len(run)
    at = np.datetime64(_BASE.replace(tzinfo=None), "us") + run * np.timedelta64(60, "s")
    figures = run * 10 + votes
    notes = pc.utf8_rpad(pc.cast(pa.array(figures), pa.string()), width=_NOTE_BYTES, padding=".")
    return pa.table(
        {
            "state": pa.array(np.full(count, "VA"), pa.string()),
            "run_id": pa.array(run),
            "race": pa.array(np.tile(np.asarray(races), len(runs)), pa.string()),
            "run_at": pa.array(at, pa.timestamp("us", tz="UTC")),
            "votes": pa.array(figures),
            "note": notes,
        },
        schema=_SCHEMA,
    )


class _Young(DeltaKeepRule):
    """keeps every row (no index, nothing let go), with a young horizon of 20 minutes (runs a minute apart): a piece
    whose newest run is 20 runs behind the state's newest is settled, so a long sequence holds both classes."""

    young_seconds = 20 * 60.0


def _runs_of(rows: Any) -> Any:
    """each distinct (race, run) of ``rows``, with its time: the window rule's index rows."""
    if rows.num_rows == 0:
        return _INDEX.empty_table()
    runs = rows.group_by(["race", "run_id"]).aggregate([("run_at", "max")])
    return runs.select(["race", "run_id", "run_at_max"]).rename_columns(list(_INDEX.names)).cast(_INDEX)


def _inside(runs: Any) -> tuple[Any, Any]:
    """``runs`` joined to each race's newest time, and per row whether it lies inside its race's window."""
    newest = runs.group_by("race").aggregate([("run_at", "max")])
    joined = runs.join(newest, keys="race")
    edge = pc.subtract(joined.column("run_at_max"), pa.scalar(timedelta(minutes=_WINDOW_MINUTES), pa.duration("us")))
    return joined, pc.greater_equal(joined.column("run_at"), edge)


class _Window(DeltaKeepRule):
    """a monotone rule, both ways (order 9b's toy rule): each race keeps its runs at most :data:`_WINDOW_MINUTES` older
    than its newest. Its index is each held (race, run) with the run's time; a change that removes rows asks ``held``
    for the runs it removed from and each removing race's run just below the lowest of them."""

    young_seconds = _WINDOW_MINUTES * 60.0

    @classmethod
    def keep(cls, rows: Any) -> Any:
        if rows.num_rows == 0:
            return rows
        joined, inside = _inside(rows.select(["race", "run_id", "run_at"]))
        return DeltaKeepRule.kept(rows, joined.filter(pc.invert(inside)).select(["race", "run_id"]))

    @classmethod
    def index(cls, rows: Any) -> Any:
        return _runs_of(rows)

    @classmethod
    def settle(cls, index: Any, written: Any, removed: Removed, held: Callable[[Any], Any]) -> KeptChange:
        everything = any("run_id" not in prefix for prefix in removed.prefixes)
        prefixed = [int(prefix["run_id"]) for prefix in removed.prefixes if "run_id" in prefix]
        from_runs = pa.concat_arrays(
            [removed.keys.column("run_id").combine_chunks().cast(pa.int64()), pa.array(prefixed, pa.int64())]
        )
        if everything:
            from_runs = index.column("run_id").combine_chunks()
        asked = pc.unique(from_runs)
        if len(asked):
            races = pc.unique(
                pa.concat_arrays(
                    [
                        removed.keys.column("race").combine_chunks(),
                        index.column("race").combine_chunks() if removed.prefixes else pa.array([], pa.string()),
                    ]
                )
            )
            lowest = pc.min(asked)
            below = index.filter(
                pc.and_(pc.is_in(index.column("race"), value_set=races), pc.less(index.column("run_id"), lowest))
            )
            if below.num_rows:
                asked = pc.unique(pa.concat_arrays([asked, pa.array([pc.max(below.column("run_id")).as_py()])]))
            rows = held(asked)
            index = pa.concat_tables(
                [index.filter(pc.invert(pc.is_in(index.column("run_id"), value_set=from_runs))), _runs_of(rows)]
            )
            index = _runs_of(index.rename_columns(list(_INDEX.names)))
        index = _runs_of(pa.concat_tables([index, _runs_of(written)]))
        judged = pc.is_in(index.column("race"), value_set=pc.unique(written.column("race")))
        others, mine = index.filter(pc.invert(judged)), index.filter(judged)
        if mine.num_rows == 0:
            return KeptChange(index=others, let_go=None)
        joined, inside = _inside(mine)
        kept = joined.filter(inside).select(list(_INDEX.names))
        let_go = joined.filter(pc.invert(inside)).select(["race", "run_id"])
        return KeptChange(index=pa.concat_tables([others, kept]), let_go=let_go)


def _folded(rule: type[DeltaKeepRule]) -> FoldedTable:
    return FoldedTable(
        name=_TABLE,
        key=_KEY,
        columns=tuple(_SCHEMA.names),
        scope=("state", "state:"),
        runs=_RUNS,
        store=_SCHEMA,
        keep=rule,
    )


def _has_index(rule: type[DeltaKeepRule]) -> bool:
    return rule is _Window


def _seed(root: Path, rule: type[DeltaKeepRule], runs: Sequence[int]) -> FullPart:
    """a state of ``runs``, kept by the rule, written as pieces-2 by the stable cut, and a full naming it."""
    rows = rule.keep(_rows(runs))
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
    planned = full_pieces.plan(_PART, full_pieces.reach((), pa.array([], pa.int64())), held, rule.young_seconds)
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
        stored=_folded(rule).as_stored,
        newest=newest_index(rows, _KEY, _RUNS),
        keep=rule.index(rows) if _has_index(rule) else None,
    )
    assert part is not None
    publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version="inc:1", parts=(part,))})
    return part


def _delta(
    root: Path,
    count: int,
    rows: Any = None,
    *,
    deletes: Sequence[Sequence[Any]] = (),
    clears: Sequence[Mapping[str, Any]] = (),
) -> str:
    """a commit's delta file: ``clears`` first, then ``rows`` written, then ``deletes``."""
    delta = TableDelta(name=_TABLE, types={field.name: field.type for field in _SCHEMA}, key=_KEY)
    if clears:
        delta.clears(list(clears))
    if rows is not None:
        delta.arrow(rows, ["run_at", "votes", "note"])
    delta.deletes([list(key) for key in deletes])
    return write_delta_file(root, delta, versioned_write_id(5, f"w{count:04d}"))


def _asked(root: Path, rule: type[DeltaKeepRule], file: str, token: str) -> None:
    """a fold round with one share of the state, asked by a copy (folded whatever its share of its part)."""
    share = (_TABLE, _SCOPE, file, token, (root / file).stat().st_size)
    answer = as_the_pool(
        fold_round,
        str(root),
        1,
        (_folded(rule).plain(),),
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
    """every read and write of a full's file (``.fulls/parts``) during a fold, counted by spies on public names:
    reads through the fold's volume reader (``delta_fold.read_volume_file``, every read of a full's file the fold
    makes), writes through the one rename that puts each written file in place (``os.rename``)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.reads: list[str] = []
        self.writes: list[str] = []
        # the fold reads through the name it imported (delta_fold binds delta_files.read_volume_file): spied there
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
    """every plan the fold makes (``full_pieces.plan``), kept by a spy, in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[full_pieces.PiecesPlan] = []
        planning = full_pieces.plan

        def spying(*args: Any, **kwargs: Any) -> full_pieces.PiecesPlan:
            made = planning(*args, **kwargs)
            self.made.append(made)
            return made

        monkeypatch.setattr(full_pieces, "plan", spying)


def _order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (row["race"], row["run_id"]))


def _held(root: Path, part: FullPart) -> list[dict[str, Any]]:
    """the state's rows as the full holds them: every piece's side file."""
    rows = [read_volume_file(root / str(piece.side)).select(list(_SCHEMA.names)) for piece in part.pieces]
    return _order(pa.concat_tables(rows).to_pylist() if rows else [])


class _Model:
    """the state's rows as a from-scratch fold of every change holds them, then the rule's ``keep`` over all of it
    (the oracle; a Python row a key, the test's own)."""

    def __init__(self, rule: type[DeltaKeepRule], rows: Any) -> None:
        self.rule = rule
        self.rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.write(rows)
        self.settle()

    def write(self, rows: Any) -> None:
        for row in rows.to_pylist():
            self.rows[(row["state"], row["run_id"], row["race"])] = row

    def delete(self, keys: Collection[tuple[Any, ...]]) -> None:
        for key in keys:
            self.rows.pop(key, None)

    def clear(self, prefix: Mapping[str, Any]) -> None:
        self.rows = {
            key: row for key, row in self.rows.items() if any(row[column] != value for column, value in prefix.items())
        }

    def settle(self) -> None:
        kept = self.rule.keep(self.table()).to_pylist()
        self.rows = {(row["state"], row["run_id"], row["race"]): row for row in kept}

    def table(self) -> Any:
        return pa.Table.from_pylist(_order(list(self.rows.values())), schema=_SCHEMA)


def _rows_of(index: Any, columns: Sequence[str]) -> list[dict[str, Any]]:
    return sorted(index.select(list(columns)).to_pylist(), key=lambda row: tuple(str(row[c]) for c in columns))


def _check(root: Path, model: _Model) -> FullPart:
    """the full against the oracle: its rows, its newest index, its keep index, and every file its manifest names."""
    part = _current(root)
    assert part.layout == PIECES_2_LAYOUT
    assert _held(root, part) == _order(list(model.rows.values())), "the full holds a fresh fold of every change"
    truth = newest_index(model.table(), _KEY, _RUNS)
    held_newest = read_volume_file(root / str(part.newest_index)).replace_schema_metadata(None)
    assert _rows_of(held_newest, truth.column_names) == _rows_of(truth, truth.column_names), "the renewed newest index"
    if _has_index(model.rule):
        assert part.keep is not None
        held_keep = read_volume_file(root / part.keep).replace_schema_metadata(None)
        columns = list(_INDEX.names)
        assert _rows_of(held_keep, columns) == _rows_of(model.rule.index(model.table()), columns), "the keep index"
    else:
        assert part.keep is None
    flagged = [(piece.first, piece.last) for piece in part.pieces if piece.newest]
    for run in truth.column("run_id").to_pylist():
        assert any(first <= run <= last for first, last in flagged), f"group newest run {run} in no flagged piece"
    manifest = current_full_manifest(root)
    assert manifest is not None
    missing = [file for file in manifest.files() if not (root / file).exists()]
    assert not missing, missing
    return part


def _class_cap(level: int) -> int:
    """a merged piece's class cap, by its level (young merges are level 0, settled level 1): the planner's own."""
    return run_pieces.YOUNG_PIECE_BYTES if level == full_pieces.YOUNG_LEVEL else run_pieces.SETTLED_PIECE_BYTES


def _small_by_band(part: FullPart, young_seconds: float | None) -> dict[tuple[bool, int], int]:
    """the state's small pieces counted by (class, band), judged as the planner judges them (``run_pieces.shapes``:
    each piece's newest time against the state's newest, its rows and its store bytes from the manifest)."""
    pieces = pieces_of(part)
    shaped = run_pieces.shapes(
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


def _bounded(part: FullPart, young_seconds: float | None) -> None:
    """the planner's bound (the shared band rule, ``run_pieces.merges``, owner ruling 2026-12-07): a (class, band) of
    ``SMALL_PIECES_MERGE_AT`` small pieces is due, and the writer makes one merge a fold, the fullest band first. So
    after a fold a due band holds at most ``SMALL_PIECES_MERGE_AT + 1`` small pieces: its count, and the one a merge
    of the band below may add while it waits a fold. The state's pieces are then at most that many a (class, band)
    present, besides its big ones, each of which holds at least half the young cap."""
    counts = _small_by_band(part, young_seconds)
    bound = run_pieces.SMALL_PIECES_MERGE_AT + 1
    names = [(piece.first, piece.last, piece.bytes) for piece in sorted(part.pieces, key=lambda p: p.first or 0)]
    over = {group: count for group, count in counts.items() if count > bound}
    assert not over, f"small pieces by (young, band) over {bound}: {over}: {names}"
    big_most = part.store_bytes(Path()) // (run_pieces.YOUNG_PIECE_BYTES // 2)
    assert len(part.pieces) <= bound * len(counts) + big_most, names


def _judge_fold(
    before: FullPart, after: FullPart, made: full_pieces.PiecesPlan, volume: _Volume, *, exact_reads: bool
) -> int:
    """one fold against its plan: the side files read are the pieces the plan takes (each reached piece rewritten or
    dropped, each merged in), never another (``exact_reads``; under a keep rule that asks ``held`` a piece may be read
    for that alone, so only that every taken piece was read); the files written are the written pieces' and the
    indexes; every kept piece keeps its files and name; a merged piece's planned and written store bytes are at most
    its class's cap, every piece merged in being small. Answers the merges made."""
    sides = {str(piece.file): str(piece.side) for piece in before.pieces}
    taken = {piece.file for one in made.written for piece in one.takes} | {piece.file for piece in made.dropped}
    read_sides = {file for file in volume.reads if file in set(sides.values())}
    if exact_reads:
        assert read_sides == {sides[str(file)] for file in taken}, "the fold read only the pieces its plan takes"
    else:
        assert {sides[str(file)] for file in taken} <= read_sides, "every piece the plan takes was read"
    assert {sides[str(piece.file)] for piece in made.merged_in} <= read_sides, "each merged-in piece read"
    by_part = {piece.part: piece for piece in after.pieces}
    for piece in made.kept:
        held = by_part.get(piece.part)
        assert held is not None and held.file == piece.file, f"kept piece {piece.part} renamed or rewritten"
    written_files: set[str] = set()
    for one in made.written:
        wrote = by_part[one.piece.part]
        written_files |= {str(wrote.file), str(wrote.side)}
    indexes = {str(after.newest_index)} | ({str(after.keep)} if after.keep is not None else set())
    assert set(volume.writes) == written_files | indexes, "the fold wrote only the pieces its plan writes"
    merges = 0
    for one in made.written:
        if one.why != "merged":
            continue
        merges += 1
        cap = _class_cap(one.piece.level)
        assert one.piece.bytes <= cap, f"merge {one.piece.part} planned {one.piece.bytes} bytes over its cap {cap}"
        written = by_part[one.piece.part]
        assert int(written.bytes or 0) <= cap, f"merge {one.piece.part} wrote {written.bytes} bytes over its cap {cap}"
        for piece in made.merged_in:
            if piece in one.takes:
                assert piece.bytes < cap // 2, f"a big piece {piece.part} ({piece.bytes} bytes) was merged in"
    return merges


def test_at_four_small_young_pieces_one_merge_reads_and_writes_only_those(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the fold that leaves a state four small young pieces does not merge them, reads a piece other than
    the three kept small ones (the fourth is its own new run), or writes or renames any other piece: three big young
    pieces of ten runs (1-30), then runs 31, 32 and 33 a fold each (a small piece each, no merge), then run 34: one
    merged piece of runs 31-34, at most the young cap, the big pieces' files and names unchanged."""
    _caps(monkeypatch)
    rule = _Young
    seeded = _seed(tmp_path, rule, range(1, 31))
    model = _Model(rule, _rows(range(1, 31)))
    _check(tmp_path, model)
    big = sorted(seeded.pieces, key=lambda piece: piece.first or 0)
    assert [(piece.first, piece.last) for piece in big] == [(1, 10), (11, 20), (21, 30)]
    assert all(int(piece.bytes or 0) >= run_pieces.YOUNG_PIECE_BYTES // 2 for piece in big), "the seed's are big"
    plans = _Plans(monkeypatch)
    for token, run in enumerate((31, 32, 33), start=2):
        model.write(_rows([run]))
        _asked(tmp_path, rule, _delta(tmp_path, token, _rows([run])), f"inc:{token}")
        _check(tmp_path, model)
        assert not plans.made[-1].merged_in and all(one.why == "cut" for one in plans.made[-1].written)
    before = _current(tmp_path)
    small = sorted((piece for piece in before.pieces if (piece.first or 0) > 30), key=lambda piece: piece.first or 0)
    assert [(piece.first, piece.last) for piece in small] == [(31, 31), (32, 32), (33, 33)]
    assert all(int(piece.bytes or 0) < run_pieces.YOUNG_PIECE_BYTES // 2 for piece in small), "a lone run is small"
    volume = _Volume(monkeypatch, tmp_path)

    model.write(_rows([34]))
    _asked(tmp_path, rule, _delta(tmp_path, 5, _rows([34])), "inc:5")

    after = _check(tmp_path, model)
    made = plans.made[-1]
    assert [(one.why, one.piece.first, one.piece.last) for one in made.written] == [("merged", 31, 34)]
    assert [(piece.first, piece.last) for piece in made.merged_in] == [(31, 31), (32, 32), (33, 33)]
    assert sorted(volume.reads) == sorted([str(before.newest_index), *(str(piece.side) for piece in small)]), (
        "read: the newest index and the three small pieces' side files, nothing else"
    )
    merged = next(piece for piece in after.pieces if piece.first == 31)
    assert sorted(volume.writes) == sorted([str(merged.file), str(merged.side), str(after.newest_index)]), (
        "written: the merged piece's two files and the newest index, nothing else"
    )
    assert (merged.first, merged.last, merged.rows) == (31, 34, 4 * len(_RACES))
    assert int(merged.bytes or 0) <= run_pieces.YOUNG_PIECE_BYTES, "a merge writes at most its class's cap"
    assert {(piece.file, piece.side, piece.part) for piece in big} <= {
        (piece.file, piece.side, piece.part) for piece in after.pieces
    }, "every big piece keeps its files and name"
    assert len(after.pieces) == 4
    assert _judge_fold(before, after, made, volume, exact_reads=True) == 1


def _sequence(root: Path, monkeypatch: pytest.MonkeyPatch, rule: type[DeltaKeepRule]) -> tuple[int, int, int]:
    """:data:`_FOLDS` folds of one state under ``rule``, each judged (``_check``, ``_bounded``, ``_judge_fold``): a
    new run each fold, with a rewrite of an older run every 7th, one race of a run 15 behind deleted every 11th, a
    run 25 behind cleared by prefix every 13th, and a late run outside the window (written and let go at once under
    the window rule) every 17th. Answers the merges, the young merges and the settled merges made."""
    _caps(monkeypatch)
    _seed(root, rule, range(1, 21))
    model = _Model(rule, _rows(range(1, 21)))
    before = _check(root, model)
    plans = _Plans(monkeypatch)
    volume = _Volume(monkeypatch, root)
    merges = young_merges = settled_merges = 0
    for step in range(1, _FOLDS + 1):
        run = 20 + step
        token = step + 1
        written = [_rows([run])]
        deletes: list[tuple[Any, ...]] = []
        clears: list[Mapping[str, Any]] = []
        if step % 7 == 0:
            written.append(_rows([run - 9], votes=step))
        if step % 11 == 0:
            deletes.append(("VA", run - 15, _RACES[step % len(_RACES)]))
        if step % 13 == 0:
            clears.append({"state": "VA", "run_id": run - 25})
        if step % 17 == 0 and rule is _Window and run > _WINDOW_MINUTES + 5:
            written.append(_rows([run - _WINDOW_MINUTES - 5], races=("sen",)))
        rows = pa.concat_tables(written)
        for prefix in clears:
            model.clear(prefix)
        model.write(rows)
        model.delete(deletes)
        model.settle()
        volume.clear()
        count = len(plans.made)
        _asked(root, rule, _delta(root, token, rows, deletes=deletes, clears=clears), f"inc:{token}")
        after = _check(root, model)
        assert len(plans.made) == count + 1, "one plan a fold of one state"
        made = plans.made[-1]
        _bounded(after, rule.young_seconds)
        merged = _judge_fold(before, after, made, volume, exact_reads=not _has_index(rule))
        merges += merged
        young_merges += sum(1 for one in made.written if one.why == "merged" and one.piece.level == 0)
        settled_merges += sum(1 for one in made.written if one.why == "merged" and one.piece.level == 1)
        before = after
    return merges, young_merges, settled_merges


def test_over_200_folds_keeping_every_row_the_piece_count_stays_bounded_and_the_full_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if, over 200 folds of a state that keeps every row (its pieces ageing from young to settled), a (class,
    band) ever holds more than ``SMALL_PIECES_MERGE_AT + 1`` small pieces after a fold (the merge not made, or not made
    of the right pieces), the full ever holds other rows than a fresh fold of every change or its newest index is not a fresh
    build's, a file its manifest names is missing, the fold reads or writes a piece its plan does not take or write,
    or a merge writes more than its class's cap."""
    merges, young, settled = _sequence(tmp_path, monkeypatch, _Young)

    assert young > 0 and settled > 0, f"both classes merged: {young} young, {settled} settled"
    assert merges == young + settled


def test_over_200_folds_under_a_keep_rule_merge_and_let_go_hold_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if, over 200 folds of a state under a rule that lets runs go (order 9b's path: pieces thin from below
    and are dropped while new runs add small pieces), a (class, band) ever holds more than ``SMALL_PIECES_MERGE_AT +
    1`` small pieces after a fold, the full ever holds other rows than ``keep`` of a fresh fold of every change, its keep or newest index is
    not a fresh build's, a file its manifest names is missing, the fold skips reading a piece its plan takes or writes
    one it does not, or a merge writes more than its class's cap."""
    merges, young, _ = _sequence(tmp_path, monkeypatch, _Window)

    assert merges > 0 and young == merges, "young pieces merged while the rule let runs go"
