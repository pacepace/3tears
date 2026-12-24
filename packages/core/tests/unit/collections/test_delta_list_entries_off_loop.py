"""The writer's list round makes the entries of thousands of records on a thread taking turns with the event loop.

Cobalt dev, 2026-12-15: one of the 50-230 ms loop stalls was ``delta_list_entry`` from ``DeltaFolds._advance_list``, one
entry a record of the walk since the list's end, all in one turn. ``delta_list_entries`` makes them on the loop below
its inline bound and on a thread taking turns from it on, answering exactly ``delta_list_entry`` of each record.
"""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import pytest

from threetears.core.collections.delta_list import delta_list_entries
from threetears.core.collections.epoch_change import ChangedRow, EpochChange
from threetears.core.testing.delta_lists import delta_list_entry
from threetears.core.testing.loop_lateness import Gap, cpu_gaps_while

from packages.core.tests.own_hold_support import own_hold

#: the most CPU the process may spend in one gap of a ticker on the loop while the entries are made: a GIL switch
#: interval, as the refill's bound (test_refill_off_loop). On the loop 48,000 entries held one turn 17-20 ms here
_HOLD_BOUND = 0.005


def _changes(count: int) -> tuple[EpochChange, ...]:
    """``count`` records of every kind an entry tells apart: rows naming a file, a whole table's load, keys unknown."""
    made: list[EpochChange] = []
    for at in range(count):
        token = f"inc:{at + 1}"
        if at % 3 == 0:
            made.append(
                EpochChange(table="t", token=token, rows=[ChangedRow(ids=[str(at)])], delta_file=f"t/{at}.arrow")
            )
        elif at % 3 == 1:
            made.append(EpochChange(table="t", token=token, whole_table=True, prefixes=[{"state": "CA"}], s_min=1))
        else:
            made.append(EpochChange(table="t", token=token, keys_unknown=True))
    return tuple(made)


@pytest.mark.parametrize("count", [0, 5, 3_000])
async def test_the_entries_are_delta_list_entry_of_each_record(count: int) -> None:
    """Flips if the entries, made on the loop or on the thread, differ from ``delta_list_entry`` of each record."""
    changes = _changes(count)
    made = await delta_list_entries(7, changes)
    assert made == tuple(delta_list_entry(position, change) for position, change in enumerate(changes, 7))


# bounds its own time on the host (cpu_gaps_while): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_the_entries_of_tens_of_thousands_hold_the_loop_under_a_switch_interval() -> None:
    """Flips if the list round's entries are made on the loop in one turn."""
    changes = await asyncio.to_thread(_changes, 3_000)
    changes = changes * 16
    made: list[Any] = []

    async def entries() -> None:
        made.append(await delta_list_entries(1, changes))

    async def window() -> list[Gap]:
        await asyncio.to_thread(gc.collect)
        gc.disable()
        try:
            return await cpu_gaps_while(entries)
        finally:
            gc.enable()

    # the entries' own: a moment of the host's, charged to one window's gap, is not (own_hold)
    wall, held = await own_hold(window, bound=_HOLD_BOUND)
    assert [len(entry) for entry in made] == [len(changes)] * len(made)
    assert held < _HOLD_BOUND, (
        f"the process spent {held * 1000:.1f} ms of CPU with the loop held ({wall * 1000:.1f} ms of wall) while "
        f"{len(changes):,} list entries were made"
    )
