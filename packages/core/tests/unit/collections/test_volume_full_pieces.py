"""A per-run table's full is written by the writer cut into pieces (``volume_fulls.FullPiece``): each state's rows by
contiguous run range, highest range first, each piece a file the copy's store holds as a tier. The copy takes them as
its parts as they are cut, newest first, then back fills the rest, with no tier choice of its own (Pace, 2026-12-02:
"For LSF: the writer cuts the data into fixed-size files, newest first, and the pod uses them exactly as they are").

The contract this pins (``volume_fulls._cut_pieces``, ``VolumeFulls.part_plan``, ``shared_copy._added_as_is``):

- the pieces of a state are disjoint run ranges, highest first, every row in one, a run never split, each the
  copy's tier name, those holding some key's newest row flagged;
- a start serves the flagged pieces first and back fills the others, each served part the writer's bytes byte for
  byte (``parts_adopted`` the piece count), no piece cut by a step;
- a change after the start lands in the piece its run is in (or a new tier for a new run), every other piece kept;
- a state written the old way (one file, no pieces) loads beside pieced ones;
- a table whose readers take the newest run per more than the key (each model's, ``FollowedTable.runs`` past the time)
  serves every such group's newest run from the start, pieced or not.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange  # noqa: E402
from threetears.core.collections import shared_copy, volume_fulls  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_key_work import from_ipc  # noqa: E402
from threetears.core.collections.copy_parts import PartRule, tier_of  # noqa: E402
from threetears.core.collections.delta_files import CheckedFile, read_volume_file  # noqa: E402
from threetears.core.collections.delta_fold import Folding  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import held_parts, part_runs_job  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullManifest,
    FullPart,
    FullPiece,
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    take_segment,
    write_full_part,
)
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402

_TABLE = "proj"
_KEY = ("state", "run", "race")
_FOLLOWED = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="run", column_type=BIGINT_TYPE),
        Column(name="race", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
        Column(name="at", column_type=STRING_TYPE),
        Column(name="model", column_type=STRING_TYPE),
    ),
    scope=("state", "state:"),
    delta_files=True,
    runs=("run", "at"),
)
#: the table as a reader of each model's newest run declares it: a model's newest run is newest of its group
_MODELED = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=_FOLLOWED.columns,
    scope=("state", "state:"),
    delta_files=True,
    runs=("run", "at", "model"),
)
#: in a modeled state, the runs up to this one are model B's, the later ones model A's: B's newest run is older than
#: every one of A's, and shares each race's keys with them
_LAST_B = 30
_RULES = {_TABLE: PartRule(_TABLE, _KEY, scope_column="state", run_column="run")}
#: the rows a step of the test's start takes: more than a piece's (~35,000), so no piece is cut, fewer than two
_STEP_ROWS = 50_000
_TRAILER = 32 + len(b"3tsha256")
#: a race only the first runs write: its newest row is in an old run, so that run's piece loads before the copy serves
_OLD_RACE = 999_999


def _rows(state: str, runs: int, races: int, modeled: bool = False) -> Any:
    """``runs`` runs of ``races`` races each (and one race only the first 5 runs write), in key order, as Arrow; each
    run of model A, or with ``modeled`` the runs to :data:`_LAST_B` of model B."""
    run = np.repeat(np.arange(1, runs + 1, dtype=np.int64), races)
    race = np.tile(np.arange(races, dtype=np.int64), runs)
    old_run = np.arange(1, 6, dtype=np.int64)
    run = np.concatenate([run, old_run])
    race = np.concatenate([race, np.full(5, _OLD_RACE, dtype=np.int64)])
    order = np.lexsort((race, run))
    run, race = run[order], race[order]
    return pa.table(
        {
            "state": pa.array(np.full(len(run), state), pa.string()),
            "run": pa.array(run, pa.int64()),
            "race": pa.array(race, pa.int64()),
            "votes": pa.array(run * 7 + race, pa.int64()),
            # a run's time follows its number: minute and second
            "at": pa.array(
                np.char.add(
                    np.char.add("2026-11-04T00:", np.char.zfill((run // 60).astype(str), 2)),
                    np.char.add(":", np.char.zfill((run % 60).astype(str), 2)),
                ),
                pa.string(),
            ),
            "model": pa.array(np.where(modeled & (run <= _LAST_B), "B", "A"), pa.string()),
        }
    )


def _pieced(
    root: Path, state: str, runs: int = 60, races: int = 4_000, followed: FollowedTable = _FOLLOWED
) -> FullPart:
    return write_full_part(
        root,
        _TABLE,
        f"state:{state}",
        _rows(state, runs, races, modeled=followed is _MODELED),
        "inc:4",
        key=_KEY,
        scope_column="state",
        runs=followed.runs,
    )


async def _written(root: Path, state: str, **kwargs: Any) -> FullPart:
    """:func:`_pieced` on a thread: the writer's work, off the test's loop."""
    return await asyncio.to_thread(_pieced, root, state, **kwargs)


async def _part_runs(table: FollowedTable, part: FullPart, path: Path) -> Any:
    """the follower's part_runs (``CopyFollower._part_runs``), in a thread: a part of no pieces only."""
    assert not part.pieces, "a pieced part is planned from its manifest, never read for its runs"
    assert table.runs is not None
    checked, found = await asyncio.to_thread(
        as_the_pool, part_runs_job, str(path), part.rows, tuple(table.key), *table.runs
    )
    return None if checked is None else CheckedFile.from_plain(checked), None if found is None else from_ipc(found)


class _Applied(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.adopted: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "copy applied a change":
            self.adopted.append(int((getattr(record, "extra_data", None) or {}).get("parts_adopted", 0)))


def _served(shared: SharedCopy) -> dict[str, bytes]:
    with shared.store.lease() as version:
        return {part: path.read_bytes() for part, path in held_parts(shared.store.root, version.name, _TABLE).items()}


def _span(piece: FullPiece) -> tuple[int, int]:
    """a tier piece's run range."""
    assert piece.first is not None and piece.last is not None
    return piece.first, piece.last


def _body(root: Path, file: str) -> bytes:
    return (root / file).read_bytes()[:-_TRAILER]


async def _start(
    shared: SharedCopy, root: Path, manifest: FullManifest, followed: FollowedTable = _FOLLOWED
) -> tuple[dict[str, bytes], Any, _Applied]:
    """a start as the follower's: the newest pieces in steps, then served; its back fill left (the plan)."""
    applied = _Applied()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(applied)
    logger.setLevel(logging.INFO)
    left: dict[str, Any] = {}
    try:
        copy = shared.copy

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        staged = await VolumeFulls(root, [followed]).stage(
            copy,
            manifest=manifest,
            apply_each=apply_each,
            part_runs=_part_runs,
            segment_rows=_STEP_ROWS,
            on_loaded=lambda name, rest: left.__setitem__(name, rest),
        )
        assert not isinstance(staged, volume_fulls.FullAbsent)
        first = await asyncio.to_thread(_served, shared)
    finally:
        logger.removeHandler(applied)
        logger.setLevel(level)
    return first, left[_TABLE], applied


async def _back_fill(
    shared: SharedCopy, root: Path, plan: Any, applied: _Applied, followed: FollowedTable = _FOLLOWED
) -> int:
    """the follower's back fill (``CopyFollower._back_fill``): a step at a time, each added to what the copy serves."""
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(applied)
    logger.setLevel(logging.INFO)
    steps = 0
    try:
        fulls = VolumeFulls(root, [followed])
        while plan.num_rows:
            segment, plan = take_segment(plan, _STEP_ROWS)
            change, _ = await fulls.stage_segment(shared.copy, _TABLE, segment)
            await shared.copy.apply_staged([change])
            steps += 1
    finally:
        logger.removeHandler(applied)
        logger.setLevel(level)
    return steps


# --- what the writer writes ------------------------------------------------------------------------------------------


def test_the_writer_cuts_a_per_run_state_into_disjoint_run_ranges_newest_first(tmp_path: Path) -> None:
    """Flips if a state's pieces overlap in runs, leave a row out, split a run, run oldest first, are not named as
    the copy's tiers, or flag the wrong pieces as holding some key's newest row."""
    part = _pieced(tmp_path, "TX")
    pieces = part.pieces
    assert 2 <= len(pieces) <= 9, len(pieces)
    spans = [_span(piece) for piece in pieces]
    assert [last for _, last in spans] == sorted((last for _, last in spans), reverse=True)
    assert all(older[1] < newer[0] for newer, older in zip(spans, spans[1:], strict=False)), "disjoint ranges"
    assert sum(piece.rows for piece in pieces) == part.rows
    for piece in pieces:
        assert tier_of(piece.part) == ("TX", tier_of(piece.part)[1], piece.first, piece.last)  # type: ignore[index]
        runs = read_volume_file(tmp_path / piece.file).column("run")
        assert (min(runs.to_pylist()), max(runs.to_pylist())) == (piece.first, piece.last), "a run is never split"
    assert len({tier_of(piece.part)[1] for piece in pieces}) == len(pieces), "levels alike would make a merge due"  # type: ignore[index]
    flagged = [piece for piece in pieces if piece.newest]
    assert flagged[0] is pieces[0], "the highest range holds every key's newest row but the old race's"
    assert any(_span(piece)[0] <= 5 <= _span(piece)[1] for piece in flagged), "the old race's newest row is flagged"
    assert FullPart.decode(part.encode()) == part


# --- what the copy serves --------------------------------------------------------------------------------------------


async def test_a_start_serves_the_newest_pieces_then_back_fills_each_as_the_writers_bytes(tmp_path: Path) -> None:
    """Flips if a writer-cut piece is converted (read, settled, cut into the copy's own tiers, written again) on the
    start or its back fill, if the start serves before its newest pieces or loads the old ones first, or a step cuts
    a piece: each served part must be a piece's file byte for byte, counted ``parts_adopted``."""
    tx, ga = await _written(tmp_path, "TX"), await _written(tmp_path, "GA", runs=40, races=3_000)
    manifest = publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=(tx, ga))})
    shared = await SharedCopy([_FOLLOWED], rules=_RULES).started()
    try:
        first, plan, applied = await _start(shared, tmp_path, manifest)
        newest = {piece.part: _body(tmp_path, piece.file) for part in (tx, ga) for piece in part.pieces if piece.newest}
        assert first == newest, "the start serves exactly the newest pieces, as the writer's bytes"
        assert plan.column("run").to_pylist() == sorted(plan.column("run").to_pylist(), reverse=True), "newest first"
        steps = await _back_fill(shared, tmp_path, plan, applied)
        served = await asyncio.to_thread(_served, shared)
        rows = await asyncio.to_thread(shared.rows, _TABLE, ["state"])
    finally:
        await shared.close()
    every = {piece.part: _body(tmp_path, piece.file) for part in (tx, ga) for piece in part.pieces}
    assert served == every, "every piece is served as the writer cut it"
    assert sum(applied.adopted) == len(every), applied.adopted
    assert steps >= 2 and len(rows) == tx.rows + ga.rows


async def test_a_change_after_the_start_lands_in_its_runs_piece(tmp_path: Path) -> None:
    """Flips if a change after a start over writer-cut pieces lands a run's row in another piece (the copy's tier
    lookup finds a run by the ranges the names carry), re-cuts the table, or loses a row: the change's run's piece is
    rewritten, a new run lands in a tier of its own, every other piece stays the writer's bytes."""
    tx = await _written(tmp_path, "TX")
    manifest = publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=(tx,))})
    shared = await SharedCopy([_FOLLOWED], rules=_RULES).started()
    try:
        _first, plan, applied = await _start(shared, tmp_path, manifest)
        await _back_fill(shared, tmp_path, plan, applied)
        middle = tx.pieces[len(tx.pieces) // 2]
        changed = pa.table(
            {
                "state": pa.array(["TX", "TX"], pa.string()),
                "run": pa.array([middle.last, 61], pa.int64()),
                "race": pa.array([0, 0], pa.int64()),
                "votes": pa.array([-1, -2], pa.int64()),
                "at": pa.array(["2026-11-04T01:00:00", "2026-11-04T01:01:00"], pa.string()),
                "model": pa.array(["A", "A"], pa.string()),
            }
        )
        stage = f"{STAGE_PREFIX}{_TABLE}__rows"
        await asyncio.to_thread(shared.copy.stage_rows, stage, _TABLE, changed, _KEY)
        await shared.copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=stage)])
        served = await asyncio.to_thread(_served, shared)
        rows = await asyncio.to_thread(shared.rows, _TABLE, ["run", "race", "votes"])
    finally:
        await shared.close()
    kept = {piece.part for piece in tx.pieces if piece is not middle}
    assert all(served[name] == _body(tmp_path, piece.file) for piece in tx.pieces if (name := piece.part) in kept)
    assert served[middle.part] != _body(tmp_path, middle.file), "the change's run's piece is rewritten"
    assert set(served) - {piece.part for piece in tx.pieces} == {"TX-r000000000061-000000000061-0"}
    assert len(rows) == tx.rows + 1
    assert (middle.last, 0, -1) in rows and (61, 0, -2) in rows


async def test_old_and_pieced_states_load_side_by_side(tmp_path: Path) -> None:
    """Flips if a full holding a state an older writer wrote whole (no pieces) beside pieced states fails to load,
    serves a row twice or drops one: writers and copies upgrade at different times."""
    tx = await _written(tmp_path, "TX")
    ga = await asyncio.to_thread(
        write_full_part, tmp_path, _TABLE, "state:GA", _rows("GA", 10, 50), "inc:4", key=_KEY, scope_column="state"
    )  # no pieces: an older writer's shape
    assert not ga.pieces
    manifest = publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=(tx, ga))})
    shared = await SharedCopy([_FOLLOWED], rules=_RULES).started()
    try:
        _first, plan, applied = await _start(shared, tmp_path, manifest)
        await _back_fill(shared, tmp_path, plan, applied)
        served = await asyncio.to_thread(_served, shared)
        rows = await asyncio.to_thread(shared.rows, _TABLE, ["state", "run", "race"])
    finally:
        await shared.close()
    assert all(served[piece.part] == _body(tmp_path, piece.file) for piece in tx.pieces)
    assert len(rows) == len(set(rows)) == tx.rows + ga.rows
    assert sum(applied.adopted) == len(tx.pieces), applied.adopted


async def test_each_models_newest_run_is_served_from_the_start_pieced_or_not(tmp_path: Path) -> None:
    """Flips if a start judges a run newest by the key alone when the table names more (``FollowedTable.runs`` past
    the time: each model keeps its own newest run): two models' runs share each race's keys, model B's newest run
    (:data:`_LAST_B`) older than all of A's, so by the key alone it waits for the back fill and B's races are served
    without it. It must be served before readers come in, from the writer's pieces and from an older writer's whole
    state alike (the copy's ``part_runs_job``)."""
    tx = await _written(tmp_path, "TX", followed=_MODELED)
    ga = await asyncio.to_thread(
        write_full_part,
        tmp_path,
        _TABLE,
        "state:GA",
        _rows("GA", 60, 500, modeled=True),
        "inc:4",
        key=_KEY,
        scope_column="state",
    )  # no pieces: an older writer's shape
    assert any(piece.newest and _span(piece)[0] <= _LAST_B <= _span(piece)[1] for piece in tx.pieces), "B flagged"
    manifest = publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=(tx, ga))})
    shared = await SharedCopy([_MODELED], rules=_RULES).started()
    try:
        _first, plan, applied = await _start(shared, tmp_path, manifest, _MODELED)
        before = await asyncio.to_thread(shared.rows, _TABLE, ["state", "run"])
        await _back_fill(shared, tmp_path, plan, applied, _MODELED)
        rows = await asyncio.to_thread(shared.rows, _TABLE, ["state", "run"])
    finally:
        await shared.close()
    served = {(state, run) for state, run in before}
    assert {("TX", _LAST_B), ("GA", _LAST_B), ("TX", 60), ("GA", 60)} <= served, "each model's newest run first"
    assert plan.num_rows, "the older runs are left to the back fill"
    assert len(rows) == tx.rows + ga.rows


def test_a_folded_tables_plain_form_of_an_older_writer_still_reads() -> None:
    """Flips if the fold's worker refuses the seven-item plain table an older writer hands it (no runs: rolling
    upgrades put writers of both shapes beside one worker module), or drops the runs a newer one names."""
    newer = ("proj", ("state", "run", "race"), ("state", "run", "race"), "state", "state:", None, (), ("run", "at"))
    assert Folding.of(newer[:7]).runs is None
    assert Folding.of(newer).runs == ("run", "at")
