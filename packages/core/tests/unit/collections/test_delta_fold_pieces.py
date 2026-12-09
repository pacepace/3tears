"""The fold of a state written as pieces reads and writes only the pieces its change reaches (decision 59: a full is
the previous full plus what was added; build plan ``build-plan-full-is-previous-plus-added.md``, order 9a).

Run 15 (2026-12-07): an asked fold rewrote every whole state, 33-45 s per million rows, because ``_fold_state`` read
the whole part and ``write_full_part`` wrote the whole state and every piece again. The contract here, for a table
whose keep rule keeps every row:

- one state of 40 runs plus one new run, asked: only the new run's piece is written, no side piece is read, and every
  other piece keeps its file and name (the diagnosis's test, counted by a spy on the volume's reads and writes);
- the same change against a state ten times bigger reads and writes the same pieces and bytes;
- after every fold of a short night (new runs, a run below every piece, rewrites, deletes, a group's newest deleted,
  cleared prefixes with and without a run, merges) the full holds exactly the rows a from-scratch fold of every
  change holds, its newest index is the one built from all its rows, and every group's newest run is in a flagged
  piece;
- a table whose computed columns span pieces is refused at configuration;
- a recovery that cannot publish unlinks only the files it wrote, never a kept piece's;
- a copy's ask to cut a pieces-2 part by run is answered cut already.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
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
from threetears.core.collections.delta_fold import FoldedTable, fold_round, recovery_round  # noqa: E402
from threetears.core.collections.full_newest import newest_index  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    PIECES_2_LAYOUT,
    FullPart,
    FullTable,
    StaleTermError,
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
_FOLDED = FoldedTable(
    name=_TABLE,
    key=_KEY,
    columns=tuple(_SCHEMA.names),
    scope=("state", "state:"),
    runs=_RUNS,
    store=_SCHEMA,
)
_RACES = ("gov", "sen", "house")
_BASE = datetime(2026, 12, 7, 1, tzinfo=UTC)
#: a run's store bytes as the seed's plan judges them: twelve runs fit a piece of :data:`_CAP`, thirteen do not
_SEED_RUN_BYTES = 350
#: the caps the diagnosis and size tests plan with: every piece file written here (at least ~2,600 bytes with its
#: framing and checksum, measured) is over half of it, so no piece is small and nothing merges unasked
_CAP = 4_500
#: the caps the night plans with: a new run's piece (~2,600 bytes) is small, so they merge as the night goes on
_NIGHT_CAP = 6_000


def _caps(monkeypatch: pytest.MonkeyPatch, cap: int) -> None:
    monkeypatch.setattr(full_pieces, "YOUNG_PIECE_BYTES", cap)
    monkeypatch.setattr(run_pieces, "YOUNG_PIECE_BYTES", cap)  # the shared planner cuts and merges by it
    monkeypatch.setattr(full_pieces, "SETTLED_PIECE_BYTES", cap)
    monkeypatch.setattr(run_pieces, "SETTLED_PIECE_BYTES", cap)  # the shared planner cuts and merges by it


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
    """a state of ``runs`` written as pieces-2 by the stable cut, and a full naming it, current to ``inc:1``."""
    rows = _rows(runs)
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
        stored=_FOLDED.as_stored,
        newest=newest_index(rows, _KEY, _RUNS),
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
        delta.arrow(rows, ["run_at", "votes"])
    delta.deletes([list(key) for key in deletes])
    return write_delta_file(root, delta, versioned_write_id(5, f"w{count:04d}"))


def _asked(root: Path, file: str, token: str) -> tuple[Any, ...]:
    """a fold round with one share of the state, asked by a copy (folded whatever its share of its part)."""
    share = (_TABLE, _SCOPE, file, token, (root / file).stat().st_size)
    answer: tuple[Any, ...] = as_the_pool(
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
    return answer


def _current(root: Path) -> FullPart:
    manifest = current_full_manifest(root)
    assert manifest is not None
    return next(part for part in manifest.tables[_TABLE].parts if part.scope == _SCOPE)


class _Volume:
    """every read and write of a full's file (``.fulls/parts``) during a fold, counted by spies on public names:
    reads through the fold's volume reader (``delta_fold.read_volume_file``, every read of a full's file the fold
    makes), writes through the one rename that puts each written file in place (``os.rename``)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.root = root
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

    def written_bytes(self) -> int:
        return sum((self.root / file).stat().st_size for file in self.writes)


def _sides(part: FullPart) -> set[str]:
    return {str(piece.side) for piece in part.pieces}


def _held(root: Path, part: FullPart) -> list[dict[str, Any]]:
    """the state's rows as the full holds them: every piece's side file."""
    rows = [read_volume_file(root / str(piece.side)).select(list(_SCHEMA.names)) for piece in part.pieces]
    return sorted(pa.concat_tables(rows).to_pylist() if rows else [], key=lambda row: (row["race"], row["run_id"]))


def test_one_new_run_asked_writes_only_its_piece_and_names_every_other_piece_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an asked fold of a pieces-2 state reads its pieces or writes any piece the change does not reach (the
    run 15 fault: today's fold reads the whole part and rewrites the state and every piece): one state of 40 runs, one
    new run, asked; only the new run's piece and the newest index are written, only the newest index is read, and
    every other piece keeps its store file, side file and name."""
    _caps(monkeypatch, _CAP)
    before = _seed(tmp_path, range(1, 41))
    assert len(before.pieces) == 4, [piece.part for piece in before.pieces]
    file = _delta(tmp_path, 1, _rows([41]))
    volume = _Volume(monkeypatch, tmp_path)

    _asked(tmp_path, file, "inc:2")

    after = _current(tmp_path)
    assert after.layout == PIECES_2_LAYOUT and after.version == "inc:2"
    old = {(piece.file, piece.side, piece.part) for piece in before.pieces}
    kept = [piece for piece in after.pieces if (piece.file, piece.side, piece.part) in old]
    fresh = [piece for piece in after.pieces if (piece.file, piece.side, piece.part) not in old]
    assert len(kept) == 4, "every piece the change does not reach keeps its files and name"
    assert [(piece.first, piece.last, piece.rows) for piece in fresh] == [(41, 41, 3)], "only the new run's piece"
    assert volume.reads == [str(before.newest_index)], "no side piece read: only the newest index"
    assert sorted(volume.writes) == sorted([str(fresh[0].file), str(fresh[0].side), str(after.newest_index)])
    assert _held(tmp_path, after) == sorted(_rows(range(1, 42)).to_pylist(), key=lambda r: (r["race"], r["run_id"]))


def _cost(root: Path, monkeypatch: pytest.MonkeyPatch, runs: int) -> tuple[int, int, int, int, int]:
    """one asked fold that adds a run above every piece and rewrites run 5, against a state of ``runs`` runs: the side
    pieces read, their bytes, the files written, their bytes, and the rows written."""
    before = _seed(root, range(1, runs + 1))
    rows = pa.concat_tables([_rows([runs + 1]), _rows([5], votes=7)])
    file = _delta(root, 1, rows)
    volume = _Volume(monkeypatch, root)
    _asked(root, file, "inc:2")
    after = _current(root)
    sides = [file for file in volume.reads if file in _sides(before)]
    side_bytes = sum((root / file).stat().st_size for file in sides)
    old = {piece.file for piece in before.pieces}
    written_rows = sum(piece.rows for piece in after.pieces if piece.file not in old)
    assert _held(root, after) == sorted(
        [*_rows([run for run in range(1, runs + 2) if run != 5]).to_pylist(), *_rows([5], votes=7).to_pylist()],
        key=lambda row: (row["race"], row["run_id"]),
    )
    return len(sides), side_bytes, len(volume.writes), volume.written_bytes(), written_rows


def test_the_same_change_against_a_state_ten_times_bigger_reads_and_writes_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if what a fold of a pieces-2 state reads or writes grows with the state: a new run and a rewrite of run 5
    against 40 runs and against 400 read the same one side piece (run 5's) and write the same two pieces (its rewrite
    and the new run's) and newest index, byte for byte."""
    _caps(monkeypatch, _CAP)
    small = _cost(tmp_path / "small", monkeypatch, 40)
    big = _cost(tmp_path / "big", monkeypatch, 400)

    assert small[0] == 1, "one side piece read: run 5's"
    assert small[2] == 5, "two pieces (store and side each) and the newest index written"
    assert small[4] == 12 * 3 + 3, "run 5's piece (twelve runs) and the new run"
    assert big == small, f"40 runs: {small}; 400 runs: {big}"


class _Model:
    """the state's rows as a from-scratch fold of every change holds them: the test's own model, a Python row a key."""

    def __init__(self, rows: Any) -> None:
        self.rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.write(rows)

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

    def sorted(self) -> list[dict[str, Any]]:
        return sorted(self.rows.values(), key=lambda row: (row["race"], row["run_id"]))

    def table(self) -> Any:
        return pa.Table.from_pylist(self.sorted(), schema=_SCHEMA)


def _index_rows(index: Any) -> list[dict[str, Any]]:
    return sorted(index.to_pylist(), key=lambda row: (row["state"], row["run_id"], row["race"]))


def _check(root: Path, model: _Model) -> FullPart:
    """the full against the model: its rows, its newest index, its flags, and every file its manifests name."""
    part = _current(root)
    assert _held(root, part) == model.sorted(), "the full holds what a from-scratch fold of every change holds"
    truth = newest_index(model.table(), _KEY, _RUNS)
    held = read_volume_file(root / str(part.newest_index)).replace_schema_metadata(None)
    assert _index_rows(held) == _index_rows(truth), "the renewed newest index is the one built from every row"
    flagged = [(piece.first, piece.last) for piece in part.pieces if piece.newest]
    for run in truth.column("run_id").to_pylist():
        assert any(first <= run <= last for first, last in flagged), f"group newest run {run} in no flagged piece"
    manifest = current_full_manifest(root)
    assert manifest is not None
    missing = [file for file in manifest.files() if not (root / file).exists()]
    assert not missing, missing
    return part


def test_after_every_fold_of_a_short_night_the_full_is_a_from_scratch_fold_of_every_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if folding a pieces-2 state by its reached pieces ever holds other rows than a fold of every change from
    scratch, renews its newest index wrong, or leaves a group's newest run in no flagged piece: new runs, a run below
    every piece, a rewrite of an old run, a group's newest deleted (a look), a run cleared by prefix, a race cleared
    with no run named (every piece reached) and written again, small pieces merged, a run deleted whole."""
    _caps(monkeypatch, _NIGHT_CAP)
    caplog.set_level(logging.INFO, logger=delta_fold.__name__)
    _seed(tmp_path, range(1, 41))
    model = _Model(_rows(range(1, 41)))
    _check(tmp_path, model)
    token = 1

    def fold(
        rows: Any = None,
        *,
        deletes: Sequence[tuple[Any, ...]] = (),
        clears: Sequence[Mapping[str, Any]] = (),
    ) -> FullPart:
        nonlocal token
        token += 1
        for prefix in clears:
            model.clear(prefix)
        if rows is not None:
            model.write(rows)
        model.delete(deletes)
        _asked(tmp_path, _delta(tmp_path, token, rows, deletes=deletes, clears=clears), f"inc:{token}")
        return _check(tmp_path, model)

    fold(_rows([41]))
    fold(pa.concat_tables([_rows([42, 43]), _rows([5], votes=3)]))
    fold(deletes=[("VA", 43, "gov")])  # gov's newest gone: a look finds run 42
    fold(clears=[{"state": "VA", "run_id": 20}])
    fold(_rows([0]))  # below every piece: a new piece of its own (it used to join the lowest)
    for run in range(44, 52):
        fold(_rows([run]))
    fold(deletes=[("VA", 41, race) for race in _RACES])
    fold(_rows([60], races=("sen",)), clears=[{"state": "VA"}])  # the state cleared: every piece reached, then a run
    part = fold(_rows([61]))

    steps = [
        record.__dict__["extra_data"]
        for record in caplog.records
        if record.getMessage() == "a state was folded by the pieces its change reaches"
    ]
    assert len(steps) == 16, "one step log line a fold"
    assert sum(step["looks"] for step in steps) > 0, "a deleted newest was looked for in the pieces"
    assert {"pieces_read", "bytes_read", "pieces_written", "bytes_written", "seconds"} <= set(steps[0])
    assert sum(step["pieces_merged"] for step in steps) > 0, "small pieces merged during the night"
    assert len(part.pieces) <= 8, [piece.part for piece in part.pieces]


class _Partitioned:
    """column hooks computing a label over a partition of the given columns (``shared_copy.PartitionedColumns``)."""

    def __init__(self, columns: tuple[str, ...]) -> None:
        self.columns = columns

    @property
    def computed(self) -> Mapping[str, Collection[str]]:
        return {_TABLE: ("label",)}

    def compute(self, table: str, change: Any) -> Any:
        raise AssertionError("never computed at configuration")

    def partition(self, table: str) -> Sequence[str]:
        return self.columns


BY_STATE = _Partitioned(("state",))
BY_STATE_AND_RUN = _Partitioned(("state", "run_id"))
_LABELLED = pa.schema([*_SCHEMA, pa.field("label", pa.string())])


def test_a_per_run_table_whose_computed_columns_span_its_pieces_is_refused_at_configuration() -> None:
    """Flips if a table cut by run whose computed columns are computed over a partition without its run column is
    accepted: its pieces are folded and computed one at a time, so such a value would see part of its rows. A
    partition holding the run column is per piece, and is accepted; so is the same table not cut by run."""

    def folded(hooks: str, runs: tuple[str, ...] | None = _RUNS) -> FoldedTable:
        return FoldedTable(
            name=_TABLE,
            key=_KEY,
            columns=tuple(_SCHEMA.names),
            scope=("state", "state:"),
            runs=runs,
            store=_LABELLED,
            computed=f"{__name__}:{hooks}",
        )

    with pytest.raises(ValueError, match="does not hold its run column"):
        folded("BY_STATE")
    assert folded("BY_STATE_AND_RUN").computed is not None
    assert folded("BY_STATE", runs=None).runs is None


def test_a_recovery_that_cannot_publish_unlinks_only_the_files_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recovery folding a pieces-2 state, its publish refused (a later term published), unlinks a file of
    a piece it kept: the current full still names it, and a copy loading it would find it gone."""
    _caps(monkeypatch, _CAP)
    before = _seed(tmp_path, range(1, 41))
    file = _delta(tmp_path, 1, _rows([41]))

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise StaleTermError("a later term published")

    monkeypatch.setattr(delta_fold, "publish_full_manifest", refused)

    answer = as_the_pool(recovery_round, str(tmp_path), 1, _FOLDED.plain(), file, "inc:2", (), (), "keep", None, ())

    assert answer[0] == "stale"
    missing = [name for name in before.own_files() if not (tmp_path / name).exists()]
    assert not missing, f"kept files unlinked: {missing}"


def test_a_copy_s_ask_to_cut_a_pieces_2_part_by_run_is_answered_cut_already(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy's ask to cut a pieces-2 part by run (decision 57) is answered unranged, or rewrites it from a
    whole file it does not have: its pieces are run ranges by construction."""
    _caps(monkeypatch, _CAP)
    before = _seed(tmp_path, range(1, 41))

    answer = as_the_pool(
        fold_round,
        str(tmp_path),
        1,
        (_FOLDED.plain(),),
        (),
        (),
        (),
        (),
        (),
        (),
        "keep",
        None,
        (),
        (),
        (),
        ((_TABLE, (_SCOPE,)),),
    )

    assert list(answer[4]) == [(_TABLE, _SCOPE, "cut", before.rows)]
    assert _current(tmp_path) == before


def test_a_reset_on_a_state_stored_as_pieces_reads_no_piece_and_publishes_exactly_its_own_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset folded into a state stored as pieces reads a piece, the newest index or any old part (the
    reset's cut, ``cleared_at``, runs before the fold by pieces: nothing of the state before a reset is kept), or
    publishes any row but the reset's own: a delta before it (a new run) and the 40 seeded runs are dropped unread
    (fold of 0.96.6, hunk 15, owner's decision 2026-12-08: keep both, reset first)."""
    _caps(monkeypatch, _CAP)
    before = _seed(tmp_path, range(1, 41))
    assert before.layout == PIECES_2_LAYOUT and len(before.pieces) == 4
    earlier = _delta(tmp_path, 1, _rows([41]))
    reset_rows = _rows([100, 101], votes=3)
    reset = TableDelta(name=_TABLE, types={field.name: field.type for field in _SCHEMA}, key=_KEY)
    reset.clears_table()
    reset.arrow(reset_rows, ["run_at", "votes"])
    reset_file = write_delta_file(tmp_path, reset, versioned_write_id(5, "w0002"))
    shares = (
        (_TABLE, _SCOPE, earlier, "inc:2", (tmp_path / earlier).stat().st_size),
        (_TABLE, _SCOPE, reset_file, "inc:3", (tmp_path / reset_file).stat().st_size),
    )
    volume = _Volume(monkeypatch, tmp_path)

    answer = as_the_pool(
        fold_round,
        str(tmp_path),
        1,
        (_FOLDED.plain(),),
        (),
        shares,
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
    assert volume.reads == [], "a reset reads no piece, no newest index and no old part"
    after = _current(tmp_path)
    assert after.version == "inc:3" and after.rows == reset_rows.num_rows
    held = pa.concat_tables(
        [read_volume_file(tmp_path / name).select(list(_SCHEMA.names)) for name in after.fold_files()]
    )
    assert sorted(held.to_pylist(), key=lambda row: (row["race"], row["run_id"])) == sorted(
        reset_rows.to_pylist(), key=lambda row: (row["race"], row["run_id"])
    ), "exactly the reset's rows"
