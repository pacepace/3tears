"""A copy lookup reads a table by the rule its version was cut by, never the backend's rule of the moment
(``copy_queries.CopyQueries.lookup``, ``shared_copy.recorded_rule``).

**The window** (2026-12-03). The copy's backend changes a table's rule (``SharedCopyBackend.use_rules``; its own
re-tiering, ``_tiered_before`` and ``_regrown``) before the table is re-cut: its parts keep the old shape until the next
change to it rewrites them. A lookup by the backend's rule then found parts of another shape and was refused
(``keyed_parts.MisshapenTableError``), and the follower reads a change's keys from the copy before it applies them, so
the very change that would re-cut the table was refused with it. Each version now records, per table, the rule its
parts were cut by, in the table's columns file, and a lookup reads by that.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.collections.copy_parts import PartRule, tier_of
from threetears.core.collections.copy_queries import CopyQueries
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend
from threetears.core.shared_arrow import SharedArrowStore, version_files

from packages.core.tests.unit.collections import copy_hooks

_KEY = ("state", "run_id", "candidate_id")
_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
#: rule A: a part a state
_BY_STATE = PartRule("runs", _KEY, scope_column="state")
#: rule B: a state's runs in tiers
_BY_RUN = PartRule("runs", _KEY, scope_column="state", run_column="run_id")


def _rows(state: str, run: int, votes: int, count: int = 10) -> pa.Table:
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "run_id": pa.array(np.full(count, run), pa.int64()),
            "candidate_id": pa.array(np.arange(count), pa.int64()),
            "votes": pa.array(np.full(count, votes), pa.int64()),
        },
        schema=_SCHEMA,
    )


def _asked(*keys: tuple[str, int, int]) -> pa.Table:
    return pa.Table.from_pylist(
        [dict(zip(_KEY, key, strict=True)) for key in keys], schema=pa.schema([_SCHEMA.field(c) for c in _KEY])
    )


def _parts(store: SharedArrowStore) -> list[str]:
    """the current version's parts of ``runs``."""
    current = store.current
    assert current is not None
    prefix = "runs@"
    return sorted(
        name[len(prefix) : -len(".arrow")]
        for name in version_files(store.root, current.name)
        if name.startswith(prefix) and name != "runs@.arrow"
    )


@pytest.fixture
async def copy(tmp_path: Path) -> AsyncIterator[tuple[SharedCopyBackend, CopyQueries, SharedArrowStore]]:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)
    backend = SharedCopyBackend(
        store, {"runs": _SCHEMA}, {"runs": _BY_STATE}, merges=copy_hooks.MergesNone(), preload=(copy_hooks.__name__,)
    )
    queries = CopyQueries(store, workers=1)
    try:
        yield backend, queries, store
    finally:
        await queries.close()
        await backend.close()


async def _votes(queries: CopyQueries, *keys: tuple[str, int, int]) -> list[tuple[int, int]]:
    answer = await queries.lookup("runs", _asked(*keys), _KEY)
    try:
        return sorted(zip(answer.table["run_id"].to_pylist(), answer.table["votes"].to_pylist(), strict=True))
    finally:
        await answer.aclose()


async def test_a_lookup_reads_by_its_versions_rule_across_a_rule_change(
    copy: tuple[SharedCopyBackend, CopyQueries, SharedArrowStore],
) -> None:
    """Flips if a lookup reads by the backend's current rule: after ``use_rules`` tiers ``runs`` and before any change
    re-cuts it, a lookup is refused (``MisshapenTableError``: a part a state, read as tiers) where it must answer by the
    version's own rule; and the change that re-cuts it (its keys read from the copy first, as the follower reads them)
    must land and be read by the new rule."""
    backend, queries, store = copy
    await backend.apply([ChangePage(ROWS, "runs", rows) for rows in (_rows("VA", 1, 1), _rows("VA", 2, 2))])
    assert _parts(store) == ["VA"]
    backend.use_rules({"runs": _BY_RUN})
    # the window: the backend tiers the table, the version still holds a part a state
    assert await _votes(queries, ("VA", 1, 3), ("VA", 2, 4), ("VA", 9, 0)) == [(1, 1), (2, 2)]
    # the change's keys read from the copy first, as the follower reads them, then the change lands and re-cuts
    assert await _votes(queries, ("VA", 2, 5)) == [(2, 2)]
    await backend.apply([ChangePage(ROWS, "runs", _rows("VA", 2, 20))])
    parts = _parts(store)
    assert parts and all(tier_of(part) is not None for part in parts), parts
    assert await _votes(queries, ("VA", 1, 3), ("VA", 2, 4), ("VA", 9, 0)) == [(1, 1), (2, 20)]
