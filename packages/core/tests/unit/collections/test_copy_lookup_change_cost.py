"""A copy lookup's cost is its keys', never the table's (``copy_queries.CopyQueries.lookup``), counted, never timed.

**Before** (2026-12-03, the code this file was written against): a lookup hashed every row of the table in its query
worker (``arrow_keys.rows_found`` over the whole version's table): 5 keys in a table of 1,000,000 rows in 51 parts
probed 1,000,000 rows, every part mapped, whatever the keys. These tests failed there (the pool took no rules and its
answer said nothing of what it read).

**After**: the lookup is the copy's keyed read (``shared_copy.keyed_version_rows``; a leading slice of the key,
``keyed_version_prefix_rows``): the keys' parts alone mapped, each searched by binary search. Measured here
(2026-12-03): 5 keys in one scope, 1 part mapped and 234 key values compared (the bound 240) for 5 rows; 5 keys in 5
scopes, 5 parts and 231 (the bound 240); 5 prefixes of two of the key's three columns, one asked twice, 1 part and 332
(the bound 372) for their 21 rows, each once.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.copy_queries import CopyQueries
from threetears.core.collections.shared_copy import ruled_schema
from threetears.core.shared_arrow import Parts, SharedArrowStore

from packages.core.tests.unit.collections.moved_rows_world import key_ordered, order_said

#: the night's size: 1,000,000 rows over 51 scopes, a part each
_ROWS = 1_000_000
_SCOPES = tuple(f"S{n:02d}" for n in range(50)) + ("VA",)
#: offices a scope's rows are spread over: ~4 rows a (scope, office) group
_OFFICES = 4_900
_TABLE = "results"
_KEY = ("state", "office", "candidate_id")
_RULE = PartRule(_TABLE, _KEY, scope_column="state")
_SCHEMA = pa.schema(
    [("state", pa.string()), ("office", pa.string()), ("candidate_id", pa.int64()), ("votes", pa.int64())]
)


def _office(n: np.ndarray) -> np.ndarray:
    return (n // len(_SCOPES)) % _OFFICES


def _part(at: int) -> pa.Table:
    """a scope's rows: row ``n`` is in the ``n % 51``-th scope, in key order and saying so."""
    n = np.arange(at, _ROWS, len(_SCOPES))
    rows = pa.table(
        {
            "state": pa.array(np.full(len(n), _SCOPES[at]), pa.string()),
            "office": pa.array([f"O{office:04d}" for office in _office(n)], pa.string()),
            "candidate_id": pa.array(n, pa.int64()),
            "votes": pa.array(n * 3, pa.int64()),
        },
        schema=_SCHEMA,
    )
    return key_ordered(rows, _KEY)


@pytest.fixture(scope="module")
def night() -> dict[str, pa.Table]:
    return {scope: _part(at) for at, scope in enumerate(_SCOPES)}


@pytest.fixture
async def queries(tmp_path: Path, night: dict[str, pa.Table]) -> AsyncIterator[CopyQueries]:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    # each part in key order and saying so, the rule they are cut by recorded, as the copy's writer publishes them
    store.publish("c-0", {_TABLE: Parts(ruled_schema(order_said(_SCHEMA, _KEY), _RULE), dict(night))})
    pool = CopyQueries(store, workers=1)
    yield pool
    await pool.close()


def _bound(keys: int, rows: int, columns: int) -> int:
    """3tears' bound on one part's search for exact keys (``arrow_keys.rows_at_keys``)."""
    return keys * (math.ceil(math.log2(rows + 1)) + 1) * columns


def _asked(candidates: list[int]) -> pa.Table:
    n = np.asarray(candidates)
    return pa.table(
        {
            "state": pa.array([_SCOPES[int(c) % len(_SCOPES)] for c in n], pa.string()),
            "office": pa.array([f"O{int(o):04d}" for o in _office(n)], pa.string()),
            "candidate_id": pa.array(n, pa.int64()),
        }
    )


async def test_five_keys_at_a_million_rows_read_their_part_alone(
    queries: CopyQueries, night: dict[str, pa.Table]
) -> None:
    """Flips if a lookup's work is the table's: 5 keys in VA against 1,000,000 rows in 51 parts map VA's part alone
    and compare within the binary search's bound (before: 1,000,000 rows probed, every part mapped)."""
    va = _SCOPES.index("VA")
    candidates = [va + len(_SCOPES) * step for step in (3, 70, 500, 9_000, 19_000)]
    answer = await queries.lookup(_TABLE, _asked(candidates), _KEY)
    try:
        counts = answer.counts
        assert counts is not None, "the lookup says nothing of what it read: it hashed the table"
        print(f"5 keys in one scope at 1M rows: {counts}")  # noqa: T201
        assert counts.parts_mapped == 1 and counts.taken == 5 and counts.located == 0 and counts.sampled == 0
        assert counts.compared <= _bound(5, night["VA"].num_rows, len(_KEY))
        assert answer.table.column("candidate_id").to_pylist() == candidates
        assert answer.table.column("votes").to_pylist() == [c * 3 for c in candidates]
    finally:
        await answer.aclose()


async def test_five_keys_in_five_scopes_map_those_five_parts(queries: CopyQueries, night: dict[str, pa.Table]) -> None:
    """Flips if a lookup maps a part no asked key names: 5 keys in 5 scopes map those 5 parts of 51."""
    candidates = [7, 51 * 9 + 20, 51 * 400 + 33, 51 * 12_000 + 48, 51 * 19_000 + 2]
    answer = await queries.lookup(_TABLE, _asked(candidates), _KEY)
    try:
        counts = answer.counts
        assert counts is not None
        print(f"5 keys in five scopes at 1M rows: {counts}")  # noqa: T201
        assert counts.parts_mapped == 5 and counts.taken == 5
        assert counts.compared <= sum(_bound(1, night[_SCOPES[c % 51]].num_rows, len(_KEY)) for c in candidates)
        assert sorted(answer.table.column("candidate_id").to_pylist()) == sorted(candidates)
    finally:
        await answer.aclose()


async def test_a_leading_slice_of_the_key_reads_its_groups_alone(
    queries: CopyQueries, night: dict[str, pa.Table]
) -> None:
    """Flips if a lookup by a leading slice of the key (``state, office``: the follower's prefix reads) is the table's:
    5 groups of VA map VA's part alone, compare within the range search's bound, and take each group's rows once,
    though one prefix is asked twice."""
    va = _SCOPES.index("VA")
    offices = [3, 70, 500, 1_200, 4_899]
    asked = pa.table(
        {
            "state": pa.array(["VA"] * (len(offices) + 1), pa.string()),
            "office": pa.array([f"O{o:04d}" for o in [*offices, offices[0]]], pa.string()),
        }
    )
    answer = await queries.lookup(_TABLE, asked, ("state", "office"))
    try:
        counts = answer.counts
        assert counts is not None
        print(f"5 prefixes (one asked twice) in one scope at 1M rows: {counts}")  # noqa: T201
        n = np.arange(va, _ROWS, len(_SCOPES))
        wanted = n[np.isin(_office(n), offices)]
        assert counts.parts_mapped == 1 and counts.taken == len(wanted)
        rows = night["VA"].num_rows
        assert counts.compared <= (len(offices) + 1) * 2 * (2 * math.ceil(math.log2(rows + 1)) + 1)
        found = answer.table.column("candidate_id").to_pylist()
        assert sorted(found) == sorted(wanted.tolist()) and len(found) == len(set(found))
    finally:
        await answer.aclose()
