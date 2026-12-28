"""A start's back fill adopts a writer's per-run piece by its run list, exact, never by its run range
(``design-copy-writes-only-what-changed.md`` 2.4, order C6; test T8).

Why: a piece is adopted as it is (its rows never read, settled or cut) when its rows can hold no key the copy holds,
and a key never changes runs, so that is exactly "no run of the piece is a run its state's parts list". Judged by range
instead (before C6), a piece whose range overlaps a held part's was refused and converted: its rows read, settled and
written again, though none of its runs was held. Once arrival parts let ranges overlap (order C5), that refusal would
convert most of a backfill's pieces.

Counted at the front door: the copy's own log line (``parts_adopted``, ``pieces_listed_from_rows``), and the served
part's rows and footer run list.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange
from threetears.core.collections import shared_copy
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import PartRule, run_list_of, tier_scope
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.collections.shared_copy import held_parts
from threetears.core.collections.volume_fulls import FullPiece, write_full_part
from threetears.core.testing.published_copy import SharedCopy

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
_RULES = {_TABLE: PartRule(_TABLE, _KEY, scope_column="state", run_column="run")}
_RACES = 200


def _rows(runs: list[int]) -> pa.Table:
    """TX's rows of ``runs``, ``_RACES`` races each, in key order."""
    run = np.repeat(np.asarray(runs, dtype=np.int64), _RACES)
    race = np.tile(np.arange(_RACES, dtype=np.int64), len(runs))
    return pa.table(
        {
            "state": pa.array(np.full(len(run), "TX"), pa.string()),
            "run": pa.array(run, pa.int64()),
            "race": pa.array(race, pa.int64()),
            "votes": pa.array(run * 7 + race, pa.int64()),
            "at": pa.array(np.char.add("2026-11-04T00:00:", np.char.zfill((run % 60).astype(str), 2)), pa.string()),
            "model": pa.array(np.full(len(run), "A"), pa.string()),
        }
    )


class _Applied(logging.Handler):
    """the copy's "copy applied a change" lines' fields."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "copy applied a change":
            self.lines.append(dict(getattr(record, "extra_data", None) or {}))


@pytest.fixture
def applied() -> Iterator[_Applied]:
    handler = _Applied()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


def _one_piece(root: Path, runs: list[int]) -> FullPiece:
    """the writer's piece holding TX's ``runs`` (one piece: few rows), as a full's part writes it."""
    part = write_full_part(
        root, _TABLE, "state:TX", _rows(runs), "inc:4", key=_KEY, scope_column="state", runs=_FOLLOWED.runs
    )
    assert len(part.pieces) == 1, part.pieces
    return part.pieces[0]


async def _seed_and_back_fill(
    root: Path, held: list[int], piece_runs: list[int]
) -> tuple[FullPiece, Mapping[str, Path], list[tuple[Any, ...]], SharedCopy]:
    """the copy holding TX's ``held`` runs (a change of rows: one part, its run list in its footer), then a back fill
    step adding the writer's piece of ``piece_runs`` as its part (a change that is not whole)."""
    piece = await asyncio.to_thread(_one_piece, root, piece_runs)
    shared = await SharedCopy([_FOLLOWED], rules=_RULES).started()
    copy = shared.copy
    stage = f"{STAGE_PREFIX}{_TABLE}__rows"
    await asyncio.to_thread(copy.stage_rows, stage, _TABLE, _rows(held), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=stage)])
    path = root / piece.file
    await asyncio.to_thread(
        copy.stage_part_file, stage, _TABLE, path, rows=piece.rows, nbytes=path.stat().st_size, part=piece.part
    )
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=stage)])
    with shared.store.lease() as version:
        served = await asyncio.to_thread(held_parts, shared.store.root, version.name, _TABLE)
    rows = await asyncio.to_thread(shared.rows, _TABLE, ["run", "race", "votes"])
    return piece, served, rows, shared


async def test_a_piece_whose_range_overlaps_a_held_part_but_whose_runs_are_new_is_adopted_as_it_is(
    tmp_path: Path, applied: _Applied
) -> None:
    """T8. TX holds runs 1, 3, ..., 19 in one part (range 1-19); the back fill brings the writer's piece of runs 2, 4,
    ..., 20 (range 2-20: it overlaps). No run of the piece is held, so it is adopted as it is: served as its own part
    under its own name, its rows the writer's, its run list (made from its own runs: this older writer's piece has no
    side file) in its footer, counted ``parts_adopted``; no row of it settled or cut. Flips on the code before C6,
    which refused an overlapping range and converted the piece (``parts_adopted`` 0)."""
    odd, even = list(range(1, 20, 2)), list(range(2, 21, 2))
    piece, served, rows, shared = await _seed_and_back_fill(tmp_path, odd, even)
    try:
        assert applied.lines[-1]["parts_adopted"] == 1, applied.lines[-1]
        assert applied.lines[-1]["pieces_listed_from_rows"] == 1, applied.lines[-1]
        assert piece.part in served, sorted(served)
        assert [name for name in served if name != piece.part and tier_scope(name) == "TX"], "the held part stays"
        adopted = await asyncio.to_thread(lambda: pa.ipc.open_file(pa.memory_map(str(served[piece.part]))).read_all())
        listed = run_list_of(adopted.schema.metadata)
        assert listed is not None and listed.column("run").to_pylist() == even
        assert listed.column("rows").to_pylist() == [_RACES] * len(even)
        assert adopted.select(list(_rows(even).column_names)).replace_schema_metadata(None).equals(_rows(even))
        assert len(rows) == len(set(rows)) == (len(odd) + len(even)) * _RACES
    finally:
        await shared.close()


async def test_a_piece_holding_a_run_its_state_holds_is_settled_never_added_beside_it(
    tmp_path: Path, applied: _Applied
) -> None:
    """The other half of the exact rule: the piece holds run 19, which TX's held part lists, so a key of it may be
    held; the piece is settled (its rows upserted), never added beside the held part, and every key is served once
    with the piece's row. (Holds on the code before C6 too, there by the overlapping range.)"""
    held, brought = list(range(1, 20, 2)), [19, 20, 22]
    _piece, _served, rows, shared = await _seed_and_back_fill(tmp_path, held, brought)
    try:
        assert applied.lines[-1]["parts_adopted"] == 0, applied.lines[-1]
        assert len(rows) == len(set((run, race) for run, race, _ in rows)) == (len(held) + 2) * _RACES
        assert {votes for run, race, votes in rows if run == 19} == {19 * 7 + race for race in range(_RACES)}
    finally:
        await shared.close()
