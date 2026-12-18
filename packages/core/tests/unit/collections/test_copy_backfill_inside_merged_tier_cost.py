"""A backfill run landing inside a merged tier's run range writes its own rows, never the tier.

Why (dev, 2026-12-14, ``diagnosis-dev-copy-store-full-2026-12-14.md``, last section): the history load pulls runs
newest first, and the copy's merged tiers span run ids it does not hold yet, so a later batch's run falls inside a
held tier's range. The copy placed it in that tier and wrote the whole tier again: one change of 11,346 new
``lsf_projections`` rows wrote 1,858,465,628 bytes, 46 of its 52 rewritten parts their state's biggest tier; over 17
minutes about 31 KB written per new row of about 254 bytes, roughly 120 times the designed write. The design's answer
(``design-copy-writes-only-what-changed.md`` 2.3, the owner's ruling of 2026-12-07): rows of a run no part of the
state holds go to the change's arrival part, whatever the run's number.

The bar is the design's T1: the table's bytes written by the change at most its own rows' Arrow bytes x 1.05, plus a
file's framing a part written (its schema, footer and run list, :data:`_FRAMING_A_PART`). The change reads no held part
and carries no row. Counts are read at the copy's front door: the apply's own log line (``written_by_table``,
``parts_read``).

Measured 2026-12-14, the same change (11,360 rows, 2,658,240 bytes) over 112,320,000 held bytes:

- the release line before the fold (``feature/plans-2-3``'s sources): 114,986,152 bytes written (43 times the
  change), 491,360 rows written, 480,000 carried, 4 held parts read: every state's covering tier rewritten whole;
- after: 2,670,616 bytes (1.005 times), 11,360 rows, none carried, no part read, 4 arrival parts.

Flips if a never-held run lands in a held part whose range covers it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.collections import shared_copy
from threetears.core.collections.copy_parts import PartRule, run_list, tier_part, with_run_list
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend
from threetears.core.shared_arrow import Parts, SharedArrowStore

SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("geo_id", pa.int64()),
        pa.field("votes", pa.int64()),
        # the rest of a projection row's width: run 16's ``lsf_projections`` rows are about 245-254 bytes
        pa.field("detail", pa.string()),
    ]
)
_KEY = ("state", "run_id", "geo_id")
TIERED = PartRule("lsf", _KEY, scope_column="state", run_column="run_id")

#: a real LSF run id's digits (14)
_FIRST_RUN = 17_937_446_339_260
#: the states, each holding one merged tier: level 3, 120 even runs (0, 2, ..., 238) of 1,000 rows, about 26 MiB
_STATES = ("AZ", "GA", "NC", "PA")
_HELD_RUNS = tuple(range(0, 240, 2))
_ROWS_A_RUN = 1_000
_LEVEL = 3
_DETAIL = "x" * 200
#: the backfill change: one run older than the tier's newest and inside its range, never held (an odd run), a state
_BACKFILL_RUN = 101
_BACKFILL_ROWS = 2_840
#: a part file's framing beside its rows' bytes: its schema (written twice in an Arrow file), footer, column tokens,
#: order mark and run list (one run: about 1.1 KB, measured 2026-12-07)
_FRAMING_A_PART = 16 << 10


def _rows(state: str, run: int, count: int, votes: int = 0) -> pa.Table:
    """``count`` rows of one (state, run), ``run`` an index from 0."""
    return pa.table(
        {
            "state": pa.repeat(pa.scalar(state, pa.string()), count),
            "run_id": pa.array(np.full(count, _FIRST_RUN + run), pa.int64()),
            "geo_id": pa.array(np.arange(count, dtype=np.int64)),
            "votes": pa.array(np.full(count, votes), pa.int64()),
            "detail": pa.repeat(pa.scalar(_DETAIL, pa.string()), count),
        },
        schema=SCHEMA,
    )


def _tier(state: str) -> tuple[str, pa.Table]:
    """a state's merged tier, in key order, carrying its run list."""
    rows = pa.concat_tables([_rows(state, run, _ROWS_A_RUN) for run in _HELD_RUNS]).combine_chunks()
    name = tier_part(state, _LEVEL, _FIRST_RUN + _HELD_RUNS[0], _FIRST_RUN + _HELD_RUNS[-1])
    return name, with_run_list(rows, run_list(rows, "run_id", None))


def _held(store: SharedArrowStore) -> dict[str, pa.Table]:
    """each state's merged tier, published as the copy's held version: the test's setup, 104 MiB built and written.

    Run on a thread: on the loop it held one turn 0.33 s (CI on c8c466f38, ``markpace-mbp``, the limit there 0.257 s),
    about the setup's whole cost, so the test failed or passed by how busy its runner was.
    """
    tiers = dict(_tier(state) for state in _STATES)
    store.publish("c-0", {"lsf": Parts(schema=SCHEMA, parts=tiers)})
    return tiers


class _Lines(logging.Handler):
    """the apply's log lines' fields."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.applied: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "copy applied a change":
            self.applied.append(dict(getattr(record, "extra_data", None) or {}))


@pytest.fixture
def lines() -> Iterator[_Lines]:
    handler = _Lines()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


async def test_a_backfill_run_inside_a_merged_tiers_range_writes_about_its_own_bytes(
    tmp_path: Path, lines: _Lines
) -> None:
    """Four states each hold one merged tier (level 3, 120 runs, 120,000 rows, about 26 MiB): 104 MiB held. A
    backfill change brings each state one run inside its tier's range that no part holds (2,840 rows a state, about
    0.7 MiB, as the dev change brought about 230 rows a state of 50). The table's bytes written are at most the
    change's own Arrow bytes x 1.05 plus a part's framing a part written; no held part is read, none rewritten, no row
    carried."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=2 << 30)
    tiers = await asyncio.to_thread(_held, store)
    held_bytes = sum(rows.nbytes for rows in tiers.values())
    assert held_bytes > 100 << 20, held_bytes
    backend = SharedCopyBackend(store, {"lsf": SCHEMA}, {"lsf": TIERED})
    try:
        change = pa.concat_tables([_rows(state, _BACKFILL_RUN, _BACKFILL_ROWS, votes=7) for state in _STATES])
        applied = await backend.apply([ChangePage(ROWS, "lsf", change)])
        line = lines.applied[-1]
        figures = line["written_by_table"]["lsf"]
        wrote, rows_written, parts, carried = (
            figures[name] for name in ("bytes", "rows_written", "parts", "rows_carried")
        )
        seen = {"bytes": wrote, "rows_written": rows_written, "rows_carried": carried, "parts_read": line["parts_read"]}
        bar = int(change.nbytes * 1.05) + _FRAMING_A_PART * parts
        assert wrote <= bar, (seen, bar, change.nbytes)
        assert (rows_written, carried, line["parts_read"]) == (change.num_rows, 0, 0), seen
        assert not set(applied.parts["lsf"]) & set(tiers), sorted(applied.parts["lsf"])
    finally:
        await backend.close()
