"""A full's check judges a night-sized walk of a table's records off the event loop.

Cobalt dev, 2026-12-16, after a cold start: 72 event-loop stalls in 2 minutes (04:33:58-04:35:59Z, 4.9 s in all, up to
106 ms each) in ``delta_list._quiet_before_a_later_write``, each claimed cut's full check (``cut_updates.check_full``)
judging the table's records from its pin (:945032) to the log's head (:1050406), about 100k of them nearly all
quiet-time cleanup's, one record at a time on the loop. ``quiet_past`` now judges a walk of
``delta_list._INLINE_JUDGED`` records or more on a thread taking turns with the loop, and lets its records go there,
answering exactly what it answered on the loop.
"""

from __future__ import annotations

import asyncio
import gc
from collections.abc import Sequence

import pytest
from threetears.nats.change_log import ChangeLogState

from threetears.core.collections.delta_list import quiet_past
from threetears.core.collections.epoch_change import RESET_REASON, EpochChange, EpochWalk
from threetears.core.testing.loop_lateness import cpu_gaps_while, longest_hold

#: the most CPU the process may spend in one gap of a ticker on the loop while the walk is judged: a GIL switch
#: interval, as the list entries' bound (test_delta_list_entries_off_loop). On the loop a night's walk held one turn
#: up to 106 ms on cobalt dev 2026-12-16
_HOLD_BOUND = 0.005

_INCARNATION = "inc"
_TABLE = "lsf"
#: the copy's data mark every replica's pin stood at on 2026-12-16 dev, and the log's head the set position stood at
_PIN = 945_032
_HEAD = 1_050_406
#: the quiet-time cleanup floor the cleanup records were worked out against (any row epoch)
_CLEANUP_FLOOR = 7


def _walk(count: int, *, data_at: int | None = None, reset_at: int | None = None) -> EpochWalk:
    """the table's walk from the pin: ``count`` records up to the head, every one cleanup's except a data record at
    index ``data_at`` and a reset at index ``reset_at``. Complete: it reaches the head."""
    first = _HEAD - count + 1
    made: list[EpochChange] = []  # function-local
    for index in range(count):
        token = f"{_INCARNATION}:{first + index}"
        if index == data_at:
            made.append(EpochChange.model_construct(table=_TABLE, token=token))
        elif index == reset_at:
            made.append(EpochChange.model_construct(table=_TABLE, token=token, whole_table=True, reason=RESET_REASON))
        else:
            made.append(EpochChange.model_construct(table=_TABLE, token=token, cleanup_floor=_CLEANUP_FLOOR))
    return EpochWalk(changes=tuple(made), complete=True)


class _HandedLog:
    """the epoch log's keyed reads and its walk of one table, handing its one walk over (the caller then holds its only
    reference, as a walk the log reads for the call): the log holds every record from the pin on."""

    def __init__(self, walk: EpochWalk) -> None:
        self.handed: list[EpochWalk] = [walk]
        self.walks = 0

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        state = ChangeLogState(first_seq=_PIN, last_seq=_HEAD, bytes=0, max_bytes=None, incarnation=_INCARNATION)
        return state, dict.fromkeys(tables, _HEAD)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        raise AssertionError("the check reads no record by its token")

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        assert (table_name, after, upto) == (_TABLE, f"{_INCARNATION}:{_PIN}", f"{_INCARNATION}:{_HEAD}")
        self.walks += 1
        return self.handed.pop()


async def _quiet(reader: _HandedLog) -> frozenset[str]:
    """a full's check of the table pinned at the data mark under a set position at the head."""
    return await quiet_past(
        reader, {_TABLE: (f"{_INCARNATION}:{_PIN}", _PIN, _HEAD)}, data_only=True, list_root=None, list_workers=None
    )


@pytest.mark.parametrize("count", [5, 3_000], ids=["on-the-loop", "on-a-thread"])
@pytest.mark.parametrize(
    ("data_at", "reset_at", "quiet"),
    [(None, None, True), (2, None, False), (None, 3, False)],
    ids=["cleanup-only", "a-write-between", "a-reset"],
)
async def test_the_verdict_is_the_same_on_the_loop_and_off_it(
    count: int, data_at: int | None, reset_at: int | None, quiet: bool
) -> None:
    """Flips if judging the walk on a thread answers otherwise than on the loop: cleanup's records alone vouch, a data
    record between the pin and the floor or a reset in the walk refuses, at either size."""
    reader = _HandedLog(await asyncio.to_thread(_walk, count, data_at=data_at, reset_at=reset_at))
    assert (_TABLE in await _quiet(reader)) is quiet
    assert reader.walks == 1


# bounds its own time on the host (cpu_gaps_while): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_night_sized_walk_of_cleanup_records_holds_the_loop_under_a_switch_interval() -> None:
    """Flips if the walk's ~100k records (pin :945032 to head :1050406, cobalt dev 2026-12-16) are judged, or let go, on
    the loop in one turn: it held the loop up to 106 ms a check there. The span is still vouched for."""
    reader = _HandedLog(await asyncio.to_thread(_walk, _HEAD - _PIN))
    answers: list[frozenset[str]] = []

    async def checked() -> None:
        answers.append(await _quiet(reader))

    await asyncio.to_thread(gc.collect)
    gc.disable()
    try:
        wall, held = longest_hold(await cpu_gaps_while(checked))
    finally:
        gc.enable()
    assert answers == [frozenset({_TABLE})]
    assert held < _HOLD_BOUND, (
        f"the process spent {held * 1000:.1f} ms of CPU with the loop held ({wall * 1000:.1f} ms of wall) while a walk "
        f"of {_HEAD - _PIN:,} cleanup records was judged"
    )
