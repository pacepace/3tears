"""the durable list of each table's epoch records, kept as long as the delta files and read by list position
(``threetears.core.collections.delta_list``; build plan ``resilient-file-sets`` chunk T7).

The contract this pins:

- the writer's fold adds one entry per record of each folded table, in log order, numbered densely by the list: a
  commit split over several records, another writer's record and every flag included, another table's never;
- a commit that landed but whose entry a crash kept out is listed by the next writer's round, exactly; a file saved for
  a commit that never landed is never named; records that left the log before any round heard them are a gap entry;
- a read by position answers the same typed records the log's range read answers (superseded and confirmed derived the
  same way), each with its position, whatever the range's age, and where the reader stands after; the part the list
  has not reached yet comes from the log, numbered on; a range the list cannot give is a typed reason, never
  ``aged_out``; a position that disagrees with the list is a typed error;
- a record the log dropped for good (the walk's ``record_dropped``) is what the log's retention letting go of one is:
  ``list_behind_log`` to a reader, a gap entry in the writer's list, never a wait;
- cost: adding one record writes one block of bounded size, and reading R records opens at most ceil(R / 128) + 1
  blocks, over a history of 100,000 records;
- a token-only position is adopted once: its list position found in the list by name, or counted from the log past it;
- deleting, blocks whose every file is gone are removed with them, and a read below is told ``thinned``;
- a recorded position (``{incarnation}:{N}[@{K}]``) is read by one parser that refuses anything else, and compared only
  through its named comparisons: ``covers`` (at or past), ``is_past`` (strictly past), ``rank`` (the order of several
  against the copy's incarnation), each False or lowest across incarnations, never by count alone.
"""

from __future__ import annotations

import asyncio
import json
import math
import pickle
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.arrow_keys import PREFIX_WIDTH  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_delta_key_rows,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_recreate import DeltaRecreator  # noqa: E402
from threetears.core.collections import delta_fold  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_list import (  # noqa: E402
    DeltaListMismatchError,
    DeltaListPosition,
    PositionTextError,
    RecordedPosition,
    append_delta_list_job,
    begin_delta_list_job,
    delta_file_ranges_at,
    delta_list_gap,
    delta_list_head_job,
    delta_list_listed,
    delta_list_position,
    thin_delta_list_job,
)
from threetears.core.collections.epoch_change import (  # noqa: E402
    LIST_NOT_STARTED,
    LOG_RESTORING,
    OWED_WAIT,
    RECORD_DROPPED,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochLogExtent,
    EpochQuiet,
    EpochWalk,
    LogRestoring,
    delta_file_ranges,
    delta_range_keys,
    epoch_change_body,
    owed_delta_file_name,
    read_epoch_change_body,
)
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    current_full_manifest,
    publish_full_manifest,
)
from threetears.core.exceptions import FilelessResetError, GenerationUnavailableError  # noqa: E402
from threetears.core.process_workers import JobCost, MemoryMeasure, ProcessWorkers, job_cost, job_costs  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.nats.change_log import ChangeLogState  # noqa: E402
from threetears.core.testing.delta_lists import delta_list_entry  # noqa: E402
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402

_T, _OTHER, _INC = "votes", "tallies", "inc"
#: the entries a block holds, as the list declares it (``delta_list``'s module docstring)
_BLOCK = 128


def delta_list_block_path(root: Path, table: str, incarnation: str, block: int) -> Path:
    """where the list keeps a block, by its layout: ``<root>/<table>/records/<incarnation>/<block>.json``."""
    return root / table / "records" / incarnation / f"{block}.json"


_SCOPE = ("state", "state:")


class _Log:
    """the broker's epoch log: every table's records at one sequence, its oldest ``first`` held (retention took the
    ones before). Also the writer's generation source: a table's generation is its newest record's token."""

    def __init__(self) -> None:
        self.records: dict[int, EpochChange] = {}
        self.seq = 0
        self.first = 1
        self.walks = 0

    def add(self, table: str, **fields: Any) -> str:
        self.seq += 1
        token = f"{_INC}:{self.seq}"
        self.records[self.seq] = EpochChange(table=table, token=token, **fields)
        return token

    def commit(self, table: str, file: str | None) -> str:
        return self.add(table, rows=[ChangedRow(ids=["TX", "1"])], delta_file=file)

    def age_out(self) -> None:
        """retention takes every record held: the log's front moves past them."""
        self.first = self.seq + 1

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        seq = int(token.rpartition(":")[2])
        record = self.records.get(seq) if seq >= self.first else None
        return record if record is not None and record.table == table_name else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks += 1
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        if self.first > low + 1:
            return EpochWalk(changes=(), complete=False, first_missing=f"{_INC}:{low + 1}", reason="aged_out")
        found = tuple(
            record for seq, record in sorted(self.records.items()) if low < seq <= high and record.table == table_name
        )
        return EpochWalk(changes=found, complete=True)

    async def current(self, table_name: str) -> str:
        newest = max((seq for seq, record in self.records.items() if record.table == table_name), default=0)
        return f"{_INC}:{newest}"

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("the list never advances a generation")


class _LogWithFront(_Log):
    """a log that says where its front is (``EpochLogNewest``), as the broker's does."""

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        state = ChangeLogState(first_seq=self.first, last_seq=self.seq, bytes=0, max_bytes=None, incarnation=_INC)
        newest = {name: int((await self.current(name)).rpartition(":")[2]) for name in tables}
        return state, newest


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test delta list")
    try:
        yield made
    finally:
        await made.close()


def _listed(log: _Log, table: str = _T) -> list[tuple[Any, ...]]:
    """every record of ``table`` the log holds, as list entries numbered from 1."""
    found = [record for _, record in sorted(log.records.items()) if record.table == table]
    return [delta_list_entry(index, record) for index, record in enumerate(found, 1)]


def _write(root: Path, entries: Sequence[tuple[Any, ...]], starts_after: str = f"{_INC}:0") -> tuple[int, int]:
    written: tuple[int, int] = as_the_pool(append_delta_list_job, str(root), _T, _INC, starts_after, tuple(entries))
    return written


def _entries_on_disk(root: Path, table: str = _T) -> list[tuple[Any, ...]]:
    """every entry of the table's list, block by block by name, for the test's own checks."""
    entries: list[tuple[Any, ...]] = []
    block = 0
    while (path := delta_list_block_path(root, table, _INC, block)).is_file():
        body = json.loads(path.read_bytes())
        entries.extend(
            (
                item["k"],
                item["token"],
                item["file"],
                item["unconfirmed"],
                item["intent"],
                item["whole_table"],
                item["reset"],
                item["keys_unknown"],
                item["cleanup"],
                item["s_min"],
                item["s_max"],
                item["gap_after"],
            )
            for item in body["entries"]
        )
        block += 1
    return entries


async def _at(log: _Log, root: Path, workers: ProcessWorkers, after: DeltaListPosition, upto: str) -> Any:
    (answer,) = await delta_file_ranges_at(log, root, {_T: (after, upto)}, workers=workers)
    return answer


# --- the read by position --------------------------------------------------------------------------------------------


async def test_a_read_by_position_answers_the_records_their_positions_and_where_the_reader_stands(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a read by position answers a record at or before the reader's position, one past its copy position,
    another table's, out of order or numbered other than the list numbers it, or says the reader stands anywhere but
    (its copy position, the position of the last record at or before it)."""
    log = _Log()
    tokens = []
    for n in range(1, 8):
        tokens.append(log.commit(_T, f"{_T}/v1-a{n}.arrow"))
        log.commit(_OTHER, f"{_OTHER}/v1-b{n}.arrow")
    _write(tmp_path, _listed(log))
    quiet_mark = f"{_INC}:{int(tokens[5].rpartition(':')[2]) + 1}"  # another table's record: no record of ours
    answer = await _at(log, tmp_path, workers, DeltaListPosition(tokens[1], 2), quiet_mark)
    assert answer.span.outcome == "complete"
    assert [r.token for r in answer.span.records] == tokens[2:6]
    assert [r.position for r in answer.span.records] == [3, 4, 5, 6]
    assert [r.file for r in answer.span.records] == [f"{_T}/v1-a{n}.arrow" for n in range(3, 7)]
    assert answer.reached == DeltaListPosition(quiet_mark, 6)
    assert log.walks == 0, "the list held the whole range: the log was not read"
    again = await _at(log, tmp_path, workers, answer.reached, tokens[6])
    assert [r.position for r in again.span.records] == [7] and again.reached == DeltaListPosition(tokens[6], 7)


async def test_a_range_past_the_log_s_retention_is_read_from_the_list_never_aged_out(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a range the list holds is answered ``aged_out`` once the log's retention passed it: a consumer three
    months behind must read exactly as one a minute behind."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 6)]
    _write(tmp_path, _listed(log))
    log.age_out()
    (by_log,) = await delta_file_ranges(log, {_T: (tokens[0], tokens[4])})
    assert by_log.outcome == "aged_out"
    answer = await _at(log, tmp_path, workers, DeltaListPosition(tokens[0], 1), tokens[4])
    assert answer.span.outcome == "complete" and [r.token for r in answer.span.records] == tokens[1:]


async def test_what_the_list_has_not_reached_comes_from_the_log_numbered_on_and_the_list_agrees_later(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the records past the list's newest entry are dropped, numbered other than the writer later numbers
    them, or a tail the log no longer holds is answered ``aged_out`` (it is ``list_behind_log``)."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 4)]
    _write(tmp_path, _listed(log))
    tokens += [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(4, 6)]
    answer = await _at(log, tmp_path, workers, DeltaListPosition(tokens[0], 1), tokens[4])
    assert [(r.token, r.position) for r in answer.span.records] == [(t, k) for k, t in enumerate(tokens, 1)][1:]
    assert answer.reached == DeltaListPosition(tokens[4], 5)
    _write(tmp_path, _listed(log)[3:])
    assert [e[:2] for e in await asyncio.to_thread(_entries_on_disk, tmp_path)] == [
        (k, t) for k, t in enumerate(tokens, 1)
    ]
    later = log.commit(_T, f"{_T}/v1-a6.arrow")
    assert [r.position for r in (await _at(log, tmp_path, workers, answer.reached, later)).span.records] == [6]
    # the list stopped at 5 and the log aged past it before the writer listed 6: typed, not aged_out
    log.age_out()
    behind = await _at(log, tmp_path, workers, answer.reached, later)
    assert behind.span.outcome == "incomplete" and behind.span.reason == "list_behind_log" and behind.reached is None


async def test_a_range_the_list_cannot_give_is_a_typed_reason_and_a_wrong_position_a_typed_error(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a table with no list, a range before the list's start, a range into a gap or across incarnations is
    answered as anything but its own reason (never ``aged_out``), or a position the list disagrees with is read past
    (or, its token before every entry, answered other than ``before_list``: a list begun again under it)."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 5)]
    none = await _at(log, tmp_path, workers, DeltaListPosition(tokens[0], 0), tokens[3])
    assert (none.span.outcome, none.span.reason) == ("incomplete", "no_list")
    _write(tmp_path, [delta_list_entry(1, log.records[3]), delta_list_entry(2, log.records[4])], starts_after=tokens[1])
    before = await _at(log, tmp_path, workers, DeltaListPosition(tokens[0], 0), tokens[3])
    assert before.span.reason == "before_list"
    other = await _at(log, tmp_path, workers, DeltaListPosition(tokens[1], 0), "inc2:9")
    assert other.span.reason == "incarnation"
    with pytest.raises(DeltaListMismatchError):
        await _at(log, tmp_path, workers, DeltaListPosition(tokens[3], 1), f"{_INC}:9")
    # the list's start token at place 1: no entry at or before it, so a list begun again under the reader (dev replay
    # 17), answered as one before it at the first read
    begun = await _at(log, tmp_path, workers, DeltaListPosition(tokens[1], 1), tokens[3])
    assert (begun.span.outcome, begun.span.reason) == ("incomplete", "before_list")
    gap_after = tokens[3]
    later = [log.commit(_T, f"{_T}/v1-b{n}.arrow") for n in range(3)]
    _write(tmp_path, [delta_list_gap(3, gap_after, later[1]), delta_list_entry(4, log.records[7])])
    gap = await _at(log, tmp_path, workers, DeltaListPosition(tokens[3], 2), later[2])
    assert (gap.span.outcome, gap.span.reason) == ("incomplete", "list_gap")
    assert gap.span.first_missing == f"{_INC}:{int(gap_after.rpartition(':')[2]) + 1}"
    past = await _at(log, tmp_path, workers, DeltaListPosition(later[1], 3), later[2])
    assert [r.token for r in past.span.records] == [later[2]]


def _begun_again(root: Path) -> None:
    """a reset emptied the volume: the table's list is gone, and the writer begins it again."""
    for path in sorted((root / _T / "records" / _INC).iterdir()):
        path.unlink()


async def test_a_place_of_a_list_begun_again_is_refused_at_the_first_read_while_the_list_is_shorter_than_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Holds a reader's place against a list begun again under it (dev 2026-12-12: a reset began the lists again, the
    set's position 699672@4 was kept in NATS, and while the new list was shorter than 4 the read numbered the log's
    records on from 4 and the set wrote that back; it failed only once the list grew to 4, for ever). Flips if a read
    from a place the list cannot have answers anything but ``DeltaListMismatchError`` before the list reaches the place
    (an entry at or below the place past the reader's token; the writer's reach at or past the token with a place below
    the reader's), or anything but ``before_list`` where the list starts at or after the reader's token while the
    reader holds a place past 0 (dev replay 17: never a mismatch first)."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 6)]
    _write(tmp_path, _listed(log))
    stale = DeltaListPosition(tokens[3], 4)  # right in the old list: tokens[3] is its fourth record
    assert (await _at(log, tmp_path, workers, stale, tokens[4])).reached == DeltaListPosition(tokens[4], 5)

    # begun again after tokens[1] (the log's front then): tokens[2] is place 1, tokens[3] place 2
    _begun_again(tmp_path)
    _write(tmp_path, [delta_list_entry(1, log.records[3]), delta_list_entry(2, log.records[4])], starts_after=tokens[1])
    _reach(tmp_path, tokens[4], 2)  # the writer vouches every record through tokens[4]: none is at place 4
    with pytest.raises(DeltaListMismatchError, match="reach"):
        await _at(log, tmp_path, workers, stale, tokens[4])

    # no reach yet, and the list's third entry, at or below the reader's place, is past its token
    _begun_again(tmp_path)
    entries = [delta_list_entry(k, log.records[seq]) for k, seq in ((1, 3), (2, 4), (3, 5))]
    _write(tmp_path, entries, starts_after=tokens[1])
    with pytest.raises(DeltaListMismatchError, match="past the reader's"):
        await _at(log, tmp_path, workers, stale, tokens[4])

    # begun again at the reader's token: no place past 0 can be the reader's, and the list holds nothing at or before
    # it: answered as one before the list at this first read (dev replay 17), never a mismatch first
    _begun_again(tmp_path)
    _write(tmp_path, [], starts_after=tokens[3])
    begun = await _at(log, tmp_path, workers, stale, tokens[4])
    assert (begun.span.outcome, begun.span.reason) == ("incomplete", "before_list")


async def test_a_place_of_a_list_begun_again_after_the_reader_s_token_is_before_the_list_at_the_first_read(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Holds the first read of a place a cleared volume took away (cobalt dev replay 17, 2026-12-12: sets' positions
    kept in NATS at places 1, 41, 89, 107 and 204 of lists the clear removed; 210 cuts failed one move with
    ``DeltaListMismatchError``, an ERROR each, and only the next try, from the token placed again, answered
    ``before_list``). Flips if a reader whose token is before the start of a list begun again after it is answered
    anything but ``before_list`` at its first read, whatever place it carries (block 0's places and a place in block 1,
    the list longer and shorter than the place), or a reader at place 0 of that list anything else either."""
    log = _Log()
    old = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 211)]
    _write(tmp_path, _listed(log))
    for place in (1, 41, 107, 204):
        assert (await _at(log, tmp_path, workers, DeltaListPosition(old[place - 1], place), old[-1])).reached == (
            DeltaListPosition(old[-1], 210)
        )
    held = old[106]  # the kept position's token, as dev's 720687 was

    # the clear: the list begun again after the log's head then, past every kept token; its records from 1
    _begun_again(tmp_path)
    head = log.commit(_OTHER, f"{_OTHER}/v1-head.arrow")
    fresh = [log.commit(_T, f"{_T}/v2-a{n}.arrow") for n in range(1, 131)]
    _write(tmp_path, [delta_list_entry(k, log.records[_seq_of(t)]) for k, t in enumerate(fresh, 1)], starts_after=head)
    for place in (0, 1, 41, 107, 204):
        token = held if place else old[0]
        answer = await _at(log, tmp_path, workers, DeltaListPosition(token, place), fresh[-1])
        assert (answer.span.outcome, answer.span.reason) == ("incomplete", "before_list"), (place, answer.span)
        assert answer.reached is None, (place, answer.reached)

    # the list shorter than the kept place: block 0 alone, past the reader's token
    _begun_again(tmp_path)
    _write(tmp_path, [delta_list_entry(1, log.records[_seq_of(fresh[0])])], starts_after=head)
    for place in (41, 107):
        answer = await _at(log, tmp_path, workers, DeltaListPosition(held, place), fresh[0])
        assert answer.span.reason == "before_list", (place, answer.span)


async def test_a_place_of_a_list_begun_again_below_the_reader_s_token_reads_from_the_list_s_first_entry_a_reset(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Holds dev replay 17's own shape (cobalt dev 2026-12-12: the volume cleared under a set's kept position 720687 at
    107; the writer began the list again after the log's front, below that token, and its first entry was the table's
    cold-start reset, 721513 at place 1, every record between rolled up). Flips if a read from the kept place (block
    0's 1, 41 and 107, or block 1's 204) answers anything but the range from place 0, the reset first, at the list's
    numbers; or if the same list with a load first, no reset, is answered anything but ``before_list`` at that first
    read (the list holds nothing at or before the token: begun again under it; never a place guessed)."""
    log = _Log()
    front = log.commit(_OTHER, f"{_OTHER}/v1-front.arrow")
    old = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 211)]
    _write(tmp_path, _listed(log), starts_after=front)
    reset = log.add(_T, whole_table=True, reason=RESET_REASON, delta_file=f"{_T}/v2-reset.arrow")
    _taken_by_a_reset(log, _seq_of(front), _seq_of(reset))
    after = [log.commit(_T, f"{_T}/v2-a{n}.arrow") for n in range(1, 130)]
    _begun_again(tmp_path)
    fresh = [reset, *after]
    _write(tmp_path, [delta_list_entry(k, log.records[_seq_of(t)]) for k, t in enumerate(fresh, 1)], starts_after=front)
    for place in (1, 41, 107, 204):
        answer = await _at(log, tmp_path, workers, DeltaListPosition(old[place - 1], place), fresh[-1])
        assert answer.span.outcome == "complete", (place, answer.span)
        records = answer.span.records
        assert records[0].token == reset and records[0].reset and records[0].position == 1, (place, records[0])
        assert [r.position for r in records] == list(range(1, 131)), place
        assert answer.reached == DeltaListPosition(fresh[-1], 130), (place, answer.reached)

    # the same list begun again, its first entry a load and no reset: before the list, at the first read
    other = tmp_path / "other"
    other.mkdir()
    log = _Log()
    front = log.commit(_OTHER, f"{_OTHER}/v1-front.arrow")
    old = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 108)]
    _write(other, _listed(log), starts_after=front)
    load = log.commit(_T, f"{_T}/v2-load.arrow")
    _taken_by_a_reset(log, _seq_of(front), _seq_of(load))
    _begun_again(other)
    _write(other, [delta_list_entry(1, log.records[_seq_of(load)])], starts_after=front)
    begun = await _at(log, other, workers, DeltaListPosition(old[106], 107), load)
    assert (begun.span.outcome, begun.span.reason) == ("incomplete", "before_list"), begun.span


def _seq_of(token: str) -> int:
    return int(token.rpartition(":")[2])


async def _numbered_past_the_list(log: _Log, root: Path, workers: ProcessWorkers) -> DeltaListPosition:
    """dev replay 16's order up to the reset, by its numbers: the writer listed the table to place 248 and vouched its
    reach past it; the log then held 90 more records of the table the writer had not listed, and a reader numbered
    them on from the list (place 338 at the copy's quiet mark, another table's record). Its place, as it was kept."""
    listed = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 249)]
    _write(root, _listed(log))
    reach = log.commit(_OTHER, f"{_OTHER}/v1-r.arrow")
    _reach(root, reach, 248)
    for n in range(1, 91):
        log.commit(_T, f"{_T}/v1-b{n}.arrow")
    mark = log.commit(_OTHER, f"{_OTHER}/v1-m.arrow")
    numbered = await _at(log, root, workers, DeltaListPosition(listed[-1], 248), mark)
    kept: DeltaListPosition = numbered.reached
    assert kept == DeltaListPosition(mark, 338), "the reader numbered the log's tail on from the list"
    return kept


def _taken_by_a_reset(log: _Log, after: int, upto: int) -> None:
    """a reset's rollup: the table's records strictly between, taken out of the log before the writer listed them."""
    for seq in [seq for seq, record in log.records.items() if after < seq < upto and record.table == _T]:
        del log.records[seq]


def _listed_on(log: _Log, root: Path, place: int, tokens: Sequence[str]) -> int:
    """the writer lists ``tokens`` from ``place`` on and vouches its reach through the last; the next place."""
    _write(root, [delta_list_entry(place + n, log.records[_seq_of(token)]) for n, token in enumerate(tokens)])
    _reach(root, tokens[-1], place + len(tokens) - 1)
    return place + len(tokens)


async def test_a_place_a_reset_rolled_up_before_the_list_reached_it_reads_from_the_reset_whatever_the_list_s_length(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Holds a reader's place that a reset took away (cobalt dev replay 16, 2026-12-12: 48 cuts of two sets stood at
    712148, place 338 of ``lsf_projections``, numbered on from the list's 248; the reset at 713413 rolled those records
    up before the writer listed them, the list went on with the reset at 249, and every try failed
    ``DeltaListMismatchError``: first on the reach 713438 at 249, then, the list past 256, on the entry there; the cuts
    were held back for good, their readers served the files from before the reset). Flips if a read from that place
    answers anything but the range from the list's own place of the reader's token, the reset first, at the list's
    numbers: while the list ends at the reset (below the reader's place), once it passes a block below the place, and
    once it passes the place; or if the reader, standing where that range leaves it, does not read on in the list as
    any reader does; or if a list whose first entry past the token is not a reset reads anything but the refusal."""
    log = _Log()
    stale = await _numbered_past_the_list(log, tmp_path, workers)
    mine = _seq_of(stale.token)
    reset = log.add(_T, whole_table=True, reason=RESET_REASON, delta_file=f"{_T}/v2-reset.arrow")
    _taken_by_a_reset(log, mine - 91, mine)  # the 90 records the reader numbered, gone before the writer listed them
    place = _listed_on(log, tmp_path, 249, [reset])

    def from_the_reset(answer: Any, upto: str, last: int) -> None:
        assert answer.span.outcome == "complete", answer.span
        records = answer.span.records
        assert records[0].token == reset and records[0].reset and records[0].position == 249, records[0]
        assert [r.position for r in records] == list(range(249, last + 1))
        assert all(_seq_of(r.token) > mine for r in records), "a record at or before the reader's token was answered"
        assert answer.reached == DeltaListPosition(upto, last)

    # the first try after the reset: the list ends at the reset, at 249, below the reader's 338
    from_the_reset(await _at(log, tmp_path, workers, stale, reset), reset, 249)

    # the list passes 256 (its third block), still below 338: the entry at 256 is past the reader's token
    grown = [log.commit(_T, f"{_T}/v2-c{n}.arrow") for n in range(1, 8)]
    place = _listed_on(log, tmp_path, place, grown)
    assert place == 257
    from_the_reset(await _at(log, tmp_path, workers, stale, grown[-1]), grown[-1], 256)

    # and past the reader's 338
    grown = [log.commit(_T, f"{_T}/v2-d{n}.arrow") for n in range(1, 91)]
    place = _listed_on(log, tmp_path, place, grown)
    assert place == 347
    taken = await _at(log, tmp_path, workers, stale, grown[-1])
    from_the_reset(taken, grown[-1], 346)

    # standing where the range left it, the reader is on the list: it reads on as any reader does
    later = log.commit(_T, f"{_T}/v2-e.arrow")
    _listed_on(log, tmp_path, place, [later])
    on = await _at(log, tmp_path, workers, taken.reached, later)
    assert [(r.token, r.position) for r in on.span.records] == [(later, 347)]
    assert on.reached == DeltaListPosition(later, 347)

    # the same place, but the first entry past the reader's token is no reset: refused, as before
    other = tmp_path / "other"
    other.mkdir()
    log = _Log()
    stale = await _numbered_past_the_list(log, other, workers)
    load = log.commit(_T, f"{_T}/v2-load.arrow")
    _taken_by_a_reset(log, _seq_of(stale.token) - 91, _seq_of(stale.token))
    _listed_on(log, other, 249, [load])
    with pytest.raises(DeltaListMismatchError, match="reach"):
        await _at(log, other, workers, stale, load)


# --- the list alone, to where it vouches (an aged-out copy's catch-up, owner's ruling 2026-12-04) --------------------


def _reach(root: Path, token: str, position: int, table: str = _T) -> None:
    """the writer's recorded reach, as its list round writes it (``reached.json``)."""
    path = root / table / "records" / _INC / "reached.json"
    path.write_text(json.dumps({"format": 1, "reached": token, "position": position}))


async def test_the_list_alone_answers_every_record_after_a_position_to_where_it_vouches_and_never_reads_the_log(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the list-only read (``delta_list_listed``) walks the log, leaves out or reorders a record after the
    reader's position, or stands the reader anywhere but the list's newest entry, or the writer's recorded reach past
    it once its position is one the read saw."""
    log = _Log()
    tokens = []
    for n in range(1, 6):
        tokens.append(log.commit(_T, f"{_T}/v1-a{n}.arrow"))
        log.commit(_OTHER, f"{_OTHER}/v1-b{n}.arrow")
    _write(tmp_path, _listed(log))
    log.age_out()
    answer = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[1], 2), workers=workers)
    assert answer.span.outcome == "complete"
    assert [(r.token, r.position, r.file) for r in answer.span.records] == [
        (tokens[n], n + 1, f"{_T}/v1-a{n + 1}.arrow") for n in range(2, 5)
    ]
    assert answer.reached == DeltaListPosition(tokens[4], 5)
    assert answer.blocks_read == 1
    _reach(tmp_path, f"{_INC}:{log.seq}", 5)
    vouched = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[1], 2), workers=workers)
    assert vouched.reached == DeltaListPosition(f"{_INC}:{log.seq}", 5)
    nothing_past = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[4], 5), workers=workers)
    assert nothing_past.span.records == () and nothing_past.reached == DeltaListPosition(f"{_INC}:{log.seq}", 5)
    _reach(tmp_path, f"{_INC}:{log.seq + 5}", 9)  # names entries this read cannot see: not trusted
    unseen = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[1], 2), workers=workers)
    assert unseen.reached == DeltaListPosition(tokens[4], 5)
    assert log.walks == 0, "the list-only read walked the log"


async def test_the_list_alone_answers_its_own_typed_reasons_never_a_partial_range(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the list-only read answers a table with no list, a position before the list's start, or a range into a
    gap as complete or as anything but its own reason, or reads past a position the list disagrees with (a position
    past 0 whose token is before every entry is a list begun again under it: ``before_list``)."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 5)]
    none = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[0], 0), workers=workers)
    assert (none.span.outcome, none.span.reason, none.reached) == ("incomplete", "no_list", None)
    _write(tmp_path, [delta_list_entry(1, log.records[3]), delta_list_entry(2, log.records[4])], starts_after=tokens[1])
    before = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[0], 0), workers=workers)
    assert (before.span.outcome, before.span.reason) == ("incomplete", "before_list")
    # the list's start token at place 1: begun again under the reader (dev replay 17), before the list at once
    begun = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[1], 1), workers=workers)
    assert (begun.span.outcome, begun.span.reason, begun.reached) == ("incomplete", "before_list", None)
    later = [log.commit(_T, f"{_T}/v1-b{n}.arrow") for n in range(3)]
    _write(tmp_path, [delta_list_gap(3, tokens[3], later[1]), delta_list_entry(4, log.records[7])])
    gap = await delta_list_listed(tmp_path, _T, DeltaListPosition(tokens[3], 2), workers=workers)
    assert (gap.span.outcome, gap.span.reason, gap.reached) == ("incomplete", "list_gap", None)
    past = await delta_list_listed(tmp_path, _T, DeltaListPosition(later[1], 3), workers=workers)
    assert [r.token for r in past.span.records] == [later[2]]


# --- across a restore of the log -------------------------------------------------------------------------------------

#: the incarnation NATS put back after it lost ``_INC``
_NEW = "inc2"


class _RestoredLog(_Log):
    """the epoch log after NATS lost ``_INC``: a new incarnation, its records appended under it; ``label`` is the
    restore's label once it lands (``continues`` answers it), ``restoring`` the lost log while it is being restored.
    Counts its state reads (``states``): ``continues`` is one."""

    def __init__(self, *, label: tuple[str, int | None] | None = None, restoring: str | None = None) -> None:
        super().__init__()
        self.label = label
        self.restoring = restoring
        self.states = 0

    def add(self, table: str, **fields: Any) -> str:
        self.seq += 1
        token = f"{_NEW}:{self.seq}"
        self.records[self.seq] = EpochChange(table=table, token=token, **fields)
        return token

    async def continues(self, incarnation: str) -> tuple[str, int | None] | LogRestoring | None:
        self.states += 1
        if incarnation != _NEW:
            return None
        if self.label is None:
            return None if self.restoring is None else LogRestoring(lost=self.restoring)
        return self.label

    async def quiet_after(self, table_name: str, mark: str) -> EpochQuiet:
        return EpochQuiet(through=None)


def _restored(log: _RestoredLog, count: int) -> list[str]:
    """``count`` restored records of the table, each naming its owed keys file, another table's between them."""
    tokens = []
    for n in range(count):
        log.seq += 1
        tokens.append(f"{_NEW}:{log.seq}")
        body = epoch_change_body(
            _T, [ChangedRow(ids=["TX", str(n)])], owed_delta_file=owed_delta_file_name(_T), owed_kind="keys"
        )
        log.records[log.seq] = read_epoch_change_body(body, _T, tokens[-1])
        log.commit(_OTHER, f"{_OTHER}/v1-r{n}.arrow")
    return tokens


def _write_new(root: Path, log: _Log, starts_after: str = f"{_NEW}:0") -> None:
    as_the_pool(append_delta_list_job, str(root), _T, _NEW, starts_after, tuple(_listed(log)))


async def test_a_reader_of_a_lost_log_is_carried_onto_the_restored_list_once_its_label_vouches_for_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a reader at ``lost:seq`` with seq at or past the restore's ``covered_from`` is answered anything but
    every record of the restored log from its start, numbered by the new list from 1 and standing at its copy position
    after (study of unknown keys 2026-12-02, cause 5: it was ``incarnation``, a whole reload); or if a mark older than
    ``covered_from``, another log's restore, or a label vouching for none is carried over (an epoch it missed may be one
    no restored record names: ``incarnation``, final); or a restored log whose list the writer has not started is
    anything but read from the log by key; or a list started past the log's start is read as if it held every record."""
    log = _RestoredLog(label=(_INC, 40))
    tokens = _restored(log, 5)
    _write_new(tmp_path, log)
    carried = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:40", 17), tokens[-1])
    assert carried.span.outcome == "complete", carried.span
    assert [(r.token, r.position, r.owed) for r in carried.span.records] == [
        (t, k, "keys") for k, t in enumerate(tokens, 1)
    ]
    assert carried.reached == DeltaListPosition(tokens[-1], 5)
    assert log.walks == 0 and log.states == 1, "one read of the log's state, the rest from the new list"
    assert delta_range_keys(carried.span, {}).why == OWED_WAIT, "the restored records' owed files are waited on"

    older = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:39", 16), tokens[-1])
    assert (older.span.outcome, older.span.reason, older.reached) == ("incomplete", "incarnation", None)
    for label in ((f"{_INC}x", 0), (_INC, None)):
        log.label = label
        other = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:40", 17), tokens[-1])
        assert (other.span.outcome, other.span.reason) == ("incomplete", "incarnation"), label

    log.label = (_INC, 40)
    unstarted = tmp_path / "unstarted"
    from_log = await _at(log, unstarted, workers, DeltaListPosition(f"{_INC}:41", 3), tokens[-1])
    assert [(r.token, r.position) for r in from_log.span.records] == [(t, k) for k, t in enumerate(tokens, 1)]
    assert from_log.reached == DeltaListPosition(tokens[-1], 5) and log.walks == 1

    late = tmp_path / "late"
    as_the_pool(append_delta_list_job, str(late), _T, _NEW, tokens[1], ())
    started_late = await _at(log, late, workers, DeltaListPosition(f"{_INC}:41", 3), tokens[-1])
    assert (started_late.span.outcome, started_late.span.reason) == ("incomplete", "before_list")


async def test_a_reader_of_a_log_still_being_restored_waits_never_unknown(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a range from ``lost:seq`` into a log still being restored from ``lost`` (declared, its label not landed)
    is answered unknown: it is a typed wait (``log_restoring``), and :func:`delta_range_keys` says wait, so no reader
    reloads; or if a restore of another log is waited on (it will never carry this reader: ``incarnation``); or the same
    read does not carry the reader over once the label lands."""
    log = _RestoredLog(restoring=_INC)
    tokens = _restored(log, 3)
    _write_new(tmp_path, log)
    waiting = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:40", 17), tokens[-1])
    assert (waiting.span.outcome, waiting.span.reason, waiting.reached) == ("incomplete", LOG_RESTORING, None)
    assert waiting.blocks_read == 0 and log.walks == 0, "nothing read but the log's state"
    keys = delta_range_keys(waiting.span, {})
    assert (keys.outcome, keys.why) == ("wait", "log_restoring")

    log.restoring = f"{_INC}x"
    other = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:40", 17), tokens[-1])
    assert other.span.reason == "incarnation" and delta_range_keys(other.span, {}).outcome == "unknown"

    log.restoring, log.label = None, (_INC, 40)
    landed = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:40", 17), tokens[-1])
    assert landed.span.outcome == "complete" and landed.reached == DeltaListPosition(tokens[-1], 3)


async def test_a_carried_reader_reads_the_restored_change_alone_whatever_the_lost_log_held(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if carrying a reader over a restore reads anything of the lost log's list, or more than the restored
    change: a reader at position 1,000,000 of the lost log, five records restored, reads exactly those five records,
    one block of the new list (or one walk of the log by key before it is written) and one read of the log's state.
    The lost list's blocks are unreadable on disk, so any open of one fails the read. Counted, never timed."""
    lost_position, changed = 1_000_000, 5
    lost_dir = tmp_path / _T / "records" / _INC
    lost_dir.mkdir(parents=True)
    for block in (0, lost_position // _BLOCK, lost_position // _BLOCK + 1):
        (lost_dir / f"{block}.json").write_bytes(b"not a block: opened only by a read of the lost list")
    log = _RestoredLog(label=(_INC, 2 * lost_position))
    tokens = _restored(log, changed)
    reader = DeltaListPosition(f"{_INC}:{2 * lost_position}", lost_position)

    by_log = await _at(log, tmp_path, workers, reader, tokens[-1])
    assert len(by_log.span.records) == changed, "rows read equal rows changed"
    assert (log.walks, log.states) == (1, 1), "the new list not written yet: one walk of the log by key"

    _write_new(tmp_path, log)
    by_list = await _at(log, tmp_path, workers, reader, tokens[-1])
    assert len(by_list.span.records) == changed, "rows read equal rows changed"
    assert by_list.blocks_read == math.ceil(changed / _BLOCK), by_list.blocks_read
    assert (log.walks, log.states) == (1, 2), "the list held it: no walk"
    assert isinstance(log, EpochLogExtent)


async def test_superseded_and_confirmed_are_derived_as_the_log_s_read_derives_them(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if an entry's flags are anything but its record's final facts: a load's intent written in one round and
    the record that supersedes it in a later one must read, over any range, exactly as the log's own range read
    answers it (superseded only with the later record in range; else unconfirmed, a wait)."""
    log = _Log()
    prefixes = [{"state": "TX"}]
    start = log.commit(_T, f"{_T}/v1-a.arrow")
    load = f"{_T}/v2-load.arrow"
    intent = log.add(
        _T, whole_table=True, prefixes=prefixes, delta_file=load, delta_file_unconfirmed=True, unconfirmed_writer="w"
    )
    _write(tmp_path, _listed(log))
    confirmed = log.add(_T, whole_table=True, prefixes=prefixes, delta_file=load)
    _write(tmp_path, _listed(log)[2:])
    for upto in (intent, confirmed):
        (by_log,) = await delta_file_ranges(log, {_T: (start, upto)})
        by_list = (await _at(log, tmp_path, workers, DeltaListPosition(start, 1), upto)).span
        assert [(r.token, r.file, r.confirmed, r.superseded, r.whole_table, r.reset) for r in by_list.records] == [
            (r.token, r.file, r.confirmed, r.superseded, r.whole_table, r.reset) for r in by_log.records
        ]
        assert delta_range_keys(by_list, {}) == delta_range_keys(by_log, {})
    assert delta_range_keys(by_list, {}).outcome == "unknown"  # superseded, then the confirmed load's file is unread


# --- cost ------------------------------------------------------------------------------------------------------------


_HISTORY = 100_000


@pytest.fixture
def _history(tmp_path: Path) -> tuple[tuple[Any, ...], int]:
    """a list of 100,000 entries on disk, written by the job the writer's fold runs, and the blocks it took.

    Built here, synchronously, never through ``workers.run`` inside the test: that call checks its argument is plain
    data on the event loop, and 100,000 twelve-field tuples took 0.26 s of loop CPU there against the 0.25 s stall
    limit, so the test failed whenever the host was busy. The same job writes the same blocks either way."""
    entries = [
        (
            k,
            f"{_INC}:{2 * k}",
            f"{_T}/v{k}-{'a' * 32}.arrow",
            False,
            False,
            False,
            False,
            False,
            False,
            10**15,
            None,
            None,
        )
        for k in range(1, _HISTORY + 1)
    ]
    files, _ = _write(tmp_path, entries)
    return entries[0], files


async def test_adding_a_record_writes_one_bounded_block_and_a_range_opens_ceil_r_over_128_plus_one_whatever_the_history(
    tmp_path: Path, workers: ProcessWorkers, _history: tuple[tuple[Any, ...], int]
) -> None:
    """Flips if adding one record to a list of 100,000 writes more than one block or a block larger than 128 entries
    could make, or a read of R records opens more than ceil(R / 128) + 1 blocks: the cost of a commit and of a read
    must not grow with the table's history. Counted, never timed."""
    from_list = _HISTORY
    first, files = _history
    assert files == math.ceil((from_list + 1) / _BLOCK)
    one = (from_list + 1, f"{_INC}:{2 * from_list + 2}", f"{_T}/v1-{'b' * 32}.arrow", *first[3:])
    files, size = await workers.run(append_delta_list_job, str(tmp_path), _T, _INC, f"{_INC}:0", (one,))
    per_entry = len(
        json.dumps(
            dict(
                zip(
                    (
                        "k",
                        "token",
                        "file",
                        "unconfirmed",
                        "intent",
                        "whole_table",
                        "reset",
                        "keys_unknown",
                        "cleanup",
                        "s_min",
                        "s_max",
                        "gap_after",
                    ),
                    one,
                    strict=True,
                )
            )
        )
    )
    assert files == 1 and size <= _BLOCK * (per_entry + 8) + 64, (files, size)
    head = await workers.run(delta_list_head_job, str(tmp_path), _T, _INC)
    assert head is not None and tuple(head[:2]) == (from_list + 1, one[1])
    log = _Log()  # never read: the list holds every range asked
    for start in (1, 50_000, 99_000):
        for count in (0, 1, 127, 128, 129, 1_000):
            upto = f"{_INC}:{2 * (start + count)}"
            answer = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:{2 * start}", start), upto)
            assert answer.span.outcome == "complete" and len(answer.span.records) == count
            assert answer.reached == DeltaListPosition(upto, start + count)
            assert answer.blocks_read <= math.ceil(count / _BLOCK) + 1, (start, count, answer.blocks_read)
    assert log.walks == 0


async def test_adopting_a_position_says_the_blocks_it_opened_one_and_a_halving_whatever_the_history(
    tmp_path: Path, workers: ProcessWorkers, _history: tuple[tuple[Any, ...], int]
) -> None:
    """Flips if adopting a token-only position over a list of 100,000 records does not say how many list blocks it
    opened, or opens more than the newest block and a halving over the blocks: ``1 + ceil(log2(blocks)) + 1``. A token
    past the list's newest entry opens the newest block alone; no list, the one block tried. Counted, never timed."""
    _, files = _history
    log = _Log()
    bound = 1 + math.ceil(math.log2(files)) + 1
    for k in (1, 127, 128, 50_000, _HISTORY):
        at = await delta_list_position(log, tmp_path, _T, f"{_INC}:{2 * k}", workers=workers)
        assert at.position == DeltaListPosition(f"{_INC}:{2 * k}", k)
        assert 2 <= at.blocks_read <= bound, (k, at.blocks_read, bound)
    assert log.walks == 0
    none = await delta_list_position(log, tmp_path / "none", _T, f"{_INC}:1", workers=workers)
    assert (none.reason, none.blocks_read) == ("no_list", 1)


class _TailNotYet(_Log):
    """the log's tail past the list, its record at ``missing`` not in the log yet (``record_missing``, the walk's
    passing reason) until ``landed``."""

    def __init__(self, missing: int) -> None:
        super().__init__()
        self.missing = missing
        self.landed = False

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks += 1
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        if not self.landed and low < self.missing <= high:
            return EpochWalk(changes=(), complete=False, first_missing=f"{_INC}:{self.missing}")
        found = tuple(
            record for seq, record in sorted(self.records.items()) if low < seq <= high and record.table == table_name
        )
        return EpochWalk(changes=found, complete=True)


async def test_a_range_stopped_by_a_wait_carries_what_it_listed_so_each_block_is_opened_once(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a range cut short by a passing reason drops the entries it listed before the stop: the caller then
    reads the same blocks again to take the keys before the stop, so a wait opens the list's blocks twice. Night size: a
    list of 1,000,000 records, a reader 4 records behind its newest, its copy one record further, that record not in
    the log yet. The wait's answer holds the 4 records, complete, and where the reader stands after them; the pass after
    the record lands reads on from there and reads that record alone. Blocks opened across the wait and the following
    pass are the blocks each read's range spans, never a block read twice for one range. Only the blocks a read by
    position can reach are on disk (1,000,000 records' list is 7,813 blocks): any other open is an absent block,
    counted. Counted, never timed."""
    newest, behind = 1_000_000, 4
    first_block = (newest - _BLOCK) // _BLOCK
    entries = [
        (k, f"{_INC}:{2 * k}", f"{_T}/v{k}.arrow", False, False, False, False, False, False, 10**15, None, None)
        for k in range(first_block * _BLOCK, newest + 1)
    ]
    _write(tmp_path, entries)
    log = _TailNotYet(missing=2 * newest + 2)
    log.seq = 2 * newest + 2
    log.records[2 * newest + 2] = EpochChange(
        table=_T, token=f"{_INC}:{2 * newest + 2}", rows=[ChangedRow(ids=["TX", "1"])], delta_file=f"{_T}/vlast.arrow"
    )
    start = DeltaListPosition(f"{_INC}:{2 * (newest - behind)}", newest - behind)
    upto = f"{_INC}:{2 * newest + 2}"
    spans = {(k + 1) // _BLOCK for k in range(start.position, newest)}  # the blocks holding the listed part

    waiting = await _at(log, tmp_path, workers, start, upto)
    assert (waiting.span.outcome, waiting.span.reason, waiting.reached) == ("incomplete", "record_missing", None)
    held = waiting.held
    assert held is not None, "the wait carries the records it listed before the stop"
    assert held.span.outcome == "complete" and held.span.upto == f"{_INC}:{2 * newest + 1}"
    assert [r.position for r in held.span.records] == list(range(newest - behind + 1, newest + 1))
    assert held.reached == DeltaListPosition(f"{_INC}:{2 * newest + 1}", newest)
    assert waiting.blocks_read == len(spans), "the listed part's blocks, once, not again to take its keys"

    log.landed = True
    following = await _at(log, tmp_path, workers, held.reached, upto)
    assert following.span.outcome == "complete" and following.held is None
    assert [(r.position, r.token) for r in following.span.records] == [(newest + 1, upto)], "rows read = rows changed"
    assert following.reached == DeltaListPosition(upto, newest + 1)
    assert following.blocks_read == 1, "the one block holding the reader's next place"
    assert waiting.blocks_read + following.blocks_read == len(spans) + 1


# --- what the reads cost ---------------------------------------------------------------------------------------------


def _measured(costs: Sequence[JobCost | None]) -> None:
    """costs worker jobs that did work report: CPU above zero, memory measured with bytes, or said not measured with
    none (never 0 bytes for "not measured")."""
    for cost in costs:
        assert cost is not None
        assert cost.cpu_seconds > 0 and cost.wall_seconds > 0, cost
        if cost.memory is MemoryMeasure.NOT_MEASURED:
            assert cost.start_bytes is None and cost.peak_bytes is None, cost
        else:
            assert cost.peak_bytes is not None and cost.peak_bytes > 0 and cost.added_bytes is not None, cost


async def test_each_list_read_answers_one_cost_per_worker_job_and_a_refused_read_carries_it_on_its_error(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a read by position or an adoption does not carry one cost per worker job it ran, each measured in the
    worker (CPU above zero, memory measured or said not measured, never 0 bytes), so a consumer cannot account for its
    list reads: a range read from the list one job, a range answered without the list none, a range cut short by a
    wait one (its part already read none: counted once); an adoption by halving three (the newest block, the floor,
    the halving), one with no list two, one past the list one. Flips too if the cost changes the answer's equality, or
    a read the list refuses loses its job's cost (``job_cost``)."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 300)]
    _write(tmp_path, _listed(log))

    read, other, nothing = await delta_file_ranges_at(
        log,
        tmp_path,
        {
            _T: (DeltaListPosition(tokens[0], 1), tokens[-1]),
            _OTHER: (DeltaListPosition(tokens[0], 0), tokens[-1]),
            "quiet": (DeltaListPosition(tokens[5], 0), tokens[5]),
        },
        workers=workers,
    )
    assert read.span.outcome == "complete" and len(read.costs) == 1
    assert other.span.reason == "no_list" and len(other.costs) == 1
    assert nothing.span.outcome == "complete" and nothing.costs == (), "no job ran: no cost"
    _measured([*read.costs, *other.costs])
    again = await _at(log, tmp_path, workers, DeltaListPosition(tokens[0], 1), tokens[-1])
    assert again == read, "the cost is not part of the answer"

    halved = await delta_list_position(log, tmp_path, _T, tokens[150], workers=workers)
    assert halved.position == DeltaListPosition(tokens[150], 151) and len(halved.costs) == 3
    no_list = await delta_list_position(log, tmp_path / "none", _T, tokens[0], workers=workers)
    assert no_list.reason == "no_list" and len(no_list.costs) == 2
    past = log.commit(_T, None)
    counted = await delta_list_position(log, tmp_path, _T, past, workers=workers)
    assert counted.position == DeltaListPosition(past, 300) and len(counted.costs) == 1
    _measured([*halved.costs, *no_list.costs, *counted.costs])

    tail = _TailNotYet(missing=log.seq + 1)
    tail.records, tail.seq = dict(log.records), log.seq + 1
    tail.records[tail.seq] = EpochChange(
        table=_T, token=f"{_INC}:{tail.seq}", rows=[ChangedRow(ids=["TX", "1"])], delta_file=f"{_T}/vlast.arrow"
    )
    waiting = await _at(tail, tmp_path, workers, DeltaListPosition(tokens[-3], 297), f"{_INC}:{tail.seq}")
    assert waiting.span.reason == "record_missing" and waiting.held is not None
    assert len(waiting.costs) == 1 and waiting.held.costs == (), "its part already read is counted once, on it"
    _measured(waiting.costs)

    with pytest.raises(DeltaListMismatchError) as refused:
        await _at(log, tmp_path, workers, DeltaListPosition(tokens[3], 1), tokens[-1])
    _measured([job_cost(refused.value)])


class _Unreadable(_Log):
    """a log whose walk fails: the broker cannot be read."""

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        raise GenerationUnavailableError("the log cannot be read")


def _crossed(error: BaseException) -> BaseException:
    """``error`` as it reaches another process: pickled and rebuilt."""
    rebuilt = pickle.loads(pickle.dumps(error))
    assert type(rebuilt) is type(error) and str(rebuilt) == str(error)
    return rebuilt


async def test_a_list_read_that_fails_part_way_carries_every_job_s_cost_on_its_error(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a list read that ran several worker jobs and then raised loses the jobs that had finished: its error
    carries every job's cost it ran (``job_costs``), the raising job's last for an adoption (the order run) and in the
    tables' order for a read over several tables, each measured in the worker; whether a job raised (``job_cost`` is
    then that job's) or the log did after the jobs ran (``job_cost`` None: no job raised it). Flips too if the costs
    do not cross a process with the error."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 300)]
    _write(tmp_path, _listed(log))

    # an adoption by halving whose halving job finds a block out of place, after the newest block and the floor
    torn = tmp_path / "torn"
    _write(torn, _listed(log))
    delta_list_block_path(torn, _T, _INC, 1).write_text(json.dumps({"format": 1, "block": 7, "entries": []}))
    with pytest.raises(DeltaListMismatchError, match="not block 1") as halving:
        await delta_list_position(log, torn, _T, tokens[150], workers=workers)
    costs = job_costs(halving.value)
    assert len(costs) == 3 and costs[-1] is job_cost(halving.value), costs
    _measured(costs)
    assert job_costs(_crossed(halving.value)) == costs

    # an adoption past the list whose walk of the log fails after the newest block's job ran
    unreadable = _Unreadable()
    unreadable.records, unreadable.seq = dict(log.records), log.seq
    past = unreadable.commit(_T, None)
    with pytest.raises(GenerationUnavailableError) as walked:
        await delta_list_position(unreadable, tmp_path, _T, past, workers=workers)
    assert job_cost(walked.value) is None, "no job raised it"
    assert len(job_costs(walked.value)) == 1
    _measured(job_costs(walked.value))

    # a read over two tables: the first refused by its job, the second read to its end; then one whose log walk fails
    with pytest.raises(DeltaListMismatchError) as refused:
        await delta_file_ranges_at(
            log,
            tmp_path,
            {_T: (DeltaListPosition(tokens[3], 1), tokens[-1]), _OTHER: (DeltaListPosition(tokens[0], 0), tokens[-1])},
            workers=workers,
        )
    costs = job_costs(refused.value)
    assert len(costs) == 2 and costs[0] is job_cost(refused.value), costs
    _measured(costs)
    assert job_costs(_crossed(refused.value)) == costs
    with pytest.raises(GenerationUnavailableError) as stopped:
        await delta_file_ranges_at(
            unreadable,
            tmp_path,
            {_T: (DeltaListPosition(tokens[0], 1), past), _OTHER: (DeltaListPosition(tokens[0], 0), past)},
            workers=workers,
        )
    assert job_cost(stopped.value) is None, "no job raised it"
    assert len(job_costs(stopped.value)) == 2
    _measured(job_costs(stopped.value))


# --- adopting a position ---------------------------------------------------------------------------------------------


async def test_a_token_only_position_is_adopted_from_the_list_by_name_or_counted_from_the_log_past_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a consumer's token is given any position but the count of the table's records at or before it: deep in
    a long list past the log's retention, at a quiet mark between records, or past the list's newest entry (counted
    from the log); or if a token before the list, in a gap, or with no list is given a position at all."""
    log = _Log()
    assert (await delta_list_position(log, tmp_path, _T, f"{_INC}:1", workers=workers)).reason == "no_list"
    tokens = []
    for n in range(1, 400):
        tokens.append(log.commit(_T, f"{_T}/v1-a{n}.arrow"))
        log.commit(_OTHER, None)
    _write(tmp_path, _listed(log))
    log.first = int(tokens[-1].rpartition(":")[2]) + 1  # retention took every record of ours the list holds
    for index in (0, 126, 127, 128, 300, 398):
        at = await delta_list_position(log, tmp_path, _T, tokens[index], workers=workers)
        assert at.position == DeltaListPosition(tokens[index], index + 1)
        quiet = f"{_INC}:{int(tokens[index].rpartition(':')[2]) + 1}"
        assert (await delta_list_position(log, tmp_path, _T, quiet, workers=workers)).position == DeltaListPosition(
            quiet, index + 1
        )
    newer = [log.commit(_T, f"{_T}/v1-c{n}.arrow") for n in range(3)]
    at = await delta_list_position(log, tmp_path, _T, newer[1], workers=workers)
    assert at.position == DeltaListPosition(newer[1], 401)
    gapped = tmp_path / "gapped"
    _write(gapped, [delta_list_entry(1, log.records[1]), delta_list_gap(2, tokens[0], tokens[5])], starts_after="inc:0")
    assert (await delta_list_position(log, gapped, _T, tokens[2], workers=workers)).reason == "list_gap"
    late = tmp_path / "late"
    _write(late, [delta_list_entry(1, log.records[11])], starts_after=tokens[4])
    assert (await delta_list_position(log, late, _T, tokens[1], workers=workers)).reason == "before_list"


async def test_a_list_its_writer_has_not_begun_is_a_wait_and_a_table_no_writer_lists_is_no_list(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a token-only cut of a table whose writer keeps lists, under an incarnation whose list the writer has not
    begun yet (its first round not run), is answered ``no_list`` (final: the keys unknown, a reload cause) rather than
    its own wait (``list_not_started``, which ``delta_range_keys`` answers ``wait``); or a table no writer has ever
    listed (no list of any incarnation, its delta files alone on the volume) is answered anything but ``no_list``; or
    the same read does not give the range once the writer begins the list. Told apart by name: the table's list
    directory, which the writer makes at its first block and never removes."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/v1-a{n}.arrow") for n in range(1, 5)]
    cut = DeltaListPosition(tokens[0], 1)

    (tmp_path / _T).mkdir()  # the table's delta files are on the volume; no writer has ever listed it
    never = await _at(log, tmp_path, workers, cut, tokens[3])
    assert (never.span.outcome, never.span.reason) == ("incomplete", "no_list")
    assert delta_range_keys(never.span, {}).outcome == "unknown"
    assert (await delta_list_position(log, tmp_path, _T, tokens[0], workers=workers)).reason == "no_list"

    # the writer lists it: a former log's list
    as_the_pool(append_delta_list_job, str(tmp_path), _T, "before", "before:0", ())
    waiting = await _at(log, tmp_path, workers, cut, tokens[3])
    assert (waiting.span.outcome, waiting.span.reason, waiting.reached) == ("incomplete", LIST_NOT_STARTED, None)
    keys = delta_range_keys(waiting.span, {})
    assert (keys.outcome, keys.why) == ("wait", LIST_NOT_STARTED)
    adopt = await delta_list_position(log, tmp_path, _T, tokens[0], workers=workers)
    assert (adopt.position, adopt.reason, adopt.blocks_read) == (None, LIST_NOT_STARTED, 1)

    _write(tmp_path, [])  # the writer's first round under this log: the list starts at the log's front
    begun = await _at(log, tmp_path, workers, cut, tokens[3])
    assert begun.span.outcome == "complete" and [r.token for r in begun.span.records] == tokens[1:]
    adopted = await delta_list_position(log, tmp_path, _T, tokens[0], workers=workers)
    assert adopted.position == DeltaListPosition(tokens[0], 1)


# --- the writer ------------------------------------------------------------------------------------------------------


def _schema() -> TableSchema:
    return TableSchema(
        name=_T,
        primary_key=("state", "geo_id"),
        columns=[
            Column("state", STRING_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _save(root: Path, name: str, version: int = 5) -> str:
    """a commit's delta file, saved before its commit."""
    schema = _schema()
    delta = TableDelta(
        name=_T, types=rail_arrow_types(schema.columns), key=tuple(schema.pk_columns), scope_column="state"
    )
    delta.rows([{"state": "TX", "geo_id": 1, "votes": 3}], ["votes"])
    return write_delta_file(root, delta, versioned_write_id(version, name))


class _NoL3:
    """L3 the writer never reads: its full holds the table."""

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"the list's writer read L3: {sql}")


async def _started(root: Path, log: _Log, workers: ProcessWorkers, version: int = 5) -> DeltaFolds:
    folds = DeltaFolds(root, [FoldedTable.of(_schema(), scope=_SCOPE)], retention="keep", workers=workers)
    await folds.start(_NoL3(), log, changes=log, version=version)
    await folds.wait()
    return folds


async def _told(folds: DeltaFolds, log: _Log, file: str) -> str:
    token = log.commit(_T, file)
    folds.committed({_T: file}, {_T: token}, version=5, in_flight_from=None)
    await folds.wait()
    return token


async def test_the_writer_lists_every_record_of_the_table_in_log_order_numbered_by_the_list(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the fold's round leaves out a record of the table (a commit split over two records, a record another
    writer appended that the fold was never told of), names another table's, or numbers them other than 1, 2, 3 ... in
    log order."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Log()
    folds = await _started(tmp_path, log, workers)
    assert await asyncio.to_thread(_entries_on_disk, tmp_path) == [] and as_the_pool(
        delta_list_head_job, str(tmp_path), _T, _INC
    ) == (
        0,
        f"{_INC}:0",
        f"{_INC}:0",
        0,
    )
    await _told(folds, log, _save(tmp_path, "w0001"))
    split = _save(tmp_path, "w0002")
    log.commit(_T, split)
    log.commit(_OTHER, None)
    token = log.commit(_T, split)
    folds.committed({_T: split}, {_T: token}, version=5, in_flight_from=None)
    await folds.wait()
    log.add(_T, keys_unknown=True, delta_file=_save(tmp_path, "hub1", version=6))  # another writer's, never told
    await _told(folds, log, _save(tmp_path, "w0003"))
    assert await asyncio.to_thread(_entries_on_disk, tmp_path) == _listed(log)
    assert [e[0] for e in await asyncio.to_thread(_entries_on_disk, tmp_path)] == [1, 2, 3, 4, 5]
    await folds.close()


async def test_a_commit_a_crash_kept_off_the_list_is_listed_by_the_next_writer_and_one_that_never_landed_is_not(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a commit that landed (its file saved, its record in the log) while its writer died before the round is
    missing from the list after the next writer's start, listed twice, or if a file saved for a commit that never
    landed (no record) is ever named."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Log()
    folds = await _started(tmp_path, log, workers)
    await _told(folds, log, _save(tmp_path, "w0001"))
    await folds.close()
    landed = _save(tmp_path, "w0002")
    log.commit(_T, landed)  # committed and recorded: the writer died before telling its fold
    never = _save(tmp_path, "w0003")  # saved, then the commit failed: no record
    again = await _started(tmp_path, log, workers, version=6)
    listed = await asyncio.to_thread(_entries_on_disk, tmp_path)
    assert listed == _listed(log)
    assert [e[2] for e in listed].count(landed) == 1 and never not in [e[2] for e in listed]
    await again.close()


# --- another holding added to the list (dev, two pods on one volume) -------------------------------------------------
# A pod kept its list position across holdings while the other pod's holding listed the next record; a reset then rolled
# the table's older records out of the log, the pod's walk from its old position found the reset alone and numbered it
# where the other's entry stood, and the list refused it every round until the process restarted.


def _list_failures() -> float:
    return REGISTRY.get_sample_value("delta_list_rounds_total", {"outcome": "failed"}) or 0.0


def _listed_by_another_holding(log: _Log, root: Path, position: int) -> tuple[Any, ...]:
    """a commit of ``_T`` that another holding (another pod on the volume) recorded and listed at ``position``, as its
    own list round writes it; this writer is never told of it. Its entry."""
    log.commit(_T, _save(root, "b0001", version=6))
    entry = delta_list_entry(position, log.records[log.seq])
    as_the_pool(append_delta_list_job, str(root), _T, _INC, f"{_INC}:0", (entry,))
    return entry


def _rolled_up(log: _Log, root: Path) -> EpochChange:
    """a reset of ``_T`` that replaces the table's older records in the log (``Nats-Rollup: sub``): every earlier
    record of the table leaves it. Its record."""
    for seq in [seq for seq, record in log.records.items() if record.table == _T]:
        del log.records[seq]
    log.add(_T, whole_table=True, reason=RESET_REASON, delta_file=_save(root, "b0002", version=6))
    return log.records[log.seq]


async def test_a_new_holding_reads_the_list_s_head_again_so_another_holding_s_entry_and_a_rolled_up_log_list_on(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer's next holding trusts the list position it held in memory from its last holding: another
    holding listed a record since, then a reset rolled the table's older records out of the log, and the writer's walk
    from its old position numbers the reset where the other's entry stands (``DeltaListMismatchError``, every round).
    The new holding reads the list's head from the volume, so the reset is listed after the other's entry, no round
    fails."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Log()
    folds = await _started(tmp_path, log, workers)
    await _told(folds, log, _save(tmp_path, "w0001"))
    await _told(folds, log, _save(tmp_path, "w0002"))
    ours = await asyncio.to_thread(_entries_on_disk, tmp_path)
    assert [e[0] for e in ours] == [1, 2]
    theirs = _listed_by_another_holding(log, tmp_path, 3)
    reset = _rolled_up(log, tmp_path)
    publish_full_manifest(tmp_path, term=6, tables={_T: FullTable(version=reset.token)})  # the other holding's full
    failed = _list_failures()
    await folds.start(_NoL3(), log, changes=log, version=7)
    await folds.wait()
    assert await asyncio.to_thread(_entries_on_disk, tmp_path) == [*ours, theirs, delta_list_entry(4, reset)]
    assert _list_failures() == failed, "no list round of the new holding failed"
    await folds.close()


async def test_a_list_that_refuses_the_writer_s_entry_within_a_holding_is_read_again_and_grows_at_the_next_round(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a list round refused by the list (another holding listed past where this writer last wrote, and a
    reset rolled the table's older records out of the log) is walked again from the same memory: the same refusal
    every round, the list never growing until the process restarts. At most the one round fails; the next reads the
    list's head again by name and lists the reset and every commit after it."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Log()
    folds = await _started(tmp_path, log, workers)
    await _told(folds, log, _save(tmp_path, "w0001"))
    ours = await asyncio.to_thread(_entries_on_disk, tmp_path)
    theirs = _listed_by_another_holding(log, tmp_path, 2)
    reset = _rolled_up(log, tmp_path)
    failed = _list_failures()
    refused = await _told(folds, log, _save(tmp_path, "w0002"))
    assert _list_failures() == failed + 1, "the round numbering the reset where the other's entry stands is refused"
    assert await asyncio.to_thread(_entries_on_disk, tmp_path) == [*ours, theirs]
    after = await _told(folds, log, _save(tmp_path, "w0003"))
    assert _list_failures() == failed + 1, "the next round is not refused again"
    assert [e[1] for e in await asyncio.to_thread(_entries_on_disk, tmp_path)] == [
        ours[0][1],
        theirs[1],
        reset.token,
        refused,
        after,
    ]
    assert [e[0] for e in await asyncio.to_thread(_entries_on_disk, tmp_path)] == [1, 2, 3, 4, 5]
    await folds.close()


async def test_a_commit_s_entry_carries_its_bracket_and_an_older_writer_s_record_carries_none(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the writer's round lists a commit's record without the bracket its record names (``s_min`` and
    ``s_max``, plan T9: every row the commit wrote is stamped in it, which a rebuild past the log reads by), names one
    record's bracket on another's entry, or takes a record from a writer built before ``s_max`` (its body names
    ``s_min`` alone) as anything but a null top: the entry is written, typed, and its rebuild says why it has none."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Log()
    folds = await _started(tmp_path, log, workers)
    s_min = (1 << 50) + 11
    bracketed = _save(tmp_path, "w0001")
    token = log.add(_T, rows=[ChangedRow(ids=["TX", "1"])], delta_file=bracketed, s_min=s_min, s_max=s_min + 9)
    folds.committed({_T: bracketed}, {_T: token}, version=5, in_flight_from=None)
    await folds.wait()
    older_file = _save(tmp_path, "w0002")
    log.seq += 1
    older = f"{_INC}:{log.seq}"
    body = json.dumps(
        {"table": _T, "rows": [{"ids": ["TX", "2"]}], "delta_file": older_file, "s_min": s_min + 20, "part": [0, 1]}
    ).encode()
    log.records[log.seq] = read_epoch_change_body(body, _T, older)
    folds.committed({_T: older_file}, {_T: older}, version=5, in_flight_from=None)
    await folds.wait()
    listed = await asyncio.to_thread(_entries_on_disk, tmp_path)
    assert [(entry[1], entry[2], entry[9], entry[10]) for entry in listed] == [
        (token, bracketed, s_min, s_min + 9),
        (older, older_file, s_min + 20, None),
    ]
    await folds.close()


async def test_records_that_left_the_log_before_any_round_heard_them_are_a_gap_the_reader_is_told_of(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the writer, finding records of the table gone from the log before it listed them (it was down past the
    log's retention), skips them silently or invents entries: the list names the span as a gap, carries on after it,
    and a reader whose range reaches into it is told ``list_gap``."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Log()
    folds = await _started(tmp_path, log, workers)
    first = await _told(folds, log, _save(tmp_path, "w0001"))
    await folds.close()
    lost = log.commit(_T, _save(tmp_path, "w0002"))
    log.age_out()
    # a later writer's full already holds the lost commit (its recovery), so the start re-learns nothing
    publish_full_manifest(tmp_path, term=5, tables={_T: FullTable(version=lost)})
    again = await _started(tmp_path, log, workers, version=6)
    after = await _told(again, log, _save(tmp_path, "w0003"))
    listed = await asyncio.to_thread(_entries_on_disk, tmp_path)
    assert [e[0] for e in listed] == [1, 2, 3]
    assert listed[1][1] == lost and listed[1][11] == first and listed[1][2] is None
    assert listed[2][1] == after
    gap = await _at(log, tmp_path, workers, DeltaListPosition(first, 1), after)
    assert (gap.span.outcome, gap.span.reason) == ("incomplete", "list_gap")
    await again.close()


class _Dropped(_Log):
    """a log that dropped records for good (``dropped``): its walk over one is not complete, under the mark's own
    incarnation with its front not past the mark, as 3tears' log walk answers a record gone for good
    (``RECORD_DROPPED``); the records it holds are still answered."""

    def __init__(self) -> None:
        super().__init__()
        self.dropped: set[int] = set()

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        if int(token.rpartition(":")[2]) in self.dropped:
            return None
        return await super().change(table_name, token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        walk = await super().changes_after(table_name, after, upto)
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        if not walk.complete or not any(
            low < seq <= high and self.records[seq].table == table_name for seq in self.dropped
        ):
            return walk
        held = tuple(change for change in walk.changes if int(change.token.rpartition(":")[2]) not in self.dropped)
        return EpochWalk(changes=held, complete=False, first_missing=f"{_INC}:{low + 1}", reason=RECORD_DROPPED)


async def test_a_record_dropped_from_the_log_past_the_list_is_list_behind_log_never_a_wait(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a read by position, or an adoption past the list's newest entry, whose walk of the log's tail meets a
    record the log dropped for good (3tears' ``record_dropped``) answers any reason but ``list_behind_log``: the log let
    go of a record the list has not reached, final, the reason already answered when retention lets one go. Before, the
    walk's reason was passed on as a passing one, and a reader waited on a record nothing would bring back."""
    log = _Dropped()
    tokens = [log.commit(_T, f"{_T}/v{n}.arrow") for n in range(1, 4)]
    _write(tmp_path, _listed(log))
    gone = log.commit(_T, f"{_T}/v-gone.arrow")
    log.dropped.add(int(gone.rpartition(":")[2]))
    head = log.commit(_T, f"{_T}/v-after.arrow")
    read = await _at(log, tmp_path, workers, DeltaListPosition(tokens[0], 1), head)
    assert (read.span.outcome, read.span.reason, read.reached) == ("incomplete", "list_behind_log", None)
    placed = await delta_list_position(log, tmp_path, _T, head, workers=workers)
    assert (placed.position, placed.reason) == (None, "list_behind_log")


async def test_a_record_the_log_dropped_before_the_writer_listed_it_is_a_gap_and_the_list_carries_on(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the writer's list round, whose walk meets a record the log dropped for good (``record_dropped``),
    answers "the next round walks again" rather than writing the span as a gap as it does for records the log's
    retention let go: every later round then met the same drop, and the table's list never moved again, each later
    commit unlisted. The list names the span a gap, carries on after it, and a reader reaching into it is told
    ``list_gap``."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Dropped()
    folds = await _started(tmp_path, log, workers)
    first = await _told(folds, log, _save(tmp_path, "w0001"))
    gone_file = _save(tmp_path, "w0002")
    gone = log.commit(_T, gone_file)
    log.dropped.add(int(gone.rpartition(":")[2]))
    folds.committed({_T: gone_file}, {_T: gone}, version=5, in_flight_from=None)
    await folds.wait()
    after = await _told(folds, log, _save(tmp_path, "w0003"))
    listed = await asyncio.to_thread(_entries_on_disk, tmp_path)
    assert [e[0] for e in listed] == [1, 2, 3], "the list moved on past the drop"
    assert listed[1][1] == gone and listed[1][11] == first and listed[1][2] is None, "the dropped span is a gap"
    assert listed[2][1] == after
    gap = await _at(log, tmp_path, workers, DeltaListPosition(first, 1), after)
    assert (gap.span.outcome, gap.span.reason) == ("incomplete", "list_gap")
    await folds.close()


async def test_a_list_started_now_holds_every_record_the_log_still_holds(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a list started after this change begins anywhere but the log's front: the records the log still holds
    are backfilled from it, by key, exactly, and a range before them is ``before_list``."""
    log = _LogWithFront()
    gone = log.commit(_T, f"{_T}/v1-old.arrow")
    log.age_out()
    kept = [log.commit(_T, _save(tmp_path, f"w000{n}")) for n in range(1, 3)]
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=kept[-1])})
    folds = await _started(tmp_path, log, workers)
    assert [e[1] for e in await asyncio.to_thread(_entries_on_disk, tmp_path)] == kept
    assert (
        json.loads(await asyncio.to_thread(delta_list_block_path(tmp_path, _T, _INC, 0).read_bytes))["starts_after"]
        == gone
    )
    answer = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:0", 0), kept[-1])
    assert answer.span.reason == "before_list"
    await folds.close()


# --- a whole-table reset naming no file, met by the list's walk ------------------------------------------------------
# Dev, 2026-12-09: the line's first start began each new list at the log's front, whose walk met older resets naming no
# file that the full already covered; 14 tables were then held unfolded by one replica for the life of its process.


def _fileless_reset(log: _Log) -> str:
    """an older line's whole-table reset of ``_T`` whose record names no file (neither a change file nor an owed one)."""
    return log.add(_T, whole_table=True, reason=RESET_REASON)


def _fileless_met() -> float:
    return REGISTRY.get_sample_value("delta_fold_fileless_resets_total", {"table": _T}) or 0.0


async def _folded(folds: DeltaFolds, log: _Log, root: Path, name: str, version: int) -> str:
    """a commit of ``_T`` told at ``version``, then the quiet fold: the table's full version once it ends."""
    file = _save(root, name, version=version)
    token = log.commit(_T, file)
    folds.committed({_T: file}, {_T: token}, version=version, in_flight_from=None)
    await folds.fold_open()
    manifest = current_full_manifest(root)
    assert manifest is not None
    return manifest.tables[_T].version


async def test_a_fileless_reset_the_full_already_covers_is_listed_as_history_and_the_table_folds_on(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a list started at the log's front whose walk meets a whole-table reset naming no file at or below the
    table's position in the full the writer holds (an older line's record, the full made past it) marks the table
    fileless, counts it or hands FilelessResetError on, rather than listing it as history: the list holds it, nothing
    is read from L3, and the table's next commit is folded."""
    log = _LogWithFront()
    reset = _fileless_reset(log)
    kept = [log.commit(_T, _save(tmp_path, f"w000{n}")) for n in range(1, 3)]
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=kept[-1])})
    met = _fileless_met()
    folds = await _started(tmp_path, log, workers)
    assert [e[1] for e in await asyncio.to_thread(_entries_on_disk, tmp_path)] == [reset, *kept], (
        "listed: the list follows the log"
    )
    assert _fileless_met() == met, "history, not a fault: not counted"
    token = await _folded(folds, log, tmp_path, "w0003", 5)
    assert token == f"{_INC}:{log.seq}", "the table's next commit is folded"
    await folds.close()


async def test_a_fileless_reset_above_the_full_is_met_past_an_older_one_the_full_covers(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a list's first walk that meets an older reset naming no file the full covers, then one above the
    full's position, judges only the first: the one above is the fault it is (FilelessResetError naming it, counted
    once), and the table's commit after it is not folded."""
    log = _HeldLog()
    _fileless_reset(log)
    kept = log.commit(_T, _save(tmp_path, "w0001"))
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=kept)})
    folds = await _started(tmp_path, log, workers)  # the list rounds held off: the first walk comes below
    above = _fileless_reset(log)
    met = _fileless_met()
    log.held = False
    with pytest.raises(FilelessResetError) as raised:
        await _told(folds, log, _save(tmp_path, "w0002"))
    assert (raised.value.table, raised.value.position) == (_T, above)
    assert _fileless_met() == met + 1
    await folds.close()


async def test_a_fileless_mark_ends_with_the_holding_that_met_it_and_the_next_holding_judges_from_the_full(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the table a running writer held fileless (a reset naming no file above its full) stays held by the
    process into a later holding whose full is past that reset: the later holding judges again from the full, so its
    commits of the table are folded, never skipped until the process restarts."""
    log = _LogWithFront()
    kept = [log.commit(_T, _save(tmp_path, f"w000{n}")) for n in range(1, 3)]
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=kept[-1])})
    folds = await _started(tmp_path, log, workers)
    reset = _fileless_reset(log)
    with pytest.raises(FilelessResetError) as raised:
        await _told(folds, log, _save(tmp_path, "w0003"))
    assert raised.value.position == reset
    held = current_full_manifest(tmp_path)
    assert held is not None
    # the holding that met it folds no later commit of the table
    assert await _folded(folds, log, tmp_path, "w0004", 5) == held.tables[_T].version
    # another holding made the full past the reset; this process takes the lease again
    publish_full_manifest(tmp_path, term=6, tables={_T: FullTable(version=f"{_INC}:{log.seq}")})
    await folds.start(_NoL3(), log, changes=log, version=7)
    await folds.wait()
    token = await _folded(folds, log, tmp_path, "w0005", 7)
    assert token == f"{_INC}:{log.seq}", "the later holding folds the table's commit"
    await folds.close()


# --- a table's list begun before its first full ----------------------------------------------------------------------


class _RowsL3:
    """L3 holding the table's rows, for the rebuild's one whole read of a table no full holds (a true cold start)."""

    def __init__(self) -> None:
        self.reads = 0

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if sql.startswith("SELECT version()"):
            return [{"v": "PostgreSQL 16.4"}]
        self.reads += 1
        return [{"state": "TX", "geo_id": 1, "votes": 3}]


class _HeldLog(_LogWithFront):
    """a log whose front cannot be read while ``held``: the writer's list round reads the front first and writes
    nothing without it, so a test holds the window between a table's full and the first round that writes its list,
    then lets it go. Nothing else the start does reads the front (its rebuilds and recoveries read generations)."""

    def __init__(self) -> None:
        super().__init__()
        self.held = True

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        if self.held:
            raise GenerationUnavailableError("the epoch log's front is not readable yet")
        return await super().newest_epochs(tables)


class _LogUnwritten(_HeldLog):
    """a log whose generation of a table never written cannot be read (as the broker's: no write generation yet), so
    the start rebuilds nothing of it and the round its first commit starts publishes its first full."""

    async def current(self, table_name: str) -> str:
        if not any(record.table == table_name for record in self.records.values()):
            raise GenerationUnavailableError(f"no write generation exists yet for {table_name!r}")
        return await super().current(table_name)


def _owner_begins_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """the start's own begin removed (the owner process's name only): what is left is the begin in the rebuild's and
    the recovery's worker jobs, which run in the pool's processes and keep it."""

    def nothing(root: str, tables: Sequence[str]) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(delta_fold, "begin_delta_list_job", nothing)


async def _first_full(
    path: str, root: Path, log: _HeldLog, workers: ProcessWorkers
) -> tuple[DeltaFolds, str, str | None]:
    """the writer's first full of ``_T`` by ``path``, its list rounds held off: (the writer, the token a reader of the
    full holds, the table beside it no writer folds, if any)."""
    folds = DeltaFolds(root, [FoldedTable.of(_schema(), scope=_SCOPE)], retention="keep", workers=workers)
    other = None
    if path == "new_volume":
        # a new volume over a log that holds the table's records: the start's rebuild publishes the first full
        log.commit(_T, None)
        log.commit(_T, None)
        await folds.start(_RowsL3(), log, changes=log, version=5)
    elif path == "opted_in":
        # a volume whose full holds another table only (its writer did not fold this one), its delta files beside it
        other = _OTHER
        (root / _OTHER).mkdir()
        publish_full_manifest(root, term=1, tables={_OTHER: FullTable(version=f"{_INC}:0")})
        log.commit(_T, None)
        await folds.start(_RowsL3(), log, changes=log, version=5)
    elif path == "first_commit":
        # the table has no generation at the start: its first full is the rebuild the round of its first commit runs
        assert isinstance(log, _LogUnwritten)
        await folds.start(_RowsL3(), log, changes=log, version=5)
        assert current_full_manifest(root) is None
        file = _save(root, "w0001")
        token = log.commit(_T, file)
        folds.committed({_T: file}, {_T: token}, version=5, in_flight_from=None)
        await folds.wait()
    else:
        assert path == "restore"
        # a full from a writer that never listed the table, of a log NATS lost: the start recovers it by key onto the
        # restored log's incarnation, whose tokens a reader then holds. No L3 read: nothing is left over to read
        publish_full_manifest(root, term=1, tables={_T: FullTable(version="lost:3")})
        log.commit(_T, None)
        assert await folds.start(_NoL3(), log, changes=log, version=5) == (_T,)
    manifest = current_full_manifest(root)
    assert manifest is not None and _T in manifest.tables
    return folds, manifest.tables[_T].version, other


@pytest.mark.parametrize("owner_begins", [True, False], ids=["start_begins", "only_the_job_begins"])
@pytest.mark.parametrize("path", ["new_volume", "opted_in", "first_commit", "restore"])
async def test_a_reader_between_a_table_s_first_full_and_its_first_list_round_waits_then_reads_on(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, path: str, owner_begins: bool
) -> None:
    """Flips if a token-only reader of a table its writer folds, asking after the table's first full is published (on a
    new volume over a log that holds records, a table opted in beside others, a table first written after the start, a
    full moved onto a restored log) and before the writer's first list round, is answered ``no_list`` (final: its keys
    unknown, a reload cause) rather than ``list_not_started`` (a wait); or does not read on once the list is written; or
    a table no writer folds is answered anything but ``no_list``. Run with the start's begin removed too: the rebuild's
    and the recovery's own jobs begin the list before their manifest, whatever the start did."""
    if not owner_begins:
        _owner_begins_nothing(monkeypatch)
    log = _LogUnwritten() if path == "first_commit" else _HeldLog()
    folds, held, other = await _first_full(path, tmp_path, log, workers)

    assert not delta_list_block_path(tmp_path, _T, _INC, 0).exists(), "the window: no list round has run"
    waiting = await delta_list_position(log, tmp_path, _T, held, workers=workers)
    assert (waiting.position, waiting.reason) == (None, LIST_NOT_STARTED)
    if other is not None:
        never = await delta_list_position(log, tmp_path, other, f"{_INC}:1", workers=workers)
        assert never.reason == "no_list", "a table no writer folds: final, as before"

    log.held = False
    later = log.commit(_T, None)
    await folds.start(_RowsL3() if path != "restore" else _NoL3(), log, changes=log, version=5)
    await folds.wait()  # the list round runs right after the start is answered
    adopted = await delta_list_position(log, tmp_path, _T, held, workers=workers)
    assert adopted.reason is None and adopted.position is not None
    on = await _at(log, tmp_path, workers, adopted.position, later)
    assert on.span.outcome == "complete" and [r.token for r in on.span.records] == [later]
    if other is not None:
        assert (await delta_list_position(log, tmp_path, other, f"{_INC}:1", workers=workers)).reason == "no_list"
    await folds.close()


@pytest.mark.parametrize("path", ["new_volume", "restore"])
async def test_a_crash_between_beginning_a_list_and_publishing_the_full_is_repaired_at_the_next_start(
    tmp_path: Path, workers: ProcessWorkers, path: str
) -> None:
    """Flips if a volume a writer left with the table's list begun and its full not published (it died between the
    two) is not mended by the next start: the full published (a new volume's first, its one whole read; a restore's by
    key, no L3 read), a reader in the window told to wait, and the list written at the next round, read on by key."""
    log = _HeldLog()
    if path == "restore":
        publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version="lost:3")})
    held_token = log.commit(_T, None)
    assert begin_delta_list_job(str(tmp_path), (_T,)) == (_T,)  # then the writer died before its publish
    current = current_full_manifest(tmp_path)
    assert current is None or current.tables[_T].version == "lost:3", "nothing published past the begin"

    folds = DeltaFolds(tmp_path, [FoldedTable.of(_schema(), scope=_SCOPE)], retention="keep", workers=workers)
    l3 = _RowsL3() if path == "new_volume" else _NoL3()
    assert await folds.start(l3, log, changes=log, version=6) == (_T,)
    if isinstance(l3, _RowsL3):
        assert l3.reads == 1, "a new volume's first full: its one read"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and manifest.tables[_T].version == held_token
    assert (await delta_list_position(log, tmp_path, _T, held_token, workers=workers)).reason == LIST_NOT_STARTED

    log.held = False
    later = log.commit(_T, None)
    await folds.start(l3, log, changes=log, version=6)
    await folds.wait()  # the list round runs right after the start is answered
    adopted = await delta_list_position(log, tmp_path, _T, held_token, workers=workers)
    assert adopted.position is not None
    on = await _at(log, tmp_path, workers, adopted.position, later)
    assert on.span.outcome == "complete" and [r.token for r in on.span.records] == [later]
    await folds.close()


async def test_a_token_at_the_start_of_a_list_holding_no_entry_yet_is_adopted_before_its_first_entry(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if adopting a token at the start of a list that holds no entry yet (a writer's first round with no log
    front to start from begins the list at the table's generation, the very token its full holds) raises a mismatch
    rather than standing the reader at position 0, from which it reads the table's next record."""
    log = _Log()
    start = log.commit(_T, None)
    _write(tmp_path, [], starts_after=start)
    adopted = await delta_list_position(log, tmp_path, _T, start, workers=workers)
    assert (adopted.position, adopted.reason, adopted.blocks_read) == (DeltaListPosition(start, 0), None, 1)
    later = log.commit(_T, None)
    on = await _at(log, tmp_path, workers, DeltaListPosition(start, 0), later)
    assert on.span.outcome == "complete" and [(r.token, r.position) for r in on.span.records] == [(later, 1)]


def test_a_begun_list_is_its_directory_alone_so_an_older_reader_reads_it_as_absent(tmp_path: Path) -> None:
    """Flips if beginning a list writes a block (an older reader, which looks only for block 0 of its incarnation and
    answers ``no_list`` without it, would then read a list where it read none: an upgrade order), makes more than the
    table's ``records`` directory, begins a table whose name is not plain, or begins a table twice."""
    assert begin_delta_list_job(str(tmp_path), (_T, "not.plain")) == (_T,)
    assert (tmp_path / _T / "records").is_dir()
    assert list((tmp_path / _T / "records").iterdir()) == []
    assert not delta_list_block_path(tmp_path, _T, _INC, 0).exists()
    assert as_the_pool(delta_list_head_job, str(tmp_path), _T, _INC) is None, (
        "the writer's own round starts the list as before"
    )
    assert not (tmp_path / "not.plain").exists()
    assert begin_delta_list_job(str(tmp_path), (_T,)) == (), "begun once: a later call checks by name and makes nothing"


# --- retention -------------------------------------------------------------------------------------------------------


async def test_deleting_removes_the_blocks_whose_every_file_is_gone_and_a_read_below_is_told_thinned(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a block naming a file still on the volume is removed, the newest block is ever removed, or a read below
    the removed blocks is answered as anything but ``thinned``."""
    log = _Log()
    files = [f"{_T}/v1-a{n}.arrow" for n in range(1, 3 * _BLOCK)]
    for file in files:
        log.commit(_T, file)
    _write(tmp_path, _listed(log))
    kept = files[_BLOCK + 5]
    (tmp_path / kept).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / kept).write_bytes(b"x")
    removed, floor = as_the_pool(thin_delta_list_job, str(tmp_path), _T, _INC)
    assert (removed, floor) == (1, 1), "block 0 named only gone files; block 1 names a kept one"
    assert not delta_list_block_path(tmp_path, _T, _INC, 0).exists()
    thinned = await _at(log, tmp_path, workers, DeltaListPosition(f"{_INC}:1", 1), f"{_INC}:9")
    assert thinned.span.reason == "thinned"
    (tmp_path / kept).unlink()
    removed, floor = as_the_pool(thin_delta_list_job, str(tmp_path), _T, _INC)
    assert (removed, floor) == (1, 2) and delta_list_block_path(tmp_path, _T, _INC, 2).exists()
    head = as_the_pool(delta_list_head_job, str(tmp_path), _T, _INC)
    assert head is not None and head[0] == len(files)


async def test_the_owner_hears_an_owed_file_as_its_list_follows_the_table_and_writes_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a running writer does not hear an owed file (a reset the platform made while it ran) through the walk
    its durable list already makes of its table's records by key, or the list moves past the record before the file is
    written (a failed write would then never be met again while it runs): the file is written, confirmed, the entry
    keeps its kind, and the walk is the list's own (no other read of the log)."""
    publish_full_manifest(tmp_path, term=1, tables={_T: FullTable(version=f"{_INC}:0")})
    log = _Log()
    folds = await _started(tmp_path, log, workers)
    table = FollowedTable.of(_schema())
    recreator = DeltaRecreator([table], _NoL3(), log, root=tmp_path, folds=folds, generations=log)
    folds.confirm_owed_by(recreator)
    owed = f"{_T}/0123456789abcdef0123456789abcdef.arrow"
    reset = log.add(
        _T,
        whole_table=True,
        reason="reset",
        delta_file=owed,
        delta_file_unconfirmed=True,
        delta_file_owed="cleared",
    )
    walks = log.walks
    await _told(folds, log, _save(tmp_path, "w0001"))

    read = read_delta_key_rows(tmp_path / owed, state_column="state", table=_T)
    assert read.confirmed and read.prefixes.column(PREFIX_WIDTH).to_pylist() == [0]
    assert log.walks - walks == 1, "heard on the list's own walk"
    listed = {entry[1]: entry for entry in await asyncio.to_thread(_entries_on_disk, tmp_path)}
    assert reset in listed
    await folds.close()


def test_a_recorded_position_is_read_once_into_its_token_its_count_and_its_list_place() -> None:
    """Flips if the one parser of a recorded position splits it differently from the text the cuts write (the token
    before ``@``, the count after the token's last ``:``, the place after ``@``), whatever the incarnation's spelling."""
    assert RecordedPosition.parse("i:5@3") == RecordedPosition(token="i:5", incarnation="i", count=5, place=3)
    assert RecordedPosition.parse("i:5").listed is None
    assert RecordedPosition.parse("i:5@3").listed == DeltaListPosition(token="i:5", position=3)
    odd = RecordedPosition.parse("a@1:b:7@12")
    assert (odd.token, odd.incarnation, odd.count, odd.place) == ("a@1:b:7", "a@1:b", 7, 12)
    assert RecordedPosition.parse("a@1:b:7") == RecordedPosition(token="a@1:b:7", incarnation="a@1:b", count=7)


@pytest.mark.parametrize("text", ["", "7", ":5", "i:", "i:x", "i:-1", "i:5@", "i:5@x", "i:5@3@4", "i:²", "i:5 "])
def test_a_text_that_is_not_a_recorded_position_is_refused_by_a_typed_error(text: str) -> None:
    """Flips if a text that is no position is read as one. Split by hand, ``"7"`` and ``"5"`` read as counts of one
    empty incarnation, so a cut listed at garbage was taken as at or past the copy's position and skipped."""
    with pytest.raises(PositionTextError):
        RecordedPosition.parse(text)


def test_at_or_past_and_strictly_past_differ_only_at_an_equal_count_and_never_cross_an_incarnation() -> None:
    """Flips if ``covers`` (nothing left to make: equal is enough) and ``is_past`` (a cut reads from its own listing:
    equal gives way to the set's read) disagree anywhere but an equal count, if the list place counts as distance,
    or if either compares counts across incarnations (a log replaced since is behind, never at or past)."""
    at = RecordedPosition.parse
    assert at("i:5").covers(at("i:5")) and not at("i:5").is_past(at("i:5"))
    assert at("i:5@3").covers(at("i:5")) and at("i:5").covers(at("i:5@3")) and not at("i:5@3").is_past(at("i:5"))
    assert at("i:6").covers(at("i:5@9")) and at("i:6").is_past(at("i:5@9"))
    assert not at("i:4@9").covers(at("i:5")) and not at("i:4@9").is_past(at("i:5"))
    for higher, lower in (("old:90", "new:2"), ("new:90", "old:2"), ("old:5@3", "new:5")):
        assert not at(higher).same_incarnation(at(lower))
        assert not at(higher).covers(at(lower)) and not at(higher).is_past(at(lower))


def test_several_positions_rank_another_incarnation_than_the_copy_s_lowest_then_by_count_then_the_listed_one() -> None:
    """Flips if a position from before the log was replaced ranks above one of the copy's incarnation (a set's
    position would move back onto a log that no longer is), or the same token with its list place ranks below the
    token alone (the slower read kept)."""
    positions = ["new:9", "old:90", "new:3@2", "new:3", "other:1"]
    ranked = sorted(positions, key=lambda text: RecordedPosition.parse(text).rank("new"))
    assert ranked == ["other:1", "old:90", "new:3", "new:3@2", "new:9"]
