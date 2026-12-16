"""A full's quiet check answers a night-sized span from the durable delta list by key, the log read only past its end.

Cobalt dev, 2026-12-16 11:35Z: a full's rule-2 check (``cut_updates.check_full`` -> ``delta_list.quiet_past`` with
``data_only``) walked the NATS change log record by record from the pin (:945032) to the head (~:1050406), about 100k
quiet-time cleanup records, ~64 MiB a pod; NATS cut both pods off as slow consumers and the move hung. The durable list
holds the same records' facts: the check now reads it from the pin's place, in a worker, and walks the log only for the
records past the list's end (the writer's lag). Where the list cannot vouch, a night's span is never walked.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Final

import pytest
from threetears.nats.change_log import ChangeLogState

from threetears.core.collections.delta_list import append_delta_list_job, quiet_past
from threetears.core.collections.epoch_change import RESET_REASON, EpochChange, EpochWalk
from threetears.core.process_workers import ProcessWorkers
from threetears.core.testing.delta_lists import delta_list_entry
from packages.core.tests.copy_workers_support import as_the_pool

_INCARNATION: Final = "inc"
_TABLE: Final = "lsf"
#: the copy's data mark every replica's pin stood at on 2026-12-16 dev, and the log's head the set position stood at
_PIN: Final = 945_032
_HEAD: Final = 1_050_406
#: the head of the refusing cases' shorter span: a refusal is the same at any size, the night's cost is the quiet case's
_SHORT_HEAD: Final = _PIN + 3_000
#: the records past the list's end: what the writer has not listed yet (its lag, a list round's records)
_TAIL: Final = 64
#: the quiet-time cleanup floor the cleanup records were worked out against (any row epoch)
_CLEANUP_FLOOR: Final = 7


def _records(head: int, *, data_at: int | None = None, reset_at: int | None = None) -> tuple[EpochChange, ...]:
    """the table's records from the pin (a write: the copy's data mark) to ``head``, every later one cleanup's except
    a write at count ``data_at`` and a reset at count ``reset_at``."""
    made: list[EpochChange] = []  # function-local
    for seq in range(_PIN, head + 1):
        token = f"{_INCARNATION}:{seq}"
        if seq in (_PIN, data_at):
            made.append(EpochChange.model_construct(table=_TABLE, token=token))
        elif seq == reset_at:
            made.append(EpochChange.model_construct(table=_TABLE, token=token, whole_table=True, reason=RESET_REASON))
        else:
            made.append(EpochChange.model_construct(table=_TABLE, token=token, cleanup_floor=_CLEANUP_FLOOR))
    return tuple(made)


class _CountedLog:
    """the epoch log holding every record of the table from the pin on: its keyed reads, and its walk of the table's
    records, counting each record a walk hands back (what the check pulls over NATS)."""

    def __init__(self, records: tuple[EpochChange, ...]) -> None:
        self.records = records
        self.walks: list[tuple[str, str]] = []
        self.handed = 0

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        head = _PIN + len(self.records) - 1
        state = ChangeLogState(first_seq=_PIN, last_seq=head, bytes=0, max_bytes=None, incarnation=_INCARNATION)
        return state, dict.fromkeys(tables, head)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        raise AssertionError("the check reads no record by its token")

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        assert table_name == _TABLE
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        self.walks.append((after, upto))
        found = self.records[low - _PIN + 1 : high - _PIN + 1]
        self.handed += len(found)
        resets = tuple(int(each.token.rpartition(":")[2]) for each in found if each.reason == RESET_REASON)
        return EpochWalk(changes=found, complete=True, resets=resets)


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    """the process workers the durable lists' blocks are read in."""
    made = ProcessWorkers(workers=1, name="quiet-from-the-list")
    yield made
    await made.close()


def _listed(root: Path, records: tuple[EpochChange, ...]) -> None:
    """the writer's list of the table: every record from the pin up to :data:`_TAIL` short of the head, at positions
    from 1. Blocking."""
    entries = [delta_list_entry(position, change) for position, change in enumerate(records[:-_TAIL], 1)]
    as_the_pool(append_delta_list_job, str(root), _TABLE, _INCARNATION, f"{_INCARNATION}:{_PIN - 1}", entries)


async def _checked(reader: _CountedLog, root: Path, lists: ProcessWorkers, head: int) -> bool:
    """a full's check of the table pinned at the data mark under a set position at ``head``: whether it is quiet."""
    quiet = await quiet_past(
        reader,
        {_TABLE: (f"{_INCARNATION}:{_PIN}", _PIN, head)},
        data_only=True,
        list_root=root,
        list_workers=lists,
    )
    return _TABLE in quiet


@pytest.mark.parametrize(
    ("head", "data_at", "reset_at", "quiet"),
    [
        (_HEAD, None, None, True),
        (_SHORT_HEAD, _PIN + 1_500, None, False),
        (_SHORT_HEAD, _SHORT_HEAD - 3, None, False),
        (_SHORT_HEAD, None, _SHORT_HEAD - 3, False),
    ],
    ids=["cleanup-only", "a-write-in-the-list", "a-write-in-the-tail", "a-reset-in-the-tail"],
)
async def test_a_night_sized_quiet_span_reads_the_list_and_only_the_logs_tail(
    tmp_path: Path, lists: ProcessWorkers, head: int, data_at: int | None, reset_at: int | None, quiet: bool
) -> None:
    """Flips if a full's check over ~100k cleanup records (pin :945032 to head :1050406, cobalt dev 2026-12-16) walks
    the log over the span the list covers: it reads the log only for the :data:`_TAIL` records past the list's end,
    one walk from there, and answers as the walk did (cleanup alone vouches; a write, listed or in the tail, or a reset
    in the tail refuses; those at a shorter span). Fails on the code before it: one walk of 105,374 records from the
    pin."""
    records = await asyncio.to_thread(_records, head, data_at=data_at, reset_at=reset_at)
    await asyncio.to_thread(_listed, tmp_path, records)
    reader = _CountedLog(records)
    assert await _checked(reader, tmp_path, lists, head) is quiet
    assert reader.handed == _TAIL, f"the check pulled {reader.handed:,} log records; the list covers all but {_TAIL}"
    assert reader.walks == [(f"{_INCARNATION}:{head - _TAIL}", f"{_INCARNATION}:{head}")], reader.walks


async def test_a_night_span_no_list_covers_is_refused_with_nothing_walked(
    tmp_path: Path, lists: ProcessWorkers
) -> None:
    """Flips if a night-sized span with no durable list (never listed, or begun again after the pin), which a log that
    cannot say the table's newest data record cannot vouch by key, is walked: it is refused (late, never wrong) with no
    record pulled, where the code before it walked the whole span from the pin, 105,374 records. The keyed answers and
    what releases the refusal: ``test_quiet_past_never_walks_a_night``."""
    records = await asyncio.to_thread(_records, _HEAD)
    reader = _CountedLog(records)
    assert not await _checked(reader, tmp_path, lists, _HEAD)
    assert reader.walks == [], reader.walks
    assert reader.handed == 0
