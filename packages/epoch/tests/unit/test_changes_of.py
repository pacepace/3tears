"""a reader reads the change records of many epochs of one table together: one read of the log a run, never one an
epoch.

Reports' replay run 20 (2026-11-29): a copy follower's pass of one load read its 560 epochs' records one at a time
(``EpochGenerationReader.change``: the log's state, and a named consumer made, read and deleted a key), 23-47 s of the
pass's staging. The contract this pins (``EpochGenerationReader.changes_of``):

- each epoch's record is what ``change`` answers for it, in the order asked, read in one read of the log a key while
  the epochs lie within ``_EPOCH_RUN_GAP`` of each other, the other tables' records between them skipped;
- epochs lying further apart are read in a run each, never more reads than epochs;
- an epoch the log does not hold (another incarnation, past its head, no token) is ``None``, as ``change`` answers;
  another table's sequence raises, as ``change`` does;
- ``read_changes`` reads one at a time from a reader that cannot read them together.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, read_changes
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.epoch import EpochGenerationReader, EpochGenerationSource
import threetears.epoch.generation as generation
from threetears.nats.subjects import set_default_namespace

_TABLE = "changes_of_results"
_OTHER = "changes_of_other"


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("changesof")


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """every read of the log's records (``records_after``), as its range."""
    seen: list[tuple[int, int]] = []
    records_after = FakeChangeLog.records_after

    async def counted(self: FakeChangeLog, key: str, seq: int, upto: int) -> Any:
        seen.append((seq, upto))
        return await records_after(self, key, seq, upto)

    monkeypatch.setattr(FakeChangeLog, "records_after", counted)
    return seen


async def _written(source: EpochGenerationSource, table: str, key: str) -> str:
    return await source.advance_with_change(table, [ChangedRow(ids=[key])])


def _keys(records: Sequence[EpochChange | None]) -> list[str | None]:
    return [None if record is None else record.rows[0].ids[0] for record in records]


async def test_a_runs_records_are_change_s_in_the_order_asked_in_one_read(reads: list[tuple[int, int]]) -> None:
    """Flips if the records read together differ from ``change``'s, come back out of order, or take a read an epoch."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    tokens: list[str] = []
    for at in range(20):
        tokens.append(await _written(source, _TABLE, f"k{at}"))
        await _written(source, _OTHER, f"o{at}")
    reader = EpochGenerationReader(bus)
    asked = [tokens[7], tokens[2], tokens[19], tokens[11]]
    one_by_one = [await reader.change(_TABLE, token) for token in asked]
    reads.clear()
    together = await reader.changes_of(_TABLE, asked)
    assert together == tuple(one_by_one)
    assert _keys(together) == ["k7", "k2", "k19", "k11"]
    assert len(reads) == 1, reads


async def test_epochs_further_apart_than_the_gap_are_a_read_each_run(
    reads: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a run walks past more than the gap of records not asked for, or if runs cost more reads than epochs."""
    monkeypatch.setattr(generation, "_EPOCH_RUN_GAP", 4)
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    tokens = [await _written(source, _TABLE, f"k{at}") for at in range(30)]
    reader = EpochGenerationReader(bus)
    reads.clear()
    together = await reader.changes_of(_TABLE, [tokens[0], tokens[2], tokens[3], tokens[20], tokens[29]])
    assert _keys(together) == ["k0", "k2", "k3", "k20", "k29"]
    assert len(reads) == 3, reads
    assert all(upto - after <= 4 for after, upto in reads), reads


async def test_an_epoch_the_log_does_not_hold_is_none_and_another_tables_raises() -> None:
    """Flips if ``changes_of`` answers an epoch ``change`` answers None for, or reads another table's record as this
    one's."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    mine = await _written(source, _TABLE, "k0")
    theirs = await _written(source, _OTHER, "o0")
    incarnation, _, seq = mine.rpartition(":")
    reader = EpochGenerationReader(bus)
    asked = [mine, f"other-incarnation:{seq}", f"{incarnation}:999", "no token"]
    assert [await reader.change(_TABLE, token) for token in asked[1:]] == [None, None, None]
    assert _keys(await reader.changes_of(_TABLE, asked)) == ["k0", None, None, None]
    assert await reader.changes_of(_TABLE, []) == ()
    with pytest.raises(GenerationUnavailableError):
        await reader.change(_TABLE, theirs)
    with pytest.raises(GenerationUnavailableError):
        await reader.changes_of(_TABLE, [mine, theirs])


class _OneAtATime:
    """a log that reads one record at a time only."""

    def __init__(self, records: dict[str, EpochChange]) -> None:
        self.records = records
        self.asked: list[str] = []

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        self.asked.append(token)
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return EpochWalk(changes=(), complete=False)


async def test_read_changes_reads_one_at_a_time_from_a_reader_that_cannot_read_them_together() -> None:
    records = {f"i:{n}": EpochChange(table=_TABLE, token=f"i:{n}", rows=[ChangedRow(ids=[f"k{n}"])]) for n in (1, 2)}
    reader = _OneAtATime(records)
    assert _keys(await read_changes(reader, _TABLE, ["i:2", "i:9", "i:1"])) == ["k2", None, "k1"]
    assert reader.asked == ["i:2", "i:9", "i:1"]
    assert await read_changes(reader, _TABLE, []) == ()
