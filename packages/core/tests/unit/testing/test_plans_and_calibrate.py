"""The shared plan check reads rows scanned and looped scans out of a plan; a budget is a multiple of its baseline."""

from __future__ import annotations

import asyncio
import resource
from typing import Any

import pytest

from threetears.core.testing import calibrate
from threetears.core.testing.calibrate import best_seconds_interleaved, budget_problem
from threetears.core.testing.loop_lateness import CouldNotMeasure
from threetears.core.testing.plans import StatementPlan, looped_seq_scans, plan_problems, rows_scanned


def _scan(
    node: str, rows: int, *, removed: int = 0, loops: int = 1, parent: str = "Outer", **extra: object
) -> dict[str, Any]:
    return {
        "Node Type": node,
        "Relation Name": "t",
        "Actual Rows": rows,
        "Actual Loops": loops,
        "Rows Removed by Filter": removed,
        "Parent Relationship": parent,
        **extra,
    }


class TestRowsScanned:
    def test_postgres_counts_what_a_scan_answered_and_removed_each_loop(self) -> None:
        """Flips if a filter's removed rows, or a scan's loops, stop counting as rows read."""
        plan = {"Node Type": "Limit", "Actual Rows": 10, "Plans": [_scan("Index Scan", 10, removed=90, loops=2)]}
        assert rows_scanned(plan) == 200

    def test_yugabytedb_counts_its_storage_rows_the_larger_of_table_and_index(self) -> None:
        """Flips if a YugabyteDB scan's storage counts are ignored for the rows its PG layer answered."""
        node = _scan("Index Scan", 10)
        node.update({"Storage Table Rows Scanned": 10, "Storage Index Rows Scanned": 5000})
        assert rows_scanned(node) == 5000

    def test_a_node_reading_no_relation_counts_nothing(self) -> None:
        """Flips if a sort or a bitmap's index half is counted as a second read of the same rows."""
        assert rows_scanned({"Node Type": "Bitmap Index Scan", "Index Name": "i", "Actual Rows": 500}) == 0

    def test_a_write_node_counts_nothing_beside_the_scan_under_it(self) -> None:
        """Flips if a write's ModifyTable node (it names the relation it writes, and a RETURNING write answers its
        rows) is counted as a second read of the rows its scan found: DELETE ... RETURNING of 30 rows read 30."""
        plan = {
            "Node Type": "ModifyTable",
            "Operation": "Delete",
            "Relation Name": "results",
            "Actual Rows": 30,
            "Plans": [_scan("Index Scan", 30)],
        }
        assert rows_scanned(plan) == 30


class TestLoopedScans:
    def test_a_large_sequential_scan_inside_a_loop_is_named_and_a_small_one_is_not(self) -> None:
        """Flips if a scan repeated per outer row of a nested loop is missed, or a tiny one is flagged."""
        large = {
            "Node Type": "Nested Loop",
            "Plans": [_scan("Seq Scan", 3), _scan("Seq Scan", 5000, parent="Inner", loops=3)],
        }
        small = {
            "Node Type": "Nested Loop",
            "Plans": [_scan("Seq Scan", 3), _scan("Seq Scan", 20, parent="Inner", loops=3)],
        }
        assert list(looped_seq_scans(large)) == ["t: 5000 rows x 3 loops"]
        assert list(looped_seq_scans(small)) == []


class TestProblems:
    def _plan(self, returned: int, scanned: int) -> StatementPlan:
        return StatementPlan(
            sql="SELECT 1", rows_returned=returned, rows_scanned=scanned, looped=(), seconds=0.0, plan={}
        )

    def test_a_ratio_is_judged_a_statement_or_a_read_at_a_time(self) -> None:
        """Flips if a read scanning past the ratio passes, or one within it fails."""
        plans = [self._plan(1000, 1050), self._plan(1000, 1300)]
        assert plan_problems(plans, scan_ratio=1.1, together=True) == [
            "2 statements scanned 2350 rows for 2000 returned (1.18x, over 1.1x)"
        ]
        assert len(plan_problems(plans, scan_ratio=1.1)) == 1
        assert plan_problems([self._plan(0, 1)], scan_ratio=1.1) == []


@pytest.mark.parametrize(("took", "baseline", "fails"), [(0.019, 0.01, False), (0.021, 0.01, True)])
def test_a_budget_is_twice_its_calibrated_baseline(took: float, baseline: float, fails: bool) -> None:
    """Flips if a path past twice its baseline passes, or one within it fails."""
    assert (budget_problem("path", took, baseline) is not None) is fails


@pytest.mark.parametrize(("took", "fails"), [(0.219, False), (0.221, True)])
def test_a_fixed_cost_is_budgeted_beside_twice_the_baseline(took: float, fails: bool) -> None:
    """Flips if a path paying a fixed cost once (a restore's worker start, Pace 2026-11-15) is not allowed twice its
    baseline plus that cost, or is allowed more; the message names the cost."""
    problem = budget_problem("path", took, 0.01, plus=0.2)
    assert (problem is not None) is fails
    if fails:
        assert problem is not None and "plus 200.0 ms" in problem, problem


class _QuietHost:
    """a :class:`~threetears.core.testing.loop_lateness.HostTicker` whose idle loop is never late: what this test asks
    of the timing is the order of its sides, never the host's quiet (tests/timing_suite.py)."""

    def __init__(self) -> None:
        self.ticks: list[tuple[float, float]] = []

    def __enter__(self) -> _QuietHost:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


async def test_the_two_sides_of_a_budget_run_turn_about(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the interleaved timing runs one side's runs all before the other's (the load then lands on one side
    only), or answers the sides swapped."""
    monkeypatch.setattr(calibrate, "HostTicker", _QuietHost)
    order: list[str] = []

    async def bare() -> None:
        order.append("bare")

    async def path() -> None:
        order.append("path")
        await asyncio.sleep(0.002)

    best_bare, best_path = await best_seconds_interleaved(bare, path, runs=3)
    assert order == ["bare", "path"] * 3
    assert best_path > best_bare


@pytest.mark.loop_timing
async def test_what_both_sides_of_a_run_start_from_is_made_before_each_run_untimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if ``between`` runs other than once before each run of the pair (a side then maps files written for
    another run, or older than the other side's), or is timed into a side."""
    monkeypatch.setattr(calibrate, "HostTicker", _QuietHost)
    order: list[str] = []

    async def between() -> None:
        order.append("between")
        await asyncio.sleep(0.02)

    async def bare() -> None:
        order.append("bare")

    async def path() -> None:
        order.append("path")

    best_bare, best_path = await best_seconds_interleaved(bare, path, runs=3, between=between)
    assert order == ["between", "bare", "path"] * 3
    assert best_bare < 0.02 and best_path < 0.02


class _Usage:
    """``resource.getrusage``'s answer as far as :func:`best_seconds_interleaved` reads it: the major faults so far."""

    def __init__(self, faults: int) -> None:
        self.ru_majflt = faults


async def test_a_disk_wait_inside_between_leaves_the_measurement_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a page ``between`` waits on the disk for (its writes' library code read back, markpace-mbp
    2026-12-02: 1-4 pages a run) untrusts the measurement, which says nothing of the timed sides; or if one a timed side
    waits for no longer does."""
    monkeypatch.setattr(calibrate, "HostTicker", _QuietHost)
    faults = [0]
    monkeypatch.setattr(resource, "getrusage", lambda _who: _Usage(faults[0]))

    async def between() -> None:
        faults[0] += 3

    async def nothing() -> None:
        return None

    await best_seconds_interleaved(nothing, nothing, runs=3, between=between)

    async def waits() -> None:
        faults[0] += 1

    with pytest.raises(CouldNotMeasure):
        await best_seconds_interleaved(nothing, waits, runs=3, between=between)
