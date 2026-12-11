"""A whole-table change of a large per-run table applies in the copy's apply worker one state at a time: the worker's
peak private memory is bounded by a state's rows, never the table's (0.96.2).

Why (cobalt prod 2026-12-01): a whole-table apply of lsf_projections (9,040,089 rows, 2.13 GB written) took the
``copy-apply`` worker to 5.9-6.1 GB of private memory at the job's end and 9.1 GiB sampled during it, against its
2 GiB bound (``shared_copy._APPLY_PRIVATE_BYTES``), and both reports pods were OOMKilled at their 24 GiB limit. The
apply made three private copies of the whole table (measured 2026-12-01 on v0.96.1 at 9.0M rows, 1.10 GB of Arrow:
``_settled``'s take 1.47 GB, ``_sliced``'s re-order 2.62 GB, every part's key-order sort kept for the hooks 3.72 GB,
3.4x the table).

The table here is lsf_projections' shape (its 13 columns, its key, 51 states, per-run tiers) at 9,000,000 rows, staged
as a full's parts are, a page a state. Its worker's peak private memory is sampled while the job runs
(``SharedArrowPool.last_private``) on Linux; where there is no ``/proc`` it is the worker's peak resident memory, which
counts the mapped pages too, so the bound is judged on Linux alone.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend
from threetears.core.shared_arrow import SharedArrowStore, read_version

_TABLE = "lsf_projections"
_DECIMAL = pa.decimal128(38, 12)
SCHEMA = pa.schema(
    [
        ("state", pa.string()),
        ("run_id", pa.int64()),
        ("data_time", pa.timestamp("us", "UTC")),
        ("office", pa.string()),
        ("office_key", pa.string()),
        ("geo_level", pa.string()),
        ("geo_id", pa.string()),
        ("quantity", pa.string()),
        ("estimate", _DECIMAL),
        ("lower_95", _DECIMAL),
        ("upper_95", _DECIMAL),
        ("model_version", pa.string()),
        ("run_finished_at", pa.timestamp("us", "UTC")),
    ]
)
_KEY = ("state", "run_id", "office_key", "geo_level", "geo_id", "quantity")
_RULE = PartRule(_TABLE, _KEY, scope_column="state", run_column="run_id")
_STATES = 51
#: lsf_projections' rows in cobalt prod (9,040,089), rounded
_ROWS = 9_000_000
#: the bound on the worker's peak private memory: a state's rows are ~1/51 of the table (~22 MB here), a few copies of
#: them and the worker's own start (~0.3 GB of the fork server's copy-on-write pages) under it; v0.96.1 reached 3.4x
#: the table (3.7 GB at this size)
_PEAK_BOUND = 1 << 30


def _state_rows(state: int, rows: int) -> pa.Table:
    """one state's rows, each key once, in key order as a full's part holds them."""
    at = np.arange(rows, dtype=np.int64)
    runs = 17_937_446_339_260 + at // 4_000
    geo = at % 4_000
    estimate = pc.cast(pa.array((at % 1_000_003) * 0.25), _DECIMAL)
    return pa.table(
        {
            "state": pa.array(np.full(rows, f"S{state:02d}")),
            "run_id": pa.array(runs),
            "data_time": pa.array(np.full(rows, 1_700_000_000_000_000), pa.timestamp("us", "UTC")),
            "office": pa.array(np.full(rows, "President")),
            "office_key": pa.array(np.full(rows, "2026-11-03-G-P")),
            "geo_level": pa.array(np.full(rows, "county")),
            "geo_id": pa.array(np.char.add("g", geo.astype("U5"))),
            "quantity": pa.array(np.full(rows, "dem_share")),
            "estimate": estimate,
            "lower_95": estimate,
            "upper_95": estimate,
            "model_version": pa.array(np.full(rows, "v12")),
            "run_finished_at": pa.array(np.full(rows, 1_700_000_000_000_000), pa.timestamp("us", "UTC")),
        },
        schema=SCHEMA,
    )


def _rows_held(store: SharedArrowStore, version: str) -> int:
    """the table's rows in the store's ``version``, as a worker maps it."""
    with read_version(store.root, version) as mapped:
        return int(mapped.tables[_TABLE].num_rows)


def _pages() -> list[ChangePage]:
    each = _ROWS // _STATES
    return [ChangePage(ROWS, _TABLE, _state_rows(state, each)) for state in range(_STATES)]


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="private memory is RssAnon, Linux's alone")
async def test_a_whole_change_of_nine_million_rows_keeps_the_apply_workers_private_memory_under_a_gib(
    tmp_path: Path,
) -> None:
    """Flips if a whole-table change is applied holding the whole table privately in the apply worker: v0.96.1 made
    three private copies of it (3.4x the table, 9.1 GiB sampled in cobalt prod). Applied a state at a time, the worker's
    peak private memory while the job runs stays under 1 GiB at 9,000,000 rows, and every row is held."""
    pages = await asyncio.to_thread(_pages)
    table_bytes = sum(page.rows.nbytes for page in pages)
    store = SharedArrowStore(tmp_path / "shm", max_bytes=8 << 30)
    backend = SharedCopyBackend(
        store, {_TABLE: SCHEMA}, {_TABLE: _RULE}, merges=copy_hooks.MergesNone(), preload=(copy_hooks.__name__,)
    )
    try:
        began = time.monotonic()
        await backend.apply(pages, whole={_TABLE})
        took = time.monotonic() - began
        peak = backend.worker_private_peak
        current = store.current
        assert current is not None
        # read_version is a worker's read (a sync map of the version's files): on a thread, never on the loop. On the
        # loop the 9,000,000 rows' mapping held it 0.30-0.45 s of its CPU on loaded runners (markpace-mbp 2026-12-10,
        # brooks-14th-mbp 2026-12-08), past the loop-stall limit
        held = await asyncio.to_thread(_rows_held, store, current.name)
        print(
            f"{_ROWS:,} rows, {table_bytes / 2**30:.2f} GiB: the apply worker's peak private {peak / 2**30:.2f} GiB, "
            f"{took:.1f} s"
        )
        assert held == sum(page.rows.num_rows for page in pages)
        assert peak < _PEAK_BOUND, (
            f"the apply worker peaked at {peak / 2**30:.2f} GiB private, bound 1 GiB (the apply took {took:.1f} s)"
        )
    finally:
        await backend.close()
