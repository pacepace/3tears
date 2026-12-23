"""The shared plan check reads rows scanned and looped scans out of a plan; a budget is a multiple of its baseline;
a loop-lateness baseline ticks beside its load."""

from __future__ import annotations

import asyncio
import resource
import time
from typing import Any

import pytest

from threetears.core.testing import calibrate
from threetears.core.testing.calibrate import (
    HOST_MAY_BE_LATE,
    bare_loop_lateness,
    bare_loop_lateness_beside,
    best_seconds_interleaved,
    budget_problem,
)
from threetears.core.testing.loop_lateness import CouldNotMeasure, HostTicker, Tick, hold_the_loop, trusted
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


class _Usage:
    """``resource.getrusage``'s answer as far as :func:`best_seconds_interleaved` reads it: the major faults so far."""

    def __init__(self, faults: int) -> None:
        self.ru_majflt = faults


@pytest.fixture
def quiet_host(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """the host scripted quiet, its idle loop (:class:`_QuietHost`) and its process's major page faults alike: the
    faults so far, 0 unless the test adds to the list handed back. Both together, so a test that scripts the host
    reads nothing of the real one: a real fault taken while its sides ran would mark the measurement untrusted."""
    monkeypatch.setattr(calibrate, "HostTicker", _QuietHost)
    faults = [0]
    monkeypatch.setattr(resource, "getrusage", lambda _who: _Usage(faults[0]))
    return faults


async def test_the_two_sides_of_a_budget_run_turn_about(quiet_host: list[int]) -> None:
    """Flips if the interleaved timing runs one side's runs all before the other's (the load then lands on one side
    only), or answers the sides swapped."""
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
async def test_what_both_sides_of_a_run_start_from_is_made_before_each_run_untimed(quiet_host: list[int]) -> None:
    """Flips if ``between`` runs other than once before each run of the pair (a side then maps files written for
    another run, or older than the other side's), or is timed into a side."""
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


async def test_a_disk_wait_inside_between_leaves_the_measurement_trusted(quiet_host: list[int]) -> None:
    """Flips if a page ``between`` waits on the disk for (its writes' library code read back, markpace-mbp
    2026-12-02: 1-4 pages a run) untrusts the measurement, which says nothing of the timed sides; or if one a timed side
    waits for no longer does."""
    faults = quiet_host

    async def between() -> None:
        faults[0] += 3

    async def nothing() -> None:
        return None

    await best_seconds_interleaved(nothing, nothing, runs=3, between=between)

    async def waits() -> None:
        faults[0] += 1

    with pytest.raises(CouldNotMeasure):
        await best_seconds_interleaved(nothing, waits, runs=3, between=between)


# -- the loop-lateness baselines. Each times this host, so each runs apart (``loop_timing``). A bound that a busy host
# could break from above (a lateness under a bound) is judged only over a quiet host (``trusted``); a bound a busy host
# can only help (a lateness at least a planted hold, a run count, a call's length) is taken as it comes.

#: what a load holds the loop for, where it holds it
_HELD = 0.1

#: the most a ticker beside a load that holds no loop may be late on a quiet host: half :data:`_HELD`, so a hold of the
#: loop is never read as none
_NOT_HELD = _HELD / 2


async def _holding_the_loop() -> None:
    """a load on the loop itself: it holds the loop for :data:`_HELD` between two turns."""
    await asyncio.sleep(0.01)
    hold_the_loop(_HELD)
    await asyncio.sleep(0.01)


@pytest.mark.loop_timing
async def test_a_load_that_holds_the_loop_is_lateness_of_the_ticker_beside_it() -> None:
    """Flips if the ticker does not run beside the load: a load that holds the loop 100 ms makes it that late."""
    late = await bare_loop_lateness_beside(_holding_the_loop, at_least=0.0)
    assert late >= _HELD - 0.01, f"{late * 1000:.1f} ms late beside {_HELD * 1000:.0f} ms held"


@pytest.mark.loop_timing
async def test_a_load_off_the_loop_is_no_lateness_by_itself() -> None:
    """Flips if awaiting off-loop work counts as the loop's lateness: a thread sleeping 300 ms leaves the ticker on time
    on a quiet host."""

    async def measure() -> tuple[float, list[Tick], list[Tick]]:
        with HostTicker() as host:
            began = time.perf_counter()
            late = await bare_loop_lateness_beside(lambda: asyncio.to_thread(time.sleep, 0.3), at_least=0.0)
            ended = time.perf_counter()
        return late, [(began, ended)], host.ticks

    late, _, _ = await trusted(measure, lambda taken: (taken[1], taken[2]), host_may_be_late=HOST_MAY_BE_LATE)
    assert late < _NOT_HELD, f"{late * 1000:.1f} ms late beside a thread that held no loop"


@pytest.mark.loop_timing
async def test_the_lateness_is_measured_only_while_the_load_runs() -> None:
    """Flips if the ticker ticks on past the load's end: the call returns as the load ends, and the loop held 100 ms
    from 50 ms after that is no lateness of it."""

    async def measure() -> tuple[float, float, list[Tick], list[Tick]]:
        ended = asyncio.Event()

        async def load() -> None:
            await asyncio.sleep(0.3)
            ended.set()

        async def after() -> None:
            await ended.wait()
            await asyncio.sleep(0.05)
            hold_the_loop(_HELD)

        with HostTicker() as host:
            holding = asyncio.create_task(after())
            began = time.perf_counter()
            late = await bare_loop_lateness_beside(load, at_least=0.0)
            returned = time.perf_counter()
            await holding
        return late, returned - began, [(began, returned)], host.ticks

    late, took, _, _ = await trusted(measure, lambda taken: (taken[2], taken[3]), host_may_be_late=HOST_MAY_BE_LATE)
    assert late < _NOT_HELD, f"{late * 1000:.1f} ms late: the hold after the load was counted"
    assert took < 0.35, f"returned {took * 1000:.0f} ms after a 300 ms load began"


@pytest.mark.loop_timing
async def test_a_load_shorter_than_the_floor_runs_again_until_its_runs_reach_it() -> None:
    """Flips if a short load is ticked beside once (a baseline over too few ticks) or run past the floor, or if a load
    is not run at all when it alone reaches the floor."""
    runs = 0

    async def load() -> None:
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.05)

    began = time.perf_counter()
    await bare_loop_lateness_beside(load, at_least=0.2)
    took = time.perf_counter() - began
    assert 2 <= runs <= 5 and took >= 0.2, (runs, took)

    runs = 0
    await bare_loop_lateness_beside(load, at_least=0.04)
    assert runs == 1


@pytest.mark.loop_timing
async def test_a_load_that_raises_propagates_its_error_and_leaves_no_task() -> None:
    """Flips if a load's error is swallowed or answered as a lateness, or a task outlives the call."""
    before = asyncio.all_tasks()

    async def load() -> None:
        await asyncio.sleep(0.01)
        raise LookupError("the load failed")

    with pytest.raises(LookupError, match="the load failed"):
        await bare_loop_lateness_beside(load)
    assert asyncio.all_tasks() == before


@pytest.mark.loop_timing
async def test_cancelling_the_measurement_cancels_the_load_and_leaves_no_task() -> None:
    """Flips if a cancelled measurement leaves its load running, or a task outlives it."""
    before = asyncio.all_tasks()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def load() -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    measuring = asyncio.create_task(bare_loop_lateness_beside(load))
    await started.wait()
    measuring.cancel()
    with pytest.raises(asyncio.CancelledError):
        await measuring
    assert cancelled.is_set()
    assert asyncio.all_tasks() == before


@pytest.mark.loop_timing
async def test_the_bare_baseline_still_ticks_its_seconds_beside_its_threads() -> None:
    """Flips if sharing the ticker changed the bare baseline: it ticks for the seconds asked beside its busy threads,
    answers the worst wake as a lateness, and leaves no task behind."""
    before = asyncio.all_tasks()
    began = time.perf_counter()
    late = await bare_loop_lateness(1, 0.2)
    took = time.perf_counter() - began
    assert took >= 0.2 and late >= 0.0, (took, late)
    assert asyncio.all_tasks() == before
