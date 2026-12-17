"""A start from the volume plans a per-run table newest first even when one of its parts does not hold each run as one
range of it (an older writer's order): that one part is planned as one range of all its rows, loaded first and whole,
and every other part keeps its runs, newest first, the rest left to the back fill.

Why (2026-12-03): ``VolumeFulls.start_plan`` answered None for the whole table when one part could not
be planned, so the table loaded whole at the start: every run of every state, no newest first and no back fill.
"""

from __future__ import annotations

import asyncio

from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
import numpy as np  # noqa: E402

import threetears.core.collections.delta_files as delta_files  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import checked_volume_body, part_rows_of  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, DATETIMETZ_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import part_runs_job  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    START_PLAN_ORDER,
    FullPart,
    FullTable,
    VolumeFulls,
    take_segment,
    write_full_part,
)

_KEY = ("state", "run_id", "geo_id")
#: an older writer's order: its runs interleave, so no run is one range of the part
_OLDER_ORDER = ("state", "geo_id", "run_id")
_RUNS = 6
_RUN_ROWS = 50
_TABLE = FollowedTable(
    name="projections",
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="run_id", column_type=BIGINT_TYPE),
        Column(name="geo_id", column_type=STRING_TYPE),
        Column(name="estimate", column_type=STRING_TYPE),
        Column(name="at", column_type=DATETIMETZ_TYPE),
    ),
    scope=("state", "state:"),
    delta_files=True,
    runs=("run_id", "at"),
)


def _rows(state: str) -> Any:
    count = _RUNS * _RUN_ROWS
    at = np.arange(count, dtype=np.int64)
    run = at // _RUN_ROWS
    return pa.table(
        {
            "state": pa.array([state] * count),
            "run_id": pa.array(run),
            "geo_id": pa.array(np.char.add("g", np.char.zfill((at % _RUN_ROWS).astype("U3"), 3))),
            "estimate": pa.array(["1"] * count),
            "at": pa.array(1_700_000_000_000_000 + run * 60_000_000, pa.timestamp("us", "UTC")),
        }
    )


class _Stages:
    """a copy's backend that stages a part by its file (``copy_stages.SharedCopyStages``' shape), each kept."""

    def __init__(self) -> None:
        self.staged: list[tuple[Path, int, Any, Any]] = []

    def drop_stage(self, *stages: str) -> None:
        return None

    def stage_rows(self, stage: str, table: str, rows: Any, key: Any) -> int:
        return int(rows.num_rows)

    def stage_part_file(
        self,
        stage: str,
        table: str,
        path: Path,
        *,
        rows: int,
        nbytes: int,
        starts: Any = None,
        lengths: Any = None,
        checked: Any = None,
    ) -> int:
        self.staged.append((path, rows, starts, lengths))
        return int(np.asarray(lengths).sum()) if lengths is not None else rows


async def _part_runs(table: FollowedTable, part: FullPart, path: Path) -> tuple[Any, Any]:
    assert table.runs is not None
    plain, found = as_the_pool(part_runs_job, str(path), part.rows, tuple(table.key), *table.runs)
    checked = None if plain is None else delta_files.CheckedFile.from_plain(plain)
    return checked, None if found is None else pa.ipc.open_stream(found).read_all()


async def test_one_part_that_cannot_be_planned_loads_whole_and_the_rest_newest_first(tmp_path: Path) -> None:
    """Flips if one part whose runs are not ranges of it makes the whole table's plan None (the table loads whole):
    the start plans the other part's runs, newest first with its older runs left to the back fill, the unplannable
    part as one newest range of all its rows, first; and the steps stage every row of both parts, none missing."""
    # the writer's part files are written in a thread, off the loop the stall guard watches
    planned, older = await asyncio.to_thread(
        lambda: (
            write_full_part(tmp_path, _TABLE.name, "state:AK", _rows("AK"), "inc:1", key=_KEY),
            write_full_part(tmp_path, _TABLE.name, "state:AL", _rows("AL"), "inc:1", key=_OLDER_ORDER),
        )
    )
    fulls = VolumeFulls(tmp_path, [_TABLE], poll_seconds=0.05)
    assert await fulls.part_plan(_TABLE, older, _part_runs) is None, "the older part's runs are not ranges of it"

    entry = FullTable(version="inc:1", parts=(planned, older))
    plan = await fulls.start_plan(_TABLE, entry, _part_runs)
    assert plan is not None, "one part that cannot be planned must not load the whole table whole"

    whole = plan.filter(pc.equal(plan.column("file"), older.file))
    assert whole.num_rows == 1
    assert (whole.column("start")[0].as_py(), whole.column("length")[0].as_py()) == (0, older.rows)
    assert whole.column("newest")[0].as_py() is True
    runs = plan.filter(pc.equal(plan.column("file"), planned.file))
    assert runs.num_rows == _RUNS, "the planned part keeps a range a run"
    back_fill = plan.filter(pc.invert(plan.column("newest")))
    assert older.file not in back_fill.column("file").to_pylist(), "nothing of the whole part is left to back fill"
    assert back_fill.num_rows > 0, "the planned part's older runs are left to the back fill"

    newest = plan.filter(plan.column("newest")).sort_by(START_PLAN_ORDER)
    assert newest.column("file")[0].as_py() == older.file, "the whole part loads first"
    stages: Any = _Stages()
    rest = newest
    while rest.num_rows:
        segment, rest = take_segment(rest, _RUN_ROWS * 2 - 7)
        await fulls.stage_segment(stages, _TABLE.name, segment)
    ordered = back_fill.sort_by(START_PLAN_ORDER)
    while ordered.num_rows:
        segment, ordered = take_segment(ordered, _RUN_ROWS * 2 - 7)
        await fulls.stage_segment(stages, _TABLE.name, segment)
    read: list[Any] = []
    for path, rows, starts, lengths in stages.staged:
        held = part_rows_of(checked_volume_body(path, None))
        assert held.num_rows == rows
        read.extend(held.slice(int(start), int(length)) for start, length in zip(starts, lengths, strict=True))
    loaded = pa.concat_tables(read)
    assert loaded.num_rows == planned.rows + older.rows, "every row of both parts staged once"
    keys = pc.binary_join_element_wise(
        loaded.column("state"), pc.cast(loaded.column("run_id"), pa.string()), loaded.column("geo_id"), "|"
    )
    assert len(pc.unique(keys)) == loaded.num_rows, "no row staged twice"
