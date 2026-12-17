"""A pieces-2 state of a table whose keep rule lets rows go is folded per change (decision 59: a full is the previous
full plus what was added; build plan ``build-plan-full-is-previous-plus-added.md``, order 9b).

Before this order the fold refused such a state, and the whole-state fold ran ``keep(rows)`` over every row of the
state each fold (33-45 s per million rows on run 15). The contract here, with a toy monotone window rule (each race
keeps its runs at most 45 minutes older than its newest):

- after every fold of a night of changes (new runs, a late run outside the window, rewrites, deletes, a group's newest
  deleted, cleared prefixes with and without a run) the full holds exactly ``keep`` of the previous full with the
  change applied, its keep index is the rule's index of those rows, its newest index the one built from them, and
  every piece whose run range holds no run the change or its let-go touched is named unchanged (same files, same name);
- the pieces a fold reads are only the change's, the let-go runs' and the runs the rule asks ``held`` for (counted by a
  spy on the volume), and a piece read only for ``held`` is named unchanged;
- a per-run table whose rule has no per-change form is refused at configuration.
"""

from __future__ import annotations

import logging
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
    ]
)
_INDEX = pa.schema([("race", pa.string()), ("run_id", pa.int64()), ("run_at", pa.timestamp("us", tz="UTC"))])
_RACES = ("gov", "sen", "house")
_BASE = datetime(2026, 12, 7, 1, tzinfo=UTC)
#: the toy window: a race keeps its runs at most this many minutes older than its newest (runs are a minute apart)
_WINDOW_MINUTES = 45
#: a run's store bytes as the seed's plan judges them: twelve runs fit a piece of :data:`_CAP`, thirteen do not
_SEED_RUN_BYTES = 350
#: the caps the fold plans with: every piece file written here (at least ~2,600 bytes with its framing and checksum,
#: measured in order 9a's tests) is over half of it, so no piece is small and nothing merges: a piece the fold does
#: not reach keeps its files
_CAP = 4_500


def _runs_of(rows: Any) -> Any:
    """each distinct (race, run) of ``rows``, with its time: the toy rule's index rows."""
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
    """a toy monotone rule, both ways: each race keeps its runs at most :data:`_WINDOW_MINUTES` older than its newest.

    Its index is each held (race, run) with the run's time. A change that removes rows asks ``held`` for the runs it
    removed from (whether each still holds a row of the race, which the index cannot tell) and, as LSF's holding rule
    reads a figure's previous holder back, for each removing race's run just below the lowest it removed from.
    """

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


class _KeepOnly(DeltaKeepRule):
    """a rule with only its whole-state form."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        return rows.slice(0, 1)


def _folded(keep: type[DeltaKeepRule] | None = _Window) -> FoldedTable:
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
    monkeypatch.setattr(full_pieces, "YOUNG_PIECE_BYTES", _CAP)
    monkeypatch.setattr(run_pieces, "YOUNG_PIECE_BYTES", _CAP)  # the shared planner cuts and merges by it
    monkeypatch.setattr(full_pieces, "SETTLED_PIECE_BYTES", _CAP)
    monkeypatch.setattr(run_pieces, "SETTLED_PIECE_BYTES", _CAP)  # the shared planner cuts and merges by it


def _rows(runs: Sequence[int], races: Sequence[str] = _RACES, votes: int = 0) -> Any:
    """the state's rows of ``runs``: one a race a run, its time a minute a run after the base."""
    run = np.repeat(np.asarray(runs, dtype=np.int64), len(races))
    count = len(run)
    at = np.datetime64(_BASE.replace(tzinfo=None), "us") + run * np.timedelta64(60, "s")
    return pa.table(
        {
            "state": pa.array(np.full(count, "VA"), pa.string()),
            "run_id": pa.array(run),
            "race": pa.array(np.tile(np.asarray(races), len(runs)), pa.string()),
            "run_at": pa.array(at, pa.timestamp("us", tz="UTC")),
            "votes": pa.array(run * 10 + votes),
        },
        schema=_SCHEMA,
    )


def _seed(root: Path, runs: Sequence[int]) -> FullPart:
    """a state of ``runs``, kept by the rule, written as pieces-2 with its keep index, and a full naming it."""
    rows = _Window.keep(_rows(runs))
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
    planned = full_pieces.plan(_PART, full_pieces.reach((), pa.array([], pa.int64())), held, None)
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
        stored=_folded().as_stored,
        newest=newest_index(rows, _KEY, _RUNS),
        keep=_Window.index(rows),
    )
    assert part is not None and part.keep is not None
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
        delta.arrow(rows, ["run_at", "votes"])
    delta.deletes([list(key) for key in deletes])
    return write_delta_file(root, delta, versioned_write_id(5, f"w{count:04d}"))


def _asked(root: Path, file: str, token: str) -> None:
    """a fold round with one share of the state, asked by a copy (folded whatever its share of its part)."""
    share = (_TABLE, _SCOPE, file, token, (root / file).stat().st_size)
    answer = as_the_pool(
        fold_round,
        str(root),
        1,
        (_folded().plain(),),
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


class _Asks:
    """every run the rule asks the fold's ``held`` reader for, counted by a spy on the reader the fold hands the rule
    (``DeltaKeepRule.settle``'s ``held``): the rule is this module's own, so the spy wraps its ``settle``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.runs: list[int] = []
        settle = _Window.settle

        def settling(
            cls: type[_Window], index: Any, written: Any, removed: Removed, held: Callable[[Any], Any]
        ) -> KeptChange:
            def asking(runs: Any) -> Any:
                self.runs.extend(runs.to_pylist())
                return held(runs)

            return settle(index, written, removed, asking)

        monkeypatch.setattr(_Window, "settle", classmethod(settling))


def _order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (row["race"], row["run_id"]))


def _held(root: Path, part: FullPart) -> list[dict[str, Any]]:
    """the state's rows as the full holds them: every piece's side file."""
    rows = [read_volume_file(root / str(piece.side)).select(list(_SCHEMA.names)) for piece in part.pieces]
    return _order(pa.concat_tables(rows).to_pylist() if rows else [])


class _Model:
    """the state's rows as the whole-state fold holds them: the previous full with the change applied, then ``keep``
    over all of it (the oracle; a Python row a key, the test's own)."""

    def __init__(self, rows: Any) -> None:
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
        self.rows = {(row["state"], row["run_id"], row["race"]): row for row in _Window.keep(self.table()).to_pylist()}

    def table(self) -> Any:
        return pa.Table.from_pylist(_order(list(self.rows.values())), schema=_SCHEMA)


def _first(piece: Any) -> int:
    """a run piece's lowest run (only a state's whole part has none)."""
    first = piece.first
    assert isinstance(first, int)
    return first


def _reached_by(pieces: Sequence[Any], run: int) -> int | None:
    """the first run of the piece a run reaches (``full_pieces.reach``): the piece whose range holds it; None for a run
    no piece holds (new, whatever its number: below every piece, in a gap or above every piece; owner ruling
    2026-12-07, which replaced joining a gap run to the piece below it and a low run to the lowest)."""
    holding = [_first(piece) for piece in pieces if _first(piece) <= run <= piece.last]
    return holding[0] if holding else None


def _rows_of(index: Any, columns: Sequence[str]) -> list[dict[str, Any]]:
    return sorted(index.select(list(columns)).to_pylist(), key=lambda row: tuple(str(row[c]) for c in columns))


def _check(root: Path, model: _Model) -> FullPart:
    """the full against the oracle: its rows, its keep index, its newest index, and every file its manifest names."""
    part = _current(root)
    assert part.layout == PIECES_2_LAYOUT and part.keep is not None
    assert _held(root, part) == _order(list(model.rows.values())), "the full holds keep(previous full + change)"
    held_keep = read_volume_file(root / part.keep).replace_schema_metadata(None)
    columns = list(_INDEX.names)
    assert _rows_of(held_keep, columns) == _rows_of(_Window.index(model.table()), columns), "the renewed keep index"
    truth = newest_index(model.table(), _KEY, _RUNS)
    held_newest = read_volume_file(root / str(part.newest_index)).replace_schema_metadata(None)
    assert _rows_of(held_newest, truth.column_names) == _rows_of(truth, truth.column_names), "the renewed newest index"
    flagged = [(piece.first, piece.last) for piece in part.pieces if piece.newest]
    for run in truth.column("run_id").to_pylist():
        assert any(first <= run <= last for first, last in flagged), f"group newest run {run} in no flagged piece"
    manifest = current_full_manifest(root)
    assert manifest is not None
    missing = [file for file in manifest.files() if not (root / file).exists()]
    assert not missing, missing
    return part


def test_after_every_fold_of_a_night_the_full_is_keep_of_every_row_and_untouched_pieces_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a pieces-2 state of a rule that lets rows go is refused or folded whole (before order 9b the fold
    refused it), if the per-change keep ever holds other rows than ``keep`` over the previous full with the change
    applied, if its keep or newest index is renewed wrong, or if a piece whose range holds no run the change or its
    let-go touched is rewritten or renamed."""
    _caps(monkeypatch)
    caplog.set_level(logging.INFO, logger=delta_fold.__name__)
    _seed(tmp_path, range(1, 61))
    model = _Model(_rows(range(1, 61)))
    before = _check(tmp_path, model)
    assert [(piece.first, piece.last) for piece in sorted(before.pieces, key=_first)] == [
        (15, 26),
        (27, 38),
        (39, 50),
        (51, 60),
    ]
    token = 1
    let_go_total = 0

    def fold(
        rows: Any = None,
        *,
        deletes: Sequence[tuple[Any, ...]] = (),
        clears: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        nonlocal token, before, let_go_total
        token += 1
        old = {key: dict(row) for key, row in model.rows.items()}
        for prefix in clears:
            model.clear(prefix)
        if rows is not None:
            model.write(rows)
        model.delete(deletes)
        applied = set(model.rows)
        model.settle()
        let_go_total += len(applied - set(model.rows))
        _asked(tmp_path, _delta(tmp_path, token, rows, deletes=deletes, clears=clears), f"inc:{token}")
        after = _check(tmp_path, model)
        # every run whose rows changed (written, deleted, cleared or let go), and every piece if a prefix names no run
        touched = {key[1] for key in set(old) ^ set(model.rows)}
        touched |= {key[1] for key in set(old) & set(model.rows) if old[key] != model.rows[key]}
        touched |= {int(key[1]) for key in deletes}
        touched |= {int(prefix["run_id"]) for prefix in clears if "run_id" in prefix}
        if rows is not None:
            touched |= set(rows.column("run_id").to_pylist())
        reached_all = any("run_id" not in prefix for prefix in clears)
        reached = {_reached_by(before.pieces, run) for run in touched}
        named = {(piece.file, piece.side, piece.part) for piece in after.pieces}
        for piece in before.pieces:
            if reached_all or piece.first in reached:
                continue
            assert (piece.file, piece.side, piece.part) in named, f"piece {piece.part} untouched yet not named as was"
        before = after

    fold(_rows([61]))  # run 15 leaves the window: the lowest piece is rewritten, the new run its own piece
    fold(pa.concat_tables([_rows([62, 63]), _rows([30], votes=3)]))  # new runs and a rewrite; runs 16-18 go
    fold(deletes=[("VA", 63, "gov")])  # gov's newest gone: held asked, a newest look finds run 62
    fold(clears=[{"state": "VA", "run_id": 40}])  # a run cleared by prefix
    fold(_rows([10], races=("sen",)))  # a late run outside its window: written and let go in one change
    for run in range(64, 76):
        fold(_rows([run]))  # the window slides: pieces thin from below and are dropped when emptied
    fold(deletes=[("VA", 70, race) for race in _RACES])  # a run deleted whole
    fold(_rows([80], races=("sen",)), clears=[{"state": "VA"}])  # the state cleared: every piece reached, then a run
    fold(_rows([81]))

    steps = [
        record.__dict__["extra_data"]
        for record in caplog.records
        if record.getMessage() == "a state was folded by the pieces its change reaches"
    ]
    assert len(steps) == 20, "one step log line a fold"
    assert sum(step["rows_let_go"] for step in steps) == let_go_total > 0, "the rows let go are the rule's"
    assert sum(step["pieces_let_go"] for step in steps) > 0, "pieces holding let-go runs joined the reached ones"
    assert sum(step["pieces_merged"] for step in steps) == 0, "no merge: untouched pieces are judged as they were"


def test_a_fold_reads_only_the_change_s_the_let_go_and_the_held_pieces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a fold of a pieces-2 state of a rule that lets rows go reads any piece other than the change's, the
    let-go runs' and those the rule asks ``held`` for, or rewrites a piece it read only for ``held``: four pieces
    (runs 15-26, 27-38, 39-50, 51-60); a new run 61 and a delete in run 39. The change reaches 39-50; run 15 leaves the
    window (15-26 joins); the rule asks ``held`` for run 39 (from the folded rows) and gov's run 38 below it (27-38,
    read for it alone); 51-60 is never read."""
    _caps(monkeypatch)
    before = _seed(tmp_path, range(1, 61))
    model = _Model(_rows(range(1, 61)))
    ordered = sorted(before.pieces, key=_first)
    assert [(piece.first, piece.last) for piece in ordered] == [(15, 26), (27, 38), (39, 50), (51, 60)]
    file = _delta(tmp_path, 1, _rows([61]), deletes=[("VA", 39, "gov")])
    volume = _Volume(monkeypatch, tmp_path)
    asks = _Asks(monkeypatch)

    _asked(tmp_path, file, "inc:2")

    model.write(_rows([61]))
    model.delete([("VA", 39, "gov")])
    model.settle()
    after = _check(tmp_path, model)
    assert sorted(asks.runs) == [38, 39], "held asked for the removed run and gov's run below it"
    sides = {str(piece.side): (piece.first, piece.last) for piece in before.pieces}
    read_sides = sorted(sides[file] for file in volume.reads if file in sides)
    assert read_sides == [(15, 26), (27, 38), (39, 50)], "the let-go piece, the held piece and the change's piece"
    assert sorted(volume.reads) == sorted(
        [str(before.keep), str(before.newest_index), *(str(piece.side) for piece in ordered[:3])]
    ), "nothing else read: the two indexes and those three side pieces"
    kept = {(piece.file, piece.side, piece.part) for piece in after.pieces}
    assert (ordered[1].file, ordered[1].side, ordered[1].part) in kept, "the piece read for held alone is unchanged"
    assert (ordered[3].file, ordered[3].side, ordered[3].part) in kept, "the piece nothing reached is unchanged"
    fresh = sorted(
        (
            (piece.first, piece.last, piece.rows)
            for piece in after.pieces
            if piece.file not in {p.file for p in ordered}
        ),
    )
    assert fresh == [(15, 26, 11 * 3), (39, 50, 12 * 3 - 1), (61, 61, 3)], "the let-go, change and new-run pieces"
    assert len(volume.writes) == 3 * 2 + 2, "three pieces (store and side each), the newest and keep indexes"


def test_a_per_run_table_whose_keep_rule_has_no_per_change_form_is_refused_at_configuration() -> None:
    """Flips if a per-run table of a store schema whose keep rule has only its whole-state form is accepted: its
    pieces are folded a change at a time, and such a rule would need every row of the state each fold. A rule with a
    per-change form, no rule, and the same rule on a table not cut by run are accepted."""
    with pytest.raises(ValueError, match="no per-change form"):
        _folded(_KeepOnly)
    assert _folded(_Window).keep is _Window
    assert _folded(None).keep is None
    assert FoldedTable(name=_TABLE, key=_KEY, columns=tuple(_SCHEMA.names), scope=("state", "state:"), keep=_KeepOnly)
