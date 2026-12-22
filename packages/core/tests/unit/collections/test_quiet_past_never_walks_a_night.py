"""A full's quiet check answers a span no durable list covers by key, never by a walk of the whole span.

Cobalt dev, 2026-12-16: a full's rule-2 check (``cut_updates.check_full`` -> ``delta_list.quiet_past`` with
``data_only``) whose span the durable list could not cover (the table never listed, its list begun again after the pin,
thinned, a gap, unreadable) fell back to walking every record of the table from the pin (:945032) to the head
(:1050406): 105,374 records, ~64 MiB a pod over NATS. The check now asks the log's newest data record of the table by
key (one read a key): with the log holding the pin, a newest data record at or before the pin vouches the span; else
the span is refused with nothing walked, and released when the copy reads that newest data record (its pin moves to
it). A walk is kept only for spans of at most ``_WALKED_SPAN`` log sequences.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, Final

import pytest
from threetears.nats.change_log import ChangeLogState

from threetears.core.collections import delta_list
from threetears.core.collections.delta_list import DeltaListPast, append_delta_list_job, quiet_past
from threetears.core.collections.epoch_change import EpochChange, EpochWalk
from threetears.core.process_workers import ProcessWorkers
from threetears.core.testing.delta_lists import delta_list_entry
from packages.core.tests.copy_workers_support import as_the_pool

_INCARNATION: Final = "inc"
_TABLE: Final = "lsf"
#: the copy's data mark every replica's pin stood at on 2026-12-16 dev, and the log's head the set position stood at
_PIN: Final = 945_032
_HEAD: Final = 1_050_406
#: the quiet-time cleanup floor the cleanup records were worked out against (any row epoch)
_CLEANUP_FLOOR: Final = 7
#: the longest span, in log sequences, a full's check still walks (``delta_list._WALKED_SPAN``)
_WALKED_SPAN: Final = 4096
#: where a list begun again after the pin starts (a reset emptied the volume; the writer lists from its new start)
_BEGUN_AGAIN: Final = _HEAD - 1_000

#: the list states the durable list cannot cover the span in: the two built on the volume, the rest as its read says
_UNCOVERED: Final = ("never-listed", "begun-again-after-the-pin", "thinned", "list_gap", "unreadable")


def _records() -> tuple[EpochChange, ...]:
    """the table's records from the pin (a write: the copy's data mark) to the head, every later one cleanup's."""
    made: list[EpochChange] = []  # function-local
    for seq in range(_PIN, _HEAD + 1):
        token = f"{_INCARNATION}:{seq}"
        if seq == _PIN:
            made.append(EpochChange.model_construct(table=_TABLE, token=token))
        else:
            made.append(EpochChange.model_construct(table=_TABLE, token=token, cleanup_floor=_CLEANUP_FLOOR))
    return tuple(made)


@pytest.fixture(scope="module")
def records() -> tuple[EpochChange, ...]:
    """the night's records, made once for the module."""
    return _records()


class _CountedLog:
    """the epoch log holding every record of the table from the pin on (or, ``aged``, none before the head): its keyed
    reads, and its walk of the table's records, counting each record a walk hands back (what the check pulls over
    NATS). It cannot say a table's newest data record."""

    def __init__(self, records: tuple[EpochChange, ...], *, aged: bool = False) -> None:
        self.records = records
        self.first = _HEAD if aged else _PIN
        self.walks: list[tuple[str, str]] = []
        self.handed = 0

    def _state(self) -> ChangeLogState:
        return ChangeLogState(first_seq=self.first, last_seq=_HEAD, bytes=0, max_bytes=None, incarnation=_INCARNATION)

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        return self._state(), dict.fromkeys(tables, _HEAD)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        raise AssertionError("the check reads no record by its token")

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        assert table_name == _TABLE
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        self.walks.append((after, upto))
        found = self.records[max(low, self.first - 1) - _PIN + 1 : high - _PIN + 1]
        self.handed += len(found)
        return EpochWalk(changes=found, complete=low + 1 >= self.first, reason="aged_out")


class _DataLog(_CountedLog):
    """:class:`_CountedLog` that says each table's newest data record by its keyed read (``EpochLogNewestData``, as the
    hub's ``EpochGenerationReader`` does): ``data``."""

    def __init__(self, records: tuple[EpochChange, ...], *, data: int, aged: bool = False) -> None:
        super().__init__(records, aged=aged)
        self.data = data
        self.data_reads = 0

    async def newest_data_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        self.data_reads += 1
        return self._state(), dict.fromkeys(tables, self.data)


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    """the process workers the durable lists' blocks are read in."""
    made = ProcessWorkers(workers=1, name="quiet-never-walks")
    yield made
    await made.close()


def _begun_again(root: Path, records: tuple[EpochChange, ...]) -> None:
    """the writer's list of the table begun again after the pin: its records from :data:`_BEGUN_AGAIN` on, at
    positions from 1. Blocking."""
    tail = records[_BEGUN_AGAIN - _PIN :]
    entries = [delta_list_entry(position, change) for position, change in enumerate(tail, 1)]
    as_the_pool(append_delta_list_job, str(root), _TABLE, _INCARNATION, f"{_INCARNATION}:{_BEGUN_AGAIN - 1}", entries)


async def _uncovered(case: str, root: Path, records: tuple[EpochChange, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    """the list as ``case`` leaves it: none, begun again after the pin, or read as thinned, a gap or unreadable."""
    if case == "begun-again-after-the-pin":
        await asyncio.to_thread(_begun_again, root, records)
    elif case in ("thinned", "list_gap"):

        async def incomplete(*_args: Any, **_kwargs: Any) -> DeltaListPast:
            return DeltaListPast(complete=False, reason=case)

        monkeypatch.setattr(delta_list, "delta_list_past", incomplete)
    elif case == "unreadable":

        async def unreadable(*_args: Any, **_kwargs: Any) -> DeltaListPast:
            raise OSError("the volume answered EIO")

        monkeypatch.setattr(delta_list, "delta_list_past", unreadable)


async def _checked(reader: _CountedLog, root: Path, lists: ProcessWorkers, *, pin: int = _PIN) -> bool:
    """a full's check of the table pinned at ``pin`` under a set position at the head: whether it is quiet."""
    quiet = await quiet_past(
        reader,
        {_TABLE: (f"{_INCARNATION}:{pin}", pin, _HEAD)},
        data_only=True,
        list_root=root,
        list_workers=lists,
    )
    return _TABLE in quiet


@pytest.mark.parametrize("case", _UNCOVERED)
async def test_a_night_span_no_list_covers_is_vouched_by_its_newest_data_record_with_nothing_walked(
    tmp_path: Path,
    lists: ProcessWorkers,
    records: tuple[EpochChange, ...],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Flips if a full's check over ~100k cleanup records (pin :945032 to head :1050406, cobalt dev 2026-12-16) that
    no durable list covers walks the log: the log still holds the pin, so the table's newest data record, read by key,
    at the pin vouches the span, and no record is walked. Fails on the code before it: one walk of 105,374 records."""
    await _uncovered(case, tmp_path, records, monkeypatch)
    reader = _DataLog(records, data=_PIN)
    assert await _checked(reader, tmp_path, lists)
    assert reader.handed == 0, f"the check pulled {reader.handed:,} log records; one keyed read answers the span"
    assert reader.walks == [] and reader.data_reads == 1


@pytest.mark.parametrize("case", _UNCOVERED)
@pytest.mark.parametrize("keyed", [False, True], ids=["no-newest-data-read", "newest-data-past-the-pin"])
async def test_a_night_span_nothing_vouches_by_key_is_refused_with_nothing_walked(
    tmp_path: Path,
    lists: ProcessWorkers,
    records: tuple[EpochChange, ...],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    keyed: bool,
) -> None:
    """Flips if a span no list covers and no keyed read vouches is walked, or vouched: a log that cannot say the newest
    data record, or says one past the pin (a write the copy has not read, or a cleanup record of a hub built before the
    field, read as data), refuses the full loudly (late, never wrong), with no record walked. Fails on the code before
    it: one walk of 105,374 records."""
    await _uncovered(case, tmp_path, records, monkeypatch)
    reader = _DataLog(records, data=_PIN + 7) if keyed else _CountedLog(records)
    assert not await _checked(reader, tmp_path, lists)
    assert reader.handed == 0, f"the check pulled {reader.handed:,} log records walking a span it cannot vouch"
    assert reader.walks == []


async def test_a_refusal_by_a_newest_data_record_past_the_pin_ends_when_the_copy_reads_it(
    tmp_path: Path, lists: ProcessWorkers, records: tuple[EpochChange, ...]
) -> None:
    """Flips if what releases the refusal does not: the copy reads the table's newest data record by the same keyed
    read (``GenerationMarks.saw_newest``) and its pin moves to it; the next check from that pin is vouched by key, with
    nothing walked."""
    data = _PIN + 7
    reader = _DataLog(records, data=data)
    assert not await _checked(reader, tmp_path, lists)
    assert await _checked(reader, tmp_path, lists, pin=data)
    assert reader.handed == 0 and reader.walks == []


async def test_a_night_span_the_log_aged_past_with_no_list_reads_no_record_and_refuses(
    tmp_path: Path, lists: ProcessWorkers, records: tuple[EpochChange, ...]
) -> None:
    """Flips if a span the log aged past is vouched by the log's newest data record (a key whose every record aged out
    is not read) or walked: refused with nothing walked; ``check_full`` then reads the writer's data mark
    (``test_cut_updates``)."""
    reader = _DataLog(records, data=_PIN, aged=True)
    assert not await _checked(reader, tmp_path, lists)
    assert reader.handed == 0 and reader.walks == []


async def test_a_short_span_no_keyed_read_vouches_is_still_walked(
    tmp_path: Path, lists: ProcessWorkers, records: tuple[EpochChange, ...]
) -> None:
    """Flips if the walk kept for a short span (a table written again a few records past the copy's mark, dev replay
    2026-12-12: 28 sequences) is dropped: within ``_WALKED_SPAN`` sequences of the start the table's records are walked
    as before, and cleanup's alone vouch."""
    pin = _HEAD - _WALKED_SPAN
    reader = _CountedLog(records)
    assert await _checked(reader, tmp_path, lists, pin=pin)
    assert reader.walks == [(f"{_INCARNATION}:{pin}", f"{_INCARNATION}:{_HEAD}")]
    assert reader.handed == _WALKED_SPAN
