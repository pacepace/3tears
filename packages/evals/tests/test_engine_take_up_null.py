"""The engine's interrupt rule, held cell by cell, and its take-up under the null (``engine_take_up.py`` holds the
simulation: an engine comparison whose launches an operator interrupts and the take-up finishes, over two arms of equal
accuracy whose latency follows their answers).

A first ``job_cancel`` drains: the run starts no further cell, and the cells in flight finish and record. A second cuts
what is still in flight, and the take-up runs each cut cell again, written over its row; the family says how many ran
again. A cancel the launch's lease finds on the record, or delivers before its own process counts it, is the same cancel.

The t test the engine read pass/fail pairs by before erred above α on coin pairs, computed exactly and pinned here to
the digits; the bounded test it reads them by now holds α (``test_engine_fixed_count_bounded.py``). The unit suite
keeps a smoke check of every simulation: a few comparisons each, every drained one read exactly as uninterrupted on its
first draws. The full simulations, and what each shows against α, are the statistics certification's claims
(``stats_certificate.py``; ``docs/testing.md`` says when to run them).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.analysis.bundle.comparisons import redrawn_sentence
from threetears.evals.analysis.bundle.trials import RedrawnCells, redrawn_cells
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.kernel import job_leases
from threetears.evals.kernel.result_condition import runs_again
from threetears.evals.ops import job_cancel, job_poll
from threetears.evals.ops import jobs as ops_jobs
from threetears.evals.schema import DEFAULT_JOB_LEASE_S, JOB_LEASE_RENEWAL_FRACTION

from packages.evals.tests.engine_take_up import (
    declared_pass_separates,
    Cuts,
    FIXED_CASES,
    Grader,
    Outcome,
    Reading,
    SCOPE,
    SETTINGS,
    SMOKE,
    Stop,
    at_a_fixed_count,
    comparison_tag,
    drained_as_uninterrupted,
    exact_small_rate,
    held_launch,
    lands_right,
    one_comparison,
    plug_in_separating,
    t_test_rate,
    make_engine,
    read_as_standing,
    rows_of,
    taken_up_and_read,
    watched_over_planned_looks,
)
from packages.evals.tests.lease_support import driven_leases, renewed_at, until
from packages.evals.tests.off_loop import off_loop

#: How often an engine host renews its jobs' leases.
_EVERY_S = DEFAULT_JOB_LEASE_S * JOB_LEASE_RENEWAL_FRACTION


async def test_an_operator_s_first_cancel_of_a_launch_lets_its_cells_in_flight_finish_and_the_take_up_runs_the_rest() -> (
    None
):
    """One ``job_cancel`` of an engine launch starts no further cell: the cells in flight, held, keep it running, and
    once they finish each records its answer; the launch ends cancelled with no cell cut, its take-up runs only the cells
    never started, and the family says nothing ran again."""
    engine = make_engine("drained", "alike-20x", "grade")
    job_id, launch_id = await held_launch(engine, 8)
    await job_cancel(engine.ops, job_id, SCOPE, reason="shipping a fix")
    await asyncio.sleep(0.05)
    assert (await job_poll(engine.ops, job_id, SCOPE)).state == "running", "the cells in flight keep it running"
    assert engine.landings.holding == SETTINGS.max_concurrent_cells
    assert engine.landings.held is not None
    engine.landings.held.set()
    await engine.ops.launch.job_manager.wait_for([launch_id])
    assert (await job_poll(engine.ops, job_id, SCOPE)).state == "cancelled"
    rows = off_loop(rows_of, engine, launch_id)
    assert len(rows) == SETTINGS.max_concurrent_cells, "each cell in flight recorded, none started after"
    assert {row.termination for row in rows} == {"completed"} and not any(runs_again(row) for row in rows)

    family = await taken_up_and_read(engine, job_id, launch_id)
    rows = off_loop(rows_of, engine, launch_id)
    assert len(rows) == 16 and not any(row.written_over for row in rows)
    assert redrawn_cells(rows) == RedrawnCells()
    assert "recorded no answer" not in family.disclosure


async def test_a_second_cancel_cuts_the_cells_in_flight_and_the_family_says_how_many_ran_again() -> None:
    """A second ``job_cancel`` while the first lets the cells finish cuts them: each is recorded cut, the take-up runs it
    again written over its row (``written_over``: ``cut``), and the engine family says how many cells ran again, the cut
    ones among them, in the one sentence that says it (``redrawn_sentence``)."""
    engine = make_engine("cut", "alike-20x", "grade")
    job_id, launch_id = await held_launch(engine, 8)
    await job_cancel(engine.ops, job_id, SCOPE, reason="shipping a fix")
    await asyncio.sleep(0.05)
    await job_cancel(engine.ops, job_id, SCOPE, reason="shipping a fix")
    await engine.ops.launch.job_manager.wait_for([launch_id])
    rows = off_loop(rows_of, engine, launch_id)
    cut = [row for row in rows if row.termination == "cancelled"]
    assert len(cut) == SETTINGS.max_concurrent_cells, "every cell in flight was cut"

    family = await taken_up_and_read(engine, job_id, launch_id)
    rows = off_loop(rows_of, engine, launch_id)
    assert len(rows) == 16 and {row.id for row in rows if row.written_over == "cut"} == {row.id for row in cut}
    assert redrawn_cells(rows) == RedrawnCells(taken_up=len(cut), taken_up_cut=len(cut))
    assert redrawn_sentence(*redrawn_cells(rows)) in family.disclosure
    assert "ran again when its run was taken up" in family.disclosure


async def test_a_cancel_the_lease_then_finds_on_the_record_is_the_same_cancel_and_does_not_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator's ``job_cancel`` cancels the launch here at once and writes the request on its record; the launch's
    lease, renewing, finds that request and does not deliver it again, so the launch drains rather than being cut by
    its own first cancel."""
    clock = driven_leases(monkeypatch)
    engine = make_engine("leased", "alike-20x", "grade")
    job_id, launch_id = await held_launch(engine, 8)
    await job_cancel(engine.ops, job_id, SCOPE, reason="shipping a fix")
    for interval in (1, 2, 3):  # each renewal reads the request
        await renewed_at(clock, interval * _EVERY_S)
    assert (await job_poll(engine.ops, job_id, SCOPE)).state == "running", "the lease delivered no second cancel"
    assert engine.landings.held is not None
    engine.landings.held.set()
    await engine.ops.launch.job_manager.wait_for([launch_id])
    rows = off_loop(rows_of, engine, launch_id)
    assert rows and {row.termination for row in rows} == {"completed"}, "nothing was cut"


async def test_a_cancel_the_lease_delivers_before_its_own_process_counts_it_is_still_one_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``job_cancel`` writes its request on the launch's record, then cancels the launch here. Where the lease, renewing,
    finds the request and delivers it in between, the cancel here is that same request, read by what it wrote
    (``cancel_requested_at``), so it is no second cancel: the launch drains and nothing is cut."""
    clock = driven_leases(monkeypatch)
    engine = make_engine("lease-first", "alike-20x", "grade")
    job_id, launch_id = await held_launch(engine, 8)
    written = job_leases.request_job_cancel
    loop = asyncio.get_running_loop()

    async def renewed_and_delivered() -> None:
        await renewed_at(clock, _EVERY_S)
        await until(lambda: engine.ops.launch.job_leases.delivered(launch_id) is not None)

    def written_then_delivered(*args: Any, **kwargs: Any) -> Any:
        # Off the loop: the request is on the record, and the lease renews and delivers it before the cancel here is
        # made.
        stamp = written(*args, **kwargs)
        asyncio.run_coroutine_threadsafe(renewed_and_delivered(), loop).result(10)
        return stamp

    monkeypatch.setattr(ops_jobs, "request_job_cancel", written_then_delivered)
    await job_cancel(engine.ops, job_id, SCOPE, reason="shipping a fix")
    await asyncio.sleep(0.05)
    assert (await job_poll(engine.ops, job_id, SCOPE)).state == "running", "one cancel drains: the held cells run on"
    assert engine.landings.held is not None
    engine.landings.held.set()
    await engine.ops.launch.job_manager.wait_for([launch_id])
    rows = off_loop(rows_of, engine, launch_id)
    assert rows and {row.termination for row in rows} == {"completed"}, "nothing was cut"


async def test_the_t_test_the_engine_read_by_erred_above_alpha_where_the_bounded_test_holds_it() -> None:
    """The paired t test the engine read 0 to 1 by before separated coin pairs at 5.28% at a fixed count of 40 and 4.49%
    over three looks at α/3, computed exactly: discrete on such pairs, an at-most-α claim on it failed before any cut.
    The bounded test it reads them by now, enumerated over every sequence of twelve coin pairs, separates at 1.92% at α
    and 0.15% at α/3; from 10 to 100 pairs the certification counts it (``engine.null.*``)."""
    assert t_test_rate("fixed") == pytest.approx(0.05276, abs=5e-5) and t_test_rate("fixed") > SIGNIFICANCE_ALPHA
    assert t_test_rate("looks") == pytest.approx(0.04485, abs=5e-5)
    assert float(exact_small_rate(plug_in_separating(12, SIGNIFICANCE_ALPHA), 12)) == pytest.approx(0.0192, abs=5e-5)
    assert float(exact_small_rate(plug_in_separating(12, SIGNIFICANCE_ALPHA / 3), 12)) == pytest.approx(
        0.00151, abs=5e-6
    )


@pytest.mark.parametrize("stop", ["drain", "second", "cut"])
@pytest.mark.parametrize("reading", ["fixed", "looks"])
async def test_a_few_engine_comparisons_interrupted_and_taken_up_finish_whole_and_read_as_their_standing_draws(
    reading: Reading, stop: Stop
) -> None:
    """The unit suite's smoke check of every simulation: a few comparisons each, every launch held through its
    interrupts and take-ups to an end where every cell has one row and none runs again (inside
    ``engine_take_up._launched``; a drained launch's take-ups run no cell again), each read by the paired sign-flip, at α/2
    at a fixed count and at α/L under the plan, where a look past it calls nothing (owner ruling, 2026-12-24), exactly
    as an uninterrupted comparison whose answers were the draws that stood. Which cells a cut strikes follows the clock, so how many of a few cut comparisons separate differs from run
    to run; what each reads on the draws it kept does not. Drained, the draws are the tag's alone, and at most one of
    the few separates."""
    separated, holdings = 0, 0
    for index in range(SMOKE):
        tag = comparison_tag("smoke", reading, "b-slower-20x", "check", stop, index)
        outcome = await one_comparison(tag, reading, "b-slower-20x", "check", stop)
        broke = (drained_as_uninterrupted if stop == "drain" else read_as_standing)(outcome)
        assert outcome.reads and broke is None, f"{tag}: {broke}"
        separated += outcome.separated
        holdings += outcome.cuts.holdings
        if stop == "drain":
            assert outcome.cuts.again == {"a": 0, "b": 0} and not outcome.cuts.lost
    assert holdings >= SMOKE
    if stop == "drain":
        assert separated <= 1, f"{separated} of {SMOKE} drained comparisons separated"


async def test_a_few_comparisons_decided_on_a_declared_pass_read_its_check_alone() -> None:
    """The unit suite's smoke check of ``engine.declared-pass.separates``: each comparison is held to the declared check
    inside ``declared_pass_separates``, and of a few null ones at most one separates."""
    assert sum(off_loop(declared_pass_separates, f"smoke-declared-pass-{index}") for index in range(SMOKE)) <= 1


async def test_a_coin_lands_as_its_own_seed_says_whatever_order_the_cells_run_in() -> None:
    """The launch orders its cells by its group's id, which is new every run, so a coin drawn from a stream the cells
    share would land by the order they reached it. Each is drawn from the comparison's tag, its arm, its case and how
    many times the cell drew before: two runs of one drained comparison draw, read and separate alike."""
    tag = comparison_tag("smoke", "fixed", "b-slower-20x", "check", "drain", 0)
    first, second = [await one_comparison(tag, "fixed", "b-slower-20x", "check", "drain") for _ in range(2)]
    assert first.draws == second.draws and len(first.draws) == 2 * FIXED_CASES
    assert (first.separated, first.reads) == (second.separated, second.reads)


async def test_a_cell_drawn_again_takes_a_new_coin_and_the_reading_is_held_to_the_one_that_stood() -> None:
    """A cut cell's take-up draws afresh, or it would lose nothing by the cut: over a comparison's cells the first draw
    and the second differ in some. And the check on the standing draws tells them apart: read against the draws the cuts
    took away, a comparison that lost any is refused."""
    first = [lands_right("t", arm, case, 0) for arm in "ab" for case in range(FIXED_CASES)]
    again = [lands_right("t", arm, case, 1) for arm in "ab" for case in range(FIXED_CASES)]
    assert first != again and 0 < sum(first) < len(first)

    engine = make_engine("cut", "alike-20x", "grade")
    job_id, launch_id = await held_launch(engine, 8)
    await job_cancel(engine.ops, job_id, SCOPE, reason="shipping a fix")
    await job_cancel(engine.ops, job_id, SCOPE, reason="shipping a fix")
    await engine.ops.launch.job_manager.wait_for([launch_id])
    family = await taken_up_and_read(engine, job_id, launch_id)
    (compared,) = family.comparisons
    draws = dict(engine.landings.draws)
    redrawn = {cell: drew for cell, drew in draws.items() if len(drew) > 1}
    assert len(redrawn) == SETTINGS.max_concurrent_cells
    outcome = Outcome(
        compared.verdict in ("improved", "regressed"),
        1,
        Cuts(again={arm: sum(cell[0] == arm for cell in redrawn) for arm in "ab"}),
        ((8, compared.p_raw, family.look_alpha or family.alpha),),
        draws,
    )
    assert read_as_standing(outcome) is None
    assert "drew more than once" in str(drained_as_uninterrupted(outcome))
    uncounted = replace(outcome, cuts=Cuts())
    assert "drew again" in str(read_as_standing(uncounted)), (
        "a cell that drew again with no take-up running it is a race"
    )
    # Every pair a win for the one arm is the least p this many cases can read, far from what two arms alike read; draws
    # merely flipped can read the same p, since p stops at 1.
    decided = {cell: [*drew[:-1], cell[0] == "a"] for cell, drew in draws.items()}
    assert "the product read p" in str(read_as_standing(replace(outcome, draws=decided)))


@pytest.mark.parametrize(("reading", "grader"), [("fixed", "grade"), ("looks", "check")])
async def test_a_drained_engine_comparison_reads_as_the_uninterrupted_one_on_its_first_draws(
    reading: Reading, grader: Grader
) -> None:
    """Drained, every cell of a comparison draws once, and each look's p and verdict are the family's rule on those first
    draws: the comparison separates exactly where the uninterrupted reading of the same answers does, so its rate is at
    most the exact rate. A few comparisons, at the law that leans most where a cut is allowed."""
    run = at_a_fixed_count if reading == "fixed" else watched_over_planned_looks
    for index in range(SMOKE):
        tag = comparison_tag("smoke-exact", reading, "b-slower-20x", grader, "drain", index)
        outcome = await run(tag, "b-slower-20x", grader, "drain")
        assert outcome.reads and drained_as_uninterrupted(outcome) is None, drained_as_uninterrupted(outcome)
