"""A pass's cleared prefixes of a table are read from the copy in one query worker job, whatever the states they name
(``copy_follower._cleared_rows``), counted, never timed.

**Before** (dev replay, two pods, 2026-12-11): the follower read the copy under a pass's cleared ``{state, run_id}``
prefixes (the previous run of a per-run county table, a part a state) a job a state, awaited one after another:
:func:`~threetears.core.collections.copy_follower._prefix_batches` groups prefixes by their leading values, so every
state was its own read. ``before_stage.cleared_prefixes`` was 1.16 to 1.5 s on every forecast pass with about 16k to
18k keys reached, a 37,788-key shape 0.75 to 1.2 s: the seconds followed the states, not the keys. Here 5 states made
5 jobs and 50 made 50.

**After**: the prefixes of one shape (their key columns) go to one lookup together (at most ``_PREFIX_BATCH`` a job),
which searches each prefix's own part by the prefix (``CopyQueries.lookup``): one job for 5 states and for 50, the
parts searched the prefixes' own, the keys the same as a read prefix by prefix.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from threetears.core.arrow_keys import KEY_ORDER_MARK
from threetears.core.collections.copy_follower import _PREFIX_BATCH, FollowedTable, _cleared_rows
from threetears.core.collections.copy_parts import PartRule, run_list, tier_part, with_run_list
from threetears.core.collections.copy_queries import CopyQueries, QueryAnswer
from threetears.core.collections.copy_reads import QueriedReads
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.collections.shared_copy import ruled_schema
from threetears.core.shared_arrow import Parts, SharedArrowStore

#: 50 states, each its runs in per-run parts that carry their run lists, as the copy holds a per-run county table
_STATES = tuple(f"S{n:02d}" for n in range(50))
_PARTS_A_STATE = 2
_RUNS_A_PART = 2
_ROWS_A_RUN = 6
_FIRST_RUN = 1000

_TABLE = "counties"
_KEY = ("state", "run_id", "county_id")
_PREFIX = ("state", "run_id")
_RULE = PartRule(_TABLE, _KEY, scope_column="state", run_column="run_id")
_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("county_id", pa.int64()),
        pa.field("at", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_FOLLOWED = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=tuple(Column(name=c, column_type=STRING_TYPE if c == "state" else BIGINT_TYPE) for c in _SCHEMA.names),
    scope=("state", "state:"),
    runs=("run_id", "at"),
)
#: the copy's own key and scope columns (``CopyFollower._copy_columns``): the state is a key column
_OUT = _KEY


def _runs_of(part: int) -> range:
    first = _FIRST_RUN + part * _RUNS_A_PART
    return range(first, first + _RUNS_A_PART)


def _part_name(state: str, part: int) -> str:
    runs = _runs_of(part)
    return tier_part(state, 0, runs[0], runs[-1], origin="c", seq=1, ordinal=part)


def _part_rows(state: str, part: int) -> pa.Table:
    """a per-run part's rows as the copy's writer writes them: in key order and saying so, with its run list."""
    runs = np.repeat(np.array(_runs_of(part), np.int64), _ROWS_A_RUN)
    counties = np.tile(np.arange(_ROWS_A_RUN, dtype=np.int64), _RUNS_A_PART)
    rows = pa.table(
        {
            "state": pa.array([state] * len(runs), pa.string()),
            "run_id": pa.array(runs),
            "county_id": pa.array(counties),
            "at": pa.array(runs * 60),
            "votes": pa.array(counties * 7),
        },
        schema=_SCHEMA,
    ).sort_by([(column, "ascending") for column in _KEY])
    ordered = rows.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(_KEY)).encode()})
    return with_run_list(ordered, run_list(ordered, "run_id", None))


class _Counting(CopyQueries):
    """a query pool that counts its lookups (each one worker job) and keeps the parts each searched."""

    searched: list[tuple[str, ...]]

    async def lookup(self, *args: Any, **kwargs: Any) -> QueryAnswer:
        answer = await super().lookup(*args, **kwargs)
        self.searched.append(answer.probed_parts)
        return answer


@pytest.fixture
async def counting(tmp_path: Path) -> AsyncIterator[_Counting]:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    parts = {_part_name(state, part): _part_rows(state, part) for state in _STATES for part in range(_PARTS_A_STATE)}
    await asyncio.to_thread(store.publish, "c-0", {_TABLE: Parts(ruled_schema(_SCHEMA, _RULE), parts)})
    pool = _Counting(store, workers=1)
    pool.searched = []
    yield pool
    await pool.close()


def _cleared(states: Sequence[str]) -> list[Mapping[str, str]]:
    """each state's previous run cleared, as a load of a per-run table clears it: ``{state, run_id}``, as text."""
    return [{"state": state, "run_id": str(_runs_of(1)[0])} for state in states]


def _keys(rows: Sequence[pa.Table]) -> list[tuple[Any, ...]]:
    table = pa.concat_tables([batch.select(list(_KEY)) for batch in rows])
    return sorted(zip(*(table.column(column).to_pylist() for column in _KEY), strict=True))


async def _prefix_by_prefix(reads: QueriedReads, prefixes: Sequence[Mapping[str, str]]) -> list[tuple[Any, ...]]:
    """the keys the copy holds under the prefixes, read a prefix at a time: what the old path read, a job each."""
    rows = [
        await reads.rows_of_keys(_FOLLOWED, _PREFIX, pa.table({column: [prefix[column]] for column in _PREFIX}), _OUT)
        for prefix in prefixes
    ]
    return _keys(rows)


@pytest.mark.parametrize("states", [5, 50])
async def test_a_passs_cleared_prefixes_of_a_table_are_one_job_whatever_the_states(
    counting: _Counting, states: int
) -> None:
    """Flips if the copy is read a job a state under a pass's cleared ``{state, run_id}`` prefixes: 5 states and 50
    are each one job (before: 5 and 50), searching exactly the parts the prefixes name (a state's part holding the run),
    and reach the same keys as a read prefix by prefix."""
    prefixes = _cleared(_STATES[:states])
    read = await _cleared_rows(QueriedReads(counting), _FOLLOWED, prefixes, _OUT)
    jobs = list(counting.searched)
    named = sorted(_part_name(state, 1) for state in _STATES[:states])
    print(f"{states} states: {read.reads} jobs, {read.parts} parts")  # noqa: T201
    assert (read.reads, len(jobs)) == (1, 1), f"{states} states read in {len(jobs)} worker jobs"
    assert read.parts == states and sorted(part for job in jobs for part in job) == named
    found = _keys(read.rows)
    assert len(found) == states * _ROWS_A_RUN
    assert found == await _prefix_by_prefix(QueriedReads(counting), prefixes)


async def test_prefixes_past_the_batch_are_one_job_a_batch(counting: _Counting) -> None:
    """Flips if one job's prefixes are not bounded by ``_PREFIX_BATCH`` (the most values one prefix read names): one
    more than it, spread over every state, are two jobs."""
    prefixes = [
        {"state": _STATES[n % len(_STATES)], "run_id": str(_FIRST_RUN + 100 + n)} for n in range(_PREFIX_BATCH + 1)
    ]
    read = await _cleared_rows(QueriedReads(counting), _FOLLOWED, prefixes, _OUT)
    assert (read.reads, len(counting.searched)) == (2, 2)
    assert read.parts == 0 and _keys(read.rows) == []
