"""A change that rewrites many parts holds them, for the hooks, as the store's mapped pages, never as the apply
worker's private rows: the worker's peak private memory above its base is bounded by the largest part it rewrites,
never by the bytes the change writes (0.96.6).

Why (reports load, 2026-12-06): ``_apply_table`` kept every part it rewrote as the privately built rows until the
hooks finished, beside the same bytes written into the store, so a change cost its written bytes twice. The apply
worker's private peak was ~430 MiB at its base, 1,096 MiB at the median and 1,698 MiB at most with rows; late changes a
median 1,289 MiB against 480 MiB written.

The table here is held a part a state, 12 states of ~26 MiB each (~310 MiB). The change adds one row to every state,
so every part is rewritten whole (its held rows and the new one put in key order), and the hooks (``copy_hooks.StateTotals``) read
every rewritten part's ``votes``. The worker's private memory is sampled while the job runs
(``SharedCopyBackend.worker_private_peak``) on Linux; where there is no ``/proc`` it is the worker's peak resident
memory, which counts the mapped pages too, so the bound is judged on Linux alone. The content and the hooks' inputs are
checked everywhere.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend
from threetears.core.shared_arrow import SharedArrowStore, read_version

_TABLE = "results"
SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("office_key", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_KEY = ("state", "office_key", "candidate_id")
_RULE = PartRule(_TABLE, _KEY, scope_column="state")
_STATES = tuple(f"S{state:02d}" for state in range(12))
#: rows a state: ~26 MiB of Arrow each (state and office_key strings, two int64 columns)
_ROWS_A_STATE = 900_000
#: the private bytes above the worker's base the rewrite may take beyond its largest part's few copies: the hooks'
#: own (a sum a part), the change's settled rows, the interpreter's scratch
_ALLOWANCE = 32 << 20
#: copies of the largest part a rewrite may hold at once (the part as built, its sorted form), never one a part
#: rewritten. Measured on Linux at these 12 parts (318 MiB written): 0-25 MiB above the base kept mapped, 278-291 MiB
#: kept as built (0.96.5)
_LARGEST_COPIES = 2


def _state_rows(state: str, seed: int) -> pa.Table:
    """one state's rows, each key once."""
    at = np.arange(_ROWS_A_STATE, dtype=np.int64)
    rng = np.random.default_rng(seed)
    return pa.table(
        {
            "state": pa.array(np.full(_ROWS_A_STATE, state)),
            "office_key": pa.array(np.char.add("o", (at % 997).astype("U3"))),
            "candidate_id": pa.array(at),
            "votes": pa.array(rng.integers(0, 1 << 20, _ROWS_A_STATE)),
        },
        schema=SCHEMA,
    )


def _change() -> pa.Table:
    """one new row a state (a key no state holds): a change that rewrites every state's part whole, its held rows and
    the new one put in key order, as a load's new runs are (a row replaced one for one is written in place, its
    unchanged columns the held ones, ``shared_copy._in_place``)."""
    return pa.table(
        {
            "state": pa.array(list(_STATES)),
            "office_key": pa.array(["o0"] * len(_STATES)),
            "candidate_id": pa.array([_ROWS_A_STATE] * len(_STATES), pa.int64()),
            "votes": pa.array([-7] * len(_STATES), pa.int64()),
        },
        schema=SCHEMA,
    )


def _small_state() -> pa.Table:
    """a state of its own of ten rows: a change rewriting one small part."""
    return pa.table(
        {
            "state": pa.array(["T"] * 10),
            "office_key": pa.array(["o0"] * 10),
            "candidate_id": pa.array(range(10), pa.int64()),
            "votes": pa.array([1] * 10, pa.int64()),
        },
        schema=SCHEMA,
    )


def _backend(store: SharedArrowStore) -> SharedCopyBackend:
    return SharedCopyBackend(
        store,
        {_TABLE: SCHEMA, copy_hooks.TOTALS: copy_hooks.TOTALS_SCHEMA},
        {_TABLE: _RULE, copy_hooks.TOTALS: PartRule(copy_hooks.TOTALS, ("state",))},
        hooks=copy_hooks.StateTotals(),
        merges=copy_hooks.MergesNone(),
        preload=(copy_hooks.__name__,),
    )


def _held(store: SharedArrowStore, table: str) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        return mapped.tables[table].combine_chunks()


def _sorted(rows: pa.Table, key: tuple[str, ...]) -> pa.Table:
    return rows.sort_by([(column, "ascending") for column in key])


def _compared(store: SharedArrowStore, loaded: list[pa.Table], change: pa.Table) -> tuple[bool, bool]:
    """whether the table held and the hooks' totals are what they should be: what was loaded and the change's new
    rows; and each state's sum of those votes. Compared here, off the test's loop (ten million rows)."""
    expected = _sorted(pa.concat_tables([*loaded, change]), _KEY)
    summed = expected.group_by("state").aggregate([("votes", "sum")])
    want = _sorted(
        pa.table({"state": summed["state"], "votes": summed["votes_sum"]}, schema=copy_hooks.TOTALS_SCHEMA),
        ("state",),
    )
    held = _sorted(_held(store, _TABLE), _KEY)
    totals = _sorted(_held(store, copy_hooks.TOTALS), ("state",))
    return held.equals(expected), totals.equals(want)


async def _loaded(backend: SharedCopyBackend) -> list[pa.Table]:
    """the states' rows applied, a change a state (each its own part); the rows."""
    loaded = await asyncio.to_thread(lambda: [_state_rows(state, at) for at, state in enumerate(_STATES)])
    for rows in loaded:
        await backend.apply([ChangePage(ROWS, _TABLE, rows)])
    return loaded


async def test_a_change_rewriting_every_part_leaves_the_rows_and_the_hooks_inputs_as_built(tmp_path: Path) -> None:
    """The parts the hooks read are the ones written: every row held as the change leaves it, and the hooks' totals
    (from the rewritten parts) each state's sum of the held votes."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)
    backend = _backend(store)
    try:
        loaded = await _loaded(backend)
        change = _change()
        await backend.apply([ChangePage(ROWS, _TABLE, change)])
        rows_equal, totals_equal = await asyncio.to_thread(_compared, store, loaded, change)
        assert rows_equal, "the table held is not what was loaded and the change's new rows"
        assert totals_equal, "the hooks' totals are not each state's sum of the held votes"
    finally:
        await backend.close()


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="private memory is RssAnon, Linux's alone")
async def test_a_change_rewriting_every_part_keeps_the_apply_workers_private_memory_to_its_largest_part(
    tmp_path: Path,
) -> None:
    """Flips if the apply keeps every part it rewrote as its private rows until the hooks finish: 12 parts of ~26 MiB
    rewritten (~310 MiB written) took the worker's private peak above its base past every part's bytes. Kept as the
    store's mapped pages, the peak above the base stays under a few copies of the largest part and a fixed
    allowance."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)
    backend = _backend(store)
    try:
        loaded = await _loaded(backend)
        largest = max(rows.nbytes for rows in loaded)
        written = sum(rows.nbytes for rows in loaded)
        # the worker's base: a change to a state of a few rows rewrites that small part alone
        await backend.apply([ChangePage(ROWS, _TABLE, _small_state())])
        base = backend.worker_private_peak
        await backend.apply([ChangePage(ROWS, _TABLE, _change())])
        peak = backend.worker_private_peak
        above = peak - base
        bound = _LARGEST_COPIES * largest + _ALLOWANCE
        print(
            f"{len(_STATES)} parts, {written / 2**20:.0f} MiB rewritten, largest {largest / 2**20:.0f} MiB: the apply "
            f"worker's private base {base / 2**20:.0f} MiB, peak {peak / 2**20:.0f} MiB, above {above / 2**20:.0f} MiB "
            f"(bound {bound / 2**20:.0f} MiB)"
        )
        assert above < bound, (
            f"the apply worker peaked {above / 2**20:.0f} MiB private above its base rewriting {written / 2**20:.0f} "
            f"MiB of parts, bound {bound / 2**20:.0f} MiB ({_LARGEST_COPIES} of its largest part and "
            f"{_ALLOWANCE >> 20} MiB)"
        )
    finally:
        await backend.close()
