"""A change's pages are sized once, where they are made, and the size travels on the page
(:attr:`~threetears.core.collections.shared_copy.ChangePage.nbytes`): nothing on the event loop measures a page's rows.

**Why** (prod, 2026-12-09, ``diagnosis-prod-event-loop-stalls-2026-12-09.md`` in the reports repo): pyarrow's
``Table.nbytes`` walks every chunk of every column, so a page joined from thousands of staged pages took its walk on
the loop each time a change was applied (``copy_pieces.paged_bytes`` under ``SharedCopyBackend._applied``): 7 of 38
saved stalls past 50 ms, on both pods. The apply lane's queue bound and a reload's watch walked the same pages again.

The spy: each page is made as the copy makes it (sized there), then its rows are swapped for a stand-in that fails the
test if anything measures them (``nbytes``, ``get_total_buffer_size``); the pool's hand-off is given the real rows, so
only the serving process's loop side is watched. A page of one chunk and the same rows in thousands of chunks alike.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange
from threetears.core.collections.copy_lane import ApplyLane, ChangeWatch
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.copy_pieces import APPLY_PIECE_MINIMUM_BYTES, apply_piece_bytes
from threetears.core.collections.copy_stages import SharedCopyStages
from threetears.core.collections.shared_copy import (
    PARTS,
    ROWS,
    ChangePage,
    SharedCopyBackend,
    part_files_page,
)
from threetears.core.collections.volume_fulls import write_full_part
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore

SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("office_key", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
BY_STATE = PartRule("results", ("state", "office_key", "candidate_id"), scope_column="state")

#: the rows of the change, and the chunks of its many-chunk form: a page joined from staged pages of a few rows each
#: (``copy_stages._joined``) holds as many chunks as the pages it joined
_ROWS: Final = 4_000
_CHUNKS: Final = 4_000


class _Unmeasured:
    """a page's rows that fail the test if measured; every other attribute is the table's (a slice is watched too)."""

    __slots__ = ("table",)

    def __init__(self, table: pa.Table) -> None:
        self.table = table

    def __getattr__(self, name: str) -> Any:
        if name in ("nbytes", "get_total_buffer_size"):
            raise AssertionError(f"a page's rows were measured ({name}) in the serving process")
        found = getattr(self.table, name)
        if name == "slice":
            return lambda *args: _Unmeasured(found(*args))
        return found


def _watched(page: ChangePage) -> ChangePage:
    """``page``, made (and sized) as the copy makes it, its rows then swapped for the stand-in."""
    object.__setattr__(page, "rows", _Unmeasured(page.rows))
    return page


def _real(value: Any) -> Any:
    return value.table if isinstance(value, _Unmeasured) else value


@pytest.fixture
def unwrapped(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """the pool hands the real rows to its worker (the worker's side is not the loop's); each run's arguments kept."""
    runs: list[dict[str, Any]] = []
    run = SharedArrowPool.run

    async def handing(self: SharedArrowPool, job: Any, *args: Any, **kwargs: Any) -> Any:
        tables = kwargs.get("tables")
        if tables:
            kwargs["tables"] = {name: _real(table) for name, table in tables.items()}
        runs.append(kwargs)
        return await run(self, job, *args, **kwargs)

    monkeypatch.setattr(SharedArrowPool, "run", handing)
    return runs


def _votes(state: str = "VA") -> pa.Table:
    candidates = np.arange(_ROWS, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array([state] * _ROWS, pa.string()),
            "office_key": pa.array(["G"] * _ROWS, pa.string()),
            "candidate_id": pa.array(candidates),
            "votes": pa.array(candidates * 3),
        },
        schema=SCHEMA,
    )


def _chunked(rows: pa.Table) -> pa.Table:
    step = rows.num_rows // _CHUNKS
    return pa.concat_tables([rows.slice(at, step) for at in range(0, rows.num_rows, step)])


@pytest.fixture
async def backend(tmp_path: Path) -> AsyncIterator[SharedCopyBackend]:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    made = SharedCopyBackend(store, {"results": SCHEMA}, {"results": BY_STATE}, preload=(copy_hooks.__name__,))
    yield made
    await made.close()


@pytest.mark.parametrize("shape", ["one chunk", "thousands of chunks"])
async def test_an_applied_change_is_never_measured_on_the_loop(
    backend: SharedCopyBackend, unwrapped: list[dict[str, Any]], shape: str
) -> None:
    """Flips if the apply lane (its queue's bytes, a reload's watch) or the backend's apply (its result piece's size)
    measures a page's rows in the serving process: the size is the one the page was made with."""
    rows = _votes() if shape == "one chunk" else _chunked(_votes())
    assert rows.column("votes").num_chunks == (1 if shape == "one chunk" else _CHUNKS)
    made = ChangePage(ROWS, "results", rows)
    lane = ApplyLane(backend)
    try:
        watch = lane.watch({"results"}, max_bytes=1 << 30)
        applied = await lane.apply([_watched(made)])
        assert applied.rows == _ROWS
        assert watch.nbytes == rows.nbytes, "a reload's watch keeps the bytes the page carried"
        assert made.nbytes == rows.nbytes, "a page is sized where it is made, as its rows' Arrow bytes"
        (run,) = unwrapped
        bound = (1 << 30) // 4
        assert run["result_pieces"] == min(rows.nbytes + rows.nbytes // 8 + APPLY_PIECE_MINIMUM_BYTES, bound), (
            "the result piece is sized from the bytes the page carried"
        )
    finally:
        await lane.close()


async def test_a_whole_change_of_part_files_lands_unmeasured(
    backend: SharedCopyBackend, unwrapped: list[dict[str, Any]], tmp_path: Path
) -> None:
    """Flips if landing a whole change of a full's part files a file at a time (``_land_by_state``, each file's
    ``_landed_part``) measures a page's rows on the loop: each file's page carries its file's bytes."""
    volume = tmp_path / "volume"
    states = ("NC", "VA", "WV")
    first = [_votes(state) for state in states]
    await backend.apply([ChangePage(ROWS, "results", rows) for rows in first], whole={"results"})
    pages: list[ChangePage] = []
    sizes: list[int] = []
    for state, rows in zip(states, first, strict=True):
        # the volume's full written on a thread, the test's setup kept off the loop
        part = await asyncio.to_thread(
            write_full_part, volume, "results", f"state:{state}", rows, "inc:2", key=BY_STATE.key
        )
        path = volume / part.whole_file
        sizes.append(path.stat().st_size)
        pages.append(_watched(part_files_page("results", str(path), part.rows, sizes[-1])))
    assert all(page.kind == PARTS for page in pages)
    unwrapped.clear()
    applied = await backend.apply(pages, whole={"results"})
    assert applied.rows == _ROWS * len(states)
    landed = [run for run in unwrapped if run.get("tables") and len(run["tables"]) == 1]
    assert len(landed) == len(states), "each part file landed by a job of its own"
    assert [page.file_bytes for page in pages] == sizes, "a page of part files carries its files' bytes"
    for run, size in zip(landed, sizes, strict=True):
        wanted = min(size + size // 8 + APPLY_PIECE_MINIMUM_BYTES, (1 << 30) // 4)
        assert run["result_pieces"] >= wanted, "each file's result piece is sized from its file's carried bytes"


@pytest.mark.parametrize("shape", ["one chunk", "thousands of chunks"])
async def test_the_backends_apply_sizes_its_piece_unmeasured(
    backend: SharedCopyBackend, unwrapped: list[dict[str, Any]], shape: str
) -> None:
    """Flips if the backend's apply, given a change without the lane, measures a page's rows to size its result piece
    (``copy_pieces.paged_bytes`` under ``_applied``: the prod stall's frame)."""
    rows = _votes() if shape == "one chunk" else _chunked(_votes())
    made = ChangePage(ROWS, "results", rows)
    applied = await backend.apply([_watched(made)])
    assert applied.rows == _ROWS
    (run,) = unwrapped
    assert run["result_pieces"] == min(rows.nbytes + rows.nbytes // 8 + APPLY_PIECE_MINIMUM_BYTES, (1 << 30) // 4)


@pytest.mark.parametrize("shape", ["one chunk", "thousands of chunks"])
def test_a_reloads_watch_keeps_its_pages_unmeasured(shape: str) -> None:
    """Flips if a reload's watch re-measures the pages it keeps each time it keeps a change (``ChangeWatch.keep``,
    on the loop): it sums the bytes they were made with, and still overruns past its bound."""
    rows = _votes() if shape == "one chunk" else _chunked(_votes())
    pages = [_watched(ChangePage(ROWS, "results", rows)) for _ in range(3)]
    watch = ChangeWatch(frozenset({"results"}), after=0, max_bytes=3 * rows.nbytes)
    for page in pages:
        watch.keep([page], frozenset(), None)
    assert watch.nbytes == 3 * rows.nbytes and not watch.overrun
    watch.keep([_watched(ChangePage(ROWS, "results", rows))], frozenset(), None)
    assert watch.overrun and watch.nbytes == 0, "past its bound the watch keeps none, as before"


async def test_a_joined_page_carries_its_pages_bytes(
    backend: SharedCopyBackend, unwrapped: list[dict[str, Any]]
) -> None:
    """Flips if a change staged as thousands of small pages, joined into one page on the loop (``copy_stages``),
    carries any size but the bytes its rows hold: the sum of its pages' equals the joined table's own ``nbytes`` (Arrow
    counts each chunk's buffers), so every bound reading it sees what it saw when it measured the page."""
    copy = SharedCopyStages(backend)
    rows = _votes()
    stage = f"{STAGE_PREFIX}r"
    step = rows.num_rows // _CHUNKS

    def staged() -> None:
        # staged on a thread, as the follower stages: each small page sized there
        for at in range(0, rows.num_rows, step):
            copy.stage_rows(stage, "results", rows.slice(at, step), BY_STATE.key)

    await asyncio.to_thread(staged)
    unwrapped.clear()
    assert await copy.apply_staged([StagedChange(table="results", key=BY_STATE.key, rows=stage)]) == _ROWS
    (run,) = unwrapped
    joined = pa.concat_tables([rows.slice(at, step) for at in range(0, rows.num_rows, step)])
    assert joined.nbytes == rows.nbytes
    assert run["result_pieces"] == apply_piece_bytes(1 << 30, [ChangePage(ROWS, "results", joined)])
