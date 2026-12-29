"""A walk of the epoch log over thousands of records holds the event loop a fraction of a millisecond at a time: its
bodies are read on a thread taking turns with the loop.

Cobalt dev, 2026-12-15: event-loop stalls of 50-230 ms, 9 of 10 stall stacks a change-log walk reading every body
with pydantic on the loop (``read_epoch_change_body``, ``EpochChange._names_its_reach``, ``stored_prev`` under
``EpochGenerationReader.changes_after``), reached from the writer's start (``_relearn``), its quiet pass
(``_restored_past``) and a copy's catch-up (``catch_up_generation``); the tenth the list round's entries
(``delta_list_entry`` from ``_advance_list``). The work grows with the records since the last fold: thousands.

The contract:

- a walk past the inline bound answers exactly what the records read one at a time answer (``change``), its resets
  and its skipped records too, and a malformed record still fails the walk;
- ``changes_of`` past the bound answers what ``change`` answers, in the order asked;
- timed apart (``loop_timing``): at 4,000 records the walk and ``changes_of`` hold the loop under 5 ms of the process's
  CPU a gap (``cpu_gaps_while``). On the loop the walk held one turn 25-40 ms here.

The list round's entries: ``core/tests/unit/collections/test_delta_list_entries_off_loop.py``.
"""

from __future__ import annotations

import asyncio
import gc
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from threetears.core.collections.epoch_change import ChangedRow, EpochChange
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.tenancy import epoch_change_key
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.core.testing.loop_lateness import Gap, cpu_gaps_while
from threetears.epoch import EpochGenerationReader, EpochGenerationSource
from threetears.epoch.generation import EPOCH_CHANGES_BUCKET
from threetears.nats.subjects import set_default_namespace

from packages.core.tests.own_hold_support import own_hold

_TABLE = "off_loop_results"
_OTHER = "off_loop_other"

#: past the walk's inline bound (generation._INLINE_BODIES, 64): read on the thread
_PAST_INLINE = 200

#: the records a timed walk reads: thousands, as a writer's start after a burst walks
_RECORDS = 4_000

#: the rows each record names: a commit of a few precincts
_ROWS = 8

#: the most CPU the process may spend in one gap of a ticker on the loop while the walk runs: a GIL switch interval,
#: as the refill's bound (test_refill_off_loop). On the loop the walk of _RECORDS held one turn 25-40 ms
_HOLD_BOUND = 0.005


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("changesoffloop")


async def _written(source: EpochGenerationSource, table: str, at: int) -> str:
    return await source.advance_with_change(table, [ChangedRow(ids=[f"k{at}", str(row)]) for row in range(_ROWS)])


async def _log_of(count: int, *, other_every: int = 0) -> tuple[FakeNatsClient, list[str]]:
    """a log holding ``count`` records of the table (and one of another table every ``other_every``), and their
    tokens."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    tokens = []
    for at in range(count):
        tokens.append(await _written(source, _TABLE, at))
        if other_every and at % other_every == 0:
            await _written(source, _OTHER, at)
    return bus, tokens


def _mark_before(token: str) -> str:
    incarnation, _, seq = token.rpartition(":")
    return f"{incarnation}:{int(seq) - 1}"


class TestAWalkPastTheInlineBoundAnswersAsOneAtATime:
    async def test_a_long_walk_is_each_record_as_change_reads_it(self) -> None:
        """Flips if a walk read on the thread differs from the records read one at a time, in content or order."""
        count = _PAST_INLINE
        bus, tokens = await _log_of(count, other_every=7)
        reader = EpochGenerationReader(bus)
        walk = await reader.changes_after(_TABLE, _mark_before(tokens[0]), tokens[-1])
        one_by_one = tuple([await reader.change(_TABLE, token) for token in tokens])
        assert walk.complete
        assert walk.changes == one_by_one
        assert [change.token for change in walk.changes] == tokens

    async def test_a_long_walk_and_a_short_one_answer_alike(self) -> None:
        """Flips if the thread's walk and the loop's (below the bound) answer differently for the same records."""
        bus, tokens = await _log_of(_PAST_INLINE)
        reader = EpochGenerationReader(bus)
        long = await reader.changes_after(_TABLE, _mark_before(tokens[0]), tokens[-1])
        short = await reader.changes_after(_TABLE, tokens[-12], tokens[-1])
        assert long.changes[-11:] == short.changes
        assert (long.complete, long.reason, long.resets, long.skipped_to) == (
            short.complete,
            short.reason,
            short.resets,
            short.skipped_to,
        )

    async def test_a_malformed_record_in_a_long_walk_fails_it(self) -> None:
        """Flips if a malformed record read on the thread is passed, or fails as anything but unreadable."""
        bus, tokens = await _log_of(_PAST_INLINE)
        log: FakeChangeLog = bus.change_log(EPOCH_CHANGES_BUCKET)
        await log.append(epoch_change_key(_TABLE, None), b'{"table": "off_loop_results"}', msg_id="malformed")
        reader = EpochGenerationReader(bus)
        head = await reader.read(_TABLE)
        assert head is not None
        with pytest.raises(GenerationUnavailableError, match="malformed"):
            await reader.changes_after(_TABLE, _mark_before(tokens[0]), head)

    async def test_changes_of_past_the_bound_is_change_s_in_the_order_asked(self) -> None:
        """Flips if ``changes_of`` read on the thread differs from ``change``, or answers out of order."""
        bus, tokens = await _log_of(_PAST_INLINE)
        reader = EpochGenerationReader(bus)
        asked = list(reversed(tokens)) + ["no token", tokens[3]]
        together = await reader.changes_of(_TABLE, asked)
        assert together == tuple([await reader.change(_TABLE, token) for token in asked])


async def _held(work: Callable[[], Awaitable[Any]]) -> tuple[float, float]:
    """the longest gap of a ticker on the loop ``work`` itself made (:func:`own_hold`): its wall and the process's CPU
    over it. The collector is held for each window (as the refill's test holds it): what this measures is the work's own
    hold."""

    async def window() -> list[Gap]:
        await asyncio.to_thread(gc.collect)
        gc.disable()
        try:
            return await cpu_gaps_while(work)
        finally:
            gc.enable()

    return await own_hold(window, bound=_HOLD_BOUND)


# bounds its own time on the host (cpu_gaps_while): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
class TestTheLoopRunsWhileThousandsOfRecordsAreRead:
    async def test_a_walk_of_thousands_holds_the_loop_under_a_switch_interval(self) -> None:
        """Flips if the walk reads its bodies (or judges its chains) on the loop in one turn: 25-40 ms here."""
        bus, tokens = await _log_of(_RECORDS)
        reader = EpochGenerationReader(bus)
        after = _mark_before(tokens[0])
        walks: list[Any] = []

        async def walk() -> None:
            walks.append(await reader.changes_after(_TABLE, after, tokens[-1]))

        wall, held = await _held(walk)
        assert len(walks[0].changes) == _RECORDS and walks[0].complete
        assert held < _HOLD_BOUND, (
            f"the process spent {held * 1000:.1f} ms of CPU with the loop held ({wall * 1000:.1f} ms of wall) while a "
            f"walk read {_RECORDS:,} records"
        )

    async def test_changes_of_thousands_holds_the_loop_under_a_switch_interval(self) -> None:
        """Flips if ``changes_of`` reads its bodies on the loop in one turn."""
        bus, tokens = await _log_of(_RECORDS)
        reader = EpochGenerationReader(bus)
        answers: list[Any] = []

        async def read() -> None:
            answers.append(await reader.changes_of(_TABLE, tokens))

        wall, held = await _held(read)
        assert all(isinstance(change, EpochChange) for change in answers[0])
        assert held < _HOLD_BOUND, (
            f"the process spent {held * 1000:.1f} ms of CPU with the loop held ({wall * 1000:.1f} ms of wall) while "
            f"changes_of read {_RECORDS:,} records"
        )
