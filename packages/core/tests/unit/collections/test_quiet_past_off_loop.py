"""A full's check judges a night-sized walk of a table's records off the event loop.

Cobalt dev, 2026-12-16, after a cold start: 72 event-loop stalls in 2 minutes (04:33:58-04:35:59Z, 4.9 s in all, up to
106 ms each) in ``delta_list._quiet_before_a_later_write``, each claimed cut's full check (``cut_updates.check_full``)
judging the table's records from its pin (:945032) to the log's head (:1050406), about 100k of them nearly all
quiet-time cleanup's, one record at a time on the loop. ``quiet_past`` now judges a walk of
``delta_list._INLINE_JUDGED`` records or more on a thread taking turns with the loop, and lets its records go there,
answering exactly what it answered on the loop. Since a full's check walks no span longer than
``delta_list._WALKED_SPAN`` log sequences (a longer one is answered by key or refused,
``test_quiet_past_never_walks_a_night``), the walks here start that close to the head; the night's span is answered
with nothing judged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import pytest
from threetears.nats.change_log import ChangeLogState

from threetears.core.collections.delta_list import quiet_past
from threetears.core.collections.epoch_change import RESET_REASON, EpochChange, EpochWalk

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
    """the epoch log's keyed reads and its walk of one table from ``start``, handing its one walk over (the caller then
    holds its only reference, as a walk the log reads for the call): the log holds every record from the pin on."""

    def __init__(self, walk: EpochWalk, start: int) -> None:
        self.handed: list[EpochWalk] = [walk]
        self.start = start
        self.walks = 0

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        state = ChangeLogState(first_seq=_PIN, last_seq=_HEAD, bytes=0, max_bytes=None, incarnation=_INCARNATION)
        return state, dict.fromkeys(tables, _HEAD)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        raise AssertionError("the check reads no record by its token")

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        assert (table_name, after, upto) == (_TABLE, f"{_INCARNATION}:{self.start}", f"{_INCARNATION}:{_HEAD}")
        self.walks += 1
        return self.handed.pop()


async def _quiet(reader: _HandedLog) -> frozenset[str]:
    """a full's check of the table pinned at the walk's start under a set position at the head."""
    start = reader.start
    return await quiet_past(
        reader, {_TABLE: (f"{_INCARNATION}:{start}", start, _HEAD)}, data_only=True, list_root=None, list_workers=None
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
    reader = _HandedLog(await asyncio.to_thread(_walk, count, data_at=data_at, reset_at=reset_at), _HEAD - count)
    assert (_TABLE in await _quiet(reader)) is quiet
    assert reader.walks == 1


async def test_a_night_sized_span_is_answered_with_no_record_judged() -> None:
    """Flips if the walk's ~100k records (pin :945032 to head :1050406, cobalt dev 2026-12-16) are walked and judged
    at all: judged on the loop they held it up to 106 ms a check there, and off it they still pulled ~64 MiB over NATS.
    A log that cannot vouch the span by key refuses it, nothing walked (late, never wrong)."""
    reader = _HandedLog(await asyncio.to_thread(_walk, _HEAD - _PIN), _PIN)
    assert await _quiet(reader) == frozenset()
    assert reader.walks == 0
