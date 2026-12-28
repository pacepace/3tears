"""how far the fold's walk of the log reached, per table: the durable list trusted to there, the log walked only after
it (``threetears.core.collections.delta_list``, "How far the walk reached"; build plan T10, owner's ruling 2026-12-04,
option A).

The contract this pins:

- a copy behind a QUIET table (its newest record left the log long ago, other tables' records moved the log on) reads
  the list to the recorded point and walks the log only after it: complete, never ``list_behind_log`` because of age;
- a token-only position past a quiet table's newest entry is adopted the same way, with no walk;
- the fold records the point only in a list round where the log's head moved past what it recorded: a fully quiet
  database writes nothing, and a round after the head moved writes one small file a table whose list end the head
  passed, all in one worker job handed that table's point alone and nothing of the log (40 tables);
- never a guess: a table whose records may have left the log unheard (the writer down past the log's retention) gets
  no point, and its reader is told ``list_behind_log`` as before; a range the log no longer holds after the point is a
  real loss, typed as before;
- rolling upgrade: a reader finds no point from an older fold and answers as before; an older reader never opens the
  point (the list's blocks are byte for byte as before); a point the reader's view of the list has not reached (a
  block not visible yet) is not trusted.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_list import (  # noqa: E402
    DeltaListPosition,
    append_delta_list_job,
    delta_file_ranges_at,
    delta_list_head_job,
    delta_list_past,
    delta_list_position,
)
from threetears.core.collections.epoch_change import (  # noqa: E402
    LIST_NOT_REACHED,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochChangeReader,
    EpochWalk,
    delta_range_keys,
)
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import FullTable, publish_full_manifest  # noqa: E402
from threetears.core.process_workers import JobCost, ProcessWorkers  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource  # noqa: E402
from threetears.nats.change_log import ChangeLogState  # noqa: E402
from threetears.core.testing.delta_lists import delta_list_entry  # noqa: E402
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402

_INC = "inc"
_QUIET, _BUSY, _UNFOLDED = "votes", "tallies", "elsewhere"
_SCOPE = ("state", "state:")
#: the worker job the fold records each table's point with, by name (one a list round, whatever the tables)
_REACH_JOB = "_record_reach_job"
#: the worker job a writer reads a table's list head with, by name (once a table a holding)
_HEAD_JOB = "delta_list_head_job"
#: night size for the list round: the tables one writer folds. Writes scale with this, never with rows or the log
_NIGHT_TABLES = 40
#: the night's log behind them: records of a table no fold here lists, moving the head (``test_delta_list``'s history)
_NIGHT_RECORDS = 100_000


def _reach_path(root: Path, table: str, incarnation: str = _INC) -> Path:
    """where the list keeps how far the walk reached, by its layout: beside the blocks, by name."""
    return root / table / "records" / incarnation / "reached.json"


def _write_point(root: Path, table: str, reached: str, position: int) -> None:
    """a writer's recorded point, in the reach file's own form (format 1: the token the list holds every record
    through, the list position of its newest entry at or before it), as a fold's list round leaves it."""
    _reach_path(root, table).write_text(json.dumps({"format": 1, "reached": reached, "position": position}))


class _Log:
    """the broker's epoch log: every table's records at one sequence, its oldest ``first`` held. Also the writer's
    generation source and the log's state (``EpochLogNewest``). Records each walk: (table, after, upto)."""

    def __init__(self) -> None:
        self.records: dict[int, EpochChange] = {}
        self.seq = 0
        self.first = 1
        self.walks: list[tuple[str, str, str]] = []

    def add(self, table: str, **fields: Any) -> str:
        self.seq += 1
        token = f"{_INC}:{self.seq}"
        self.records[self.seq] = EpochChange(table=table, token=token, **fields)
        return token

    def commit(self, table: str, file: str | None) -> str:
        return self.add(table, rows=[ChangedRow(ids=["TX", "1"])], delta_file=file)

    def others(self, count: int) -> None:
        """``count`` records of a table no fold here lists: the log's head moves, nothing of ours changes. Kept as one
        run past the head (never in ``records``), so a night of them costs the test nothing per walk."""
        self.seq += count

    def age_out(self, through: int | None = None) -> None:
        """retention takes every record through ``through`` (all held, when None)."""
        self.first = (self.seq if through is None else through) + 1

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        seq = int(token.rpartition(":")[2])
        record = self.records.get(seq) if seq >= self.first else None
        return record if record is not None and record.table == table_name else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks.append((table_name, after, upto))
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        if self.first > low + 1:
            return EpochWalk(changes=(), complete=False, first_missing=f"{_INC}:{low + 1}", reason="aged_out")
        found = tuple(
            record for seq, record in sorted(self.records.items()) if low < seq <= high and record.table == table_name
        )
        return EpochWalk(changes=found, complete=True)

    def _newest(self, table: str) -> int:
        return max((seq for seq, r in self.records.items() if r.table == table and seq >= self.first), default=0)

    async def current(self, table_name: str) -> str:
        return f"{_INC}:{self._newest(table_name)}"

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("the list never advances a generation")

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        state = ChangeLogState(first_seq=self.first, last_seq=self.seq, bytes=0, max_bytes=None, incarnation=_INC)
        return state, {name: self._newest(name) for name in tables}


class _Counted(ProcessWorkers):
    """the writer's workers, each job the fold runs named with what it was handed and answered, in the order run."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test delta list reach")
        self.ran: list[tuple[str, tuple[Any, ...], Any]] = []

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        answer, _cost = await self.run_costed(job, *args, inline=inline)
        self.ran.append((getattr(job, "__name__", repr(job)), args, answer))
        return answer

    def reach_jobs(self, since: int) -> list[tuple[tuple[Any, ...], Any]]:
        """each reach job run since ``since``: what it was handed, and its answer (each table's bytes written)."""
        return [(args, answer) for name, args, answer in self.ran[since:] if name == _REACH_JOB]

    def head_reads(self, since: int) -> list[str]:
        """the tables whose list head a job read from the volume since ``since``, in order."""
        return sorted(str(args[1]) for name, args, _ in self.ran[since:] if name == _HEAD_JOB)


@pytest.fixture
async def workers() -> AsyncIterator[_Counted]:
    made = _Counted()
    try:
        yield made
    finally:
        await made.close()


def _schema(name: str) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key=("state", "geo_id"),
        columns=[
            Column("state", STRING_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _save(root: Path, table: str, name: str, version: int = 5) -> str:
    """a commit's delta file, saved before its commit."""
    schema = _schema(table)
    delta = TableDelta(
        name=table, types=rail_arrow_types(schema.columns), key=tuple(schema.pk_columns), scope_column="state"
    )
    delta.rows([{"state": "TX", "geo_id": 1, "votes": 3}], ["votes"])
    return write_delta_file(root, delta, versioned_write_id(version, name))


class _NoL3:
    """L3 the writer never reads: its full holds every table."""

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"the writer read L3: {sql}")


async def _started(
    root: Path, log: _Log, workers: ProcessWorkers, tables: Sequence[str], version: int = 5, at: str | None = None
) -> DeltaFolds:
    publish_full_manifest(
        root, term=version - 4, tables={name: FullTable(version=at or f"{_INC}:0") for name in tables}
    )
    folds = DeltaFolds(
        root, [FoldedTable.of(_schema(name), scope=_SCOPE) for name in tables], retention="keep", workers=workers
    )
    await folds.start(_NoL3(), log, changes=log, version=version)
    await folds.wait()
    return folds


async def _told(folds: DeltaFolds, log: _Log, root: Path, table: str, name: str) -> str:
    file = _save(root, table, name)
    token = log.commit(table, file)
    folds.committed({table: file}, {table: token}, version=5, in_flight_from=None)
    await folds.wait()
    return token


async def _list_round(folds: DeltaFolds, table: str) -> None:
    """a round with no commit (a copy's ask for a state), so the list round after it runs with the log as it is."""
    assert folds.fold_states(table, frozenset({"state:TX"}))
    await folds.wait()


async def _range(
    log: EpochChangeReader, root: Path, workers: ProcessWorkers, table: str, after: DeltaListPosition, upto: str
) -> Any:
    (answer,) = await delta_file_ranges_at(log, root, {table: (after, upto)}, workers=workers)
    return answer


def _records_files(root: Path, tables: Sequence[str]) -> dict[str, bytes]:
    """every file of each table's list, by path, for the test's own before-and-after check (the test lists; the
    code under test never does)."""
    found: dict[str, bytes] = {}
    for table in tables:
        directory = root / table / "records" / _INC
        if directory.is_dir():
            for path in sorted(directory.iterdir()):
                found[str(path.relative_to(root))] = path.read_bytes()
    return found


# --- a copy behind a quiet table -------------------------------------------------------------------------------------


async def test_a_copy_behind_a_quiet_table_reads_the_list_to_the_walk_s_reach_and_walks_the_log_only_after_it(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a copy behind a table nothing wrote for longer than the log keeps is answered ``list_behind_log`` (a
    whole recovered file because of age, the 2026-12-02 dev incident) while the fold's walk heard every record of it;
    or if the copy walks the log from anywhere before the point the fold recorded, or misses a record after it."""
    log = _Log()
    folds = await _started(tmp_path, log, workers, (_QUIET, _BUSY))
    quiet = await _told(folds, log, tmp_path, _QUIET, "w0001")
    for n in range(2, 5):
        busy = await _told(folds, log, tmp_path, _BUSY, f"w000{n}")
    log.age_out()  # every record held so far leaves the log: the quiet table's newest among them
    log.walks.clear()
    caught = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), busy)
    assert (caught.span.outcome, caught.span.reason) == ("complete", None), caught.span
    assert caught.span.records == () and caught.reached == DeltaListPosition(busy, 1)
    assert log.walks == [], "the list holds the table through the head the fold recorded: no walk"
    # after the point: another writer's record of the quiet table, and the log moved on and let go up to the point
    late = log.commit(_QUIET, _save(tmp_path, _QUIET, "hub0001", version=6))
    log.others(3)
    head = f"{_INC}:{log.seq}"
    log.age_out(through=int(busy.rpartition(":")[2]))
    after = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), head)
    assert after.span.outcome == "complete" and [(r.token, r.position) for r in after.span.records] == [(late, 2)]
    assert after.reached == DeltaListPosition(head, 2)
    assert log.walks == [(_QUIET, busy, head)], "the log walked from the recorded point, never before it"
    await folds.close()


async def test_a_token_past_a_quiet_table_s_newest_entry_is_adopted_from_the_reach_with_no_walk(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a full's token (a quiet table's full moved to the log's head) past the table's newest list entry is
    adopted by a walk of the log from that entry, which the log let go: ``list_behind_log`` where the fold's walk
    vouched for the span."""
    log = _Log()
    folds = await _started(tmp_path, log, workers, (_QUIET, _BUSY))
    await _told(folds, log, tmp_path, _QUIET, "w0001")
    busy = await _told(folds, log, tmp_path, _BUSY, "w0002")
    log.age_out()
    log.walks.clear()
    at = await delta_list_position(log, tmp_path, _QUIET, busy, workers=workers)
    assert (at.position, at.reason) == (DeltaListPosition(busy, 1), None)
    assert log.walks == []
    await folds.close()


async def test_a_quiet_table_written_again_after_the_log_let_go_of_its_last_entry_is_listed_with_no_gap(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if the writer's own walk, for a table written again after the log let go of its last entry, starts from
    that entry (``aged_out``) and writes a gap entry, which its readers are told as ``list_gap``, a final answer,
    though the walk had vouched for the span: it starts from the point it recorded."""
    log = _Log()
    folds = await _started(tmp_path, log, workers, (_QUIET, _BUSY))
    quiet = await _told(folds, log, tmp_path, _QUIET, "w0001")
    busy = await _told(folds, log, tmp_path, _BUSY, "w0002")
    log.age_out()
    again = await _told(folds, log, tmp_path, _QUIET, "w0003")
    read = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), again)
    assert read.span.outcome == "complete" and [(r.token, r.position) for r in read.span.records] == [(again, 2)]
    assert (_QUIET, busy, again) in log.walks, "the writer walked from its recorded point"
    await folds.close()


# --- what the fold writes: only where the log's head moved ------------------------------------------------------------


async def test_a_quiet_database_writes_nothing_and_a_moved_head_one_point_a_table_in_one_job_at_night_size(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a list round on a database whose log did not move writes anything; if a round after the head moved
    writes more than one point a folded table whose list end the head passed, a point for a table whose list already
    ends at the head, more than one worker job for them, or a job handed or writing more than each table's point: its
    work is one small file a table, whatever the log holds. 40 tables, a log of 100,000 records of a table no fold here
    lists.

    WHY counts, not CPU: this once held the job's CPU under a tenth of the night's yardstick in the same worker, a
    ratio of two timings that failed once on the shared test pool and passed alone. The job's work is what it is
    handed and what it writes (``delta_list._record_reach_job``: a loop over its reaches, one file each), so both are
    pinned exactly here: nothing of the log's 100,000 records reaches it, and it writes the 40 points' bytes and no
    others."""
    tables = tuple(f"t{n:02d}" for n in range(_NIGHT_TABLES))
    log = _Log()
    folds = await _started(tmp_path, log, workers, tables)
    first = await _told(folds, log, tmp_path, tables[0], "w0001")
    files = await asyncio.to_thread(_records_files, tmp_path, tables)
    # the database is quiet: rounds with no commit, the log's head where it was. Nothing is written
    for _ in range(3):
        since = len(workers.ran)
        await _list_round(folds, tables[1])
        assert workers.reach_jobs(since) == [], "the head did not move: no point recorded"
        assert await asyncio.to_thread(_records_files, tmp_path, tables) == files, "a quiet database wrote to a list"
    # the night moves the log on: every folded table's list end is now behind the head
    log.others(_NIGHT_RECORDS)
    since = len(workers.ran)
    await _list_round(folds, tables[1])
    jobs = workers.reach_jobs(since)
    assert len(jobs) == 1, "one job a round, whatever the tables"
    written = {
        path: body
        for path, body in (await asyncio.to_thread(_records_files, tmp_path, tables)).items()
        if files.get(path) != body
    }
    head = f"{_INC}:{log.seq}"
    assert set(written) == {str(_reach_path(tmp_path, name).relative_to(tmp_path)) for name in tables}
    for name in tables:
        body = json.loads(await asyncio.to_thread(_reach_path(tmp_path, name).read_bytes))
        assert body["reached"] == head and body["position"] == (1 if name == tables[0] else 0), (name, body)
    ((args, answer),) = jobs
    points = tuple((name, _INC, head, 1 if name == tables[0] else 0) for name in tables)
    assert args == (str(tmp_path), points), "the job is handed each table's point alone, nothing of the log"
    assert answer == tuple((name, _reach_path(tmp_path, name).stat().st_size) for name in tables), (
        "the job writes each table's point, its bytes the file's, and nothing more"
    )
    # a commit: the head is that commit's record, whose own list now ends there; every other table's point moves
    files = await asyncio.to_thread(_records_files, tmp_path, tables)
    since = len(workers.ran)
    last = await _told(folds, log, tmp_path, tables[2], "w0002")
    assert len(workers.reach_jobs(since)) == 1
    moved = {
        path
        for path, body in (await asyncio.to_thread(_records_files, tmp_path, tables)).items()
        if files.get(path) != body
    }
    blocks = {str((tmp_path / tables[2] / "records" / _INC / "0.json").relative_to(tmp_path))}
    assert moved == blocks | {
        str(_reach_path(tmp_path, name).relative_to(tmp_path)) for name in tables if name != tables[2]
    }, "the committed table's list ends at the head by its entry: no point for it"
    assert json.loads(await asyncio.to_thread(_reach_path(tmp_path, tables[0]).read_bytes))["reached"] == last
    assert first != last
    await folds.close()


async def test_each_holding_reads_each_table_s_list_head_once_and_a_list_round_reads_none_at_night_size(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a list round reads any table's list head from the volume (it holds each list in memory within a
    holding), or if a new holding does not read each table's head again, once, by name: another holding (another pod on
    the volume) may have added to the list since, and a writer trusting its old position numbered a record where the
    other's entry stood, refused every round (dev, two pods on one volume). 40 tables, a log of 100,000 records of a
    table no fold here lists."""
    tables = tuple(f"t{n:02d}" for n in range(_NIGHT_TABLES))
    log = _Log()
    folds = await _started(tmp_path, log, workers, tables)
    assert workers.head_reads(0) == sorted(tables), "the first holding: one head read a table"
    since = len(workers.ran)
    await _told(folds, log, tmp_path, tables[0], "w0001")
    log.others(_NIGHT_RECORDS)
    await _list_round(folds, tables[1])
    assert workers.head_reads(since) == [], "a list round within the holding reads no list head"
    since = len(workers.ran)
    await folds.start(_NoL3(), log, changes=log, version=6)
    await folds.wait()
    assert workers.head_reads(since) == sorted(tables), "the next holding: one head read a table, by name"
    since = len(workers.ran)
    await _told(folds, log, tmp_path, tables[2], "w0002")
    await _list_round(folds, tables[1])
    assert workers.head_reads(since) == [], "and none on its later rounds"
    await folds.close()


# --- never a guess ----------------------------------------------------------------------------------------------------


async def test_a_table_whose_records_may_have_left_the_log_unheard_gets_no_point_and_its_reader_is_told_as_before(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if the fold records a point past a span whose records may have left the log before any walk heard them
    (its writer down past the log's retention, the table's every record gone, so its generation reads ``:0``), or the
    reader of that span is answered anything but ``list_behind_log``; and once the table is written again, the span is
    the list's gap, as before."""
    log = _Log()
    folds = await _started(tmp_path, log, workers, (_QUIET, _BUSY))
    quiet = await _told(folds, log, tmp_path, _QUIET, "w0001")
    busy = await _told(folds, log, tmp_path, _BUSY, "w0002")
    point = json.loads(await asyncio.to_thread(_reach_path(tmp_path, _QUIET).read_bytes))["reached"]
    assert point == busy
    await folds.close()
    unheard = log.commit(_QUIET, _save(tmp_path, _QUIET, "w0003"))  # the writer is down: no walk hears it
    log.others(5)
    log.age_out()
    head = f"{_INC}:{log.seq}"
    # a later writer's fulls already hold every change (its recoveries): the start owes nothing of L3
    again = await _started(tmp_path, log, workers, (_QUIET, _BUSY), version=9, at=head)
    await _list_round(again, _BUSY)
    assert json.loads(await asyncio.to_thread(_reach_path(tmp_path, _QUIET).read_bytes))["reached"] == point, (
        "no point past the unheard span"
    )
    behind = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), head)
    assert (behind.span.outcome, behind.span.reason) == ("incomplete", "list_behind_log")
    assert unheard != head
    written = await _told(again, log, tmp_path, _QUIET, "w0004")
    gap = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), written)
    assert (gap.span.outcome, gap.span.reason) == ("incomplete", "list_gap")
    await again.close()


async def test_a_range_the_log_let_go_after_the_point_is_a_real_loss_typed_as_before(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a reader whose range runs past the recorded point, into records the log no longer holds and the list
    has not listed, is answered complete or anything but ``list_behind_log``: the point is trusted, never stretched."""
    log = _Log()
    folds = await _started(tmp_path, log, workers, (_QUIET, _BUSY))
    quiet = await _told(folds, log, tmp_path, _QUIET, "w0001")
    busy = await _told(folds, log, tmp_path, _BUSY, "w0002")
    await folds.close()
    log.commit(_QUIET, _save(tmp_path, _QUIET, "w0003"))
    log.others(2)
    log.age_out()
    lost = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), f"{_INC}:{log.seq}")
    assert (lost.span.outcome, lost.span.reason) == ("incomplete", "list_behind_log")
    assert log.walks[-1] == (_QUIET, busy, f"{_INC}:{log.seq}")


# --- rolling upgrade --------------------------------------------------------------------------------------------------


async def test_a_list_an_older_fold_wrote_reads_as_before_and_an_older_reader_never_sees_the_point(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a reader of a list with no recorded point (written by a fold built before it) answers other than
    before (``list_behind_log`` once the log let go of the list's end), or if recording a point changes a byte of the
    list's blocks or what the list's head reads (an older reader reads only those)."""

    def older_fold_s_list(root: Path) -> tuple[_Log, str]:
        log = _Log()
        token = log.commit(_QUIET, f"{_QUIET}/v1-a1.arrow")
        as_the_pool(append_delta_list_job, str(root), _QUIET, _INC, f"{_INC}:0", (delta_list_entry(1, log.records[1]),))
        log.others(4)
        return log, token

    old_root = tmp_path / "older"
    log, token = older_fold_s_list(old_root)
    head_token = f"{_INC}:{log.seq}"
    held = await _range(log, old_root, workers, _QUIET, DeltaListPosition(token, 1), head_token)
    assert held.span.outcome == "complete" and log.walks == [(_QUIET, token, head_token)], "the log walked, as before"
    log.age_out()
    old = await _range(log, old_root, workers, _QUIET, DeltaListPosition(token, 1), head_token)
    assert (old.span.outcome, old.span.reason) == ("incomplete", "list_behind_log")
    # a new fold over an older fold's list records its point: the blocks and the head an older reader reads are unchanged
    new_root = tmp_path / "newer"
    log, token = older_fold_s_list(new_root)
    blocks = await asyncio.to_thread(_records_files, new_root, (_QUIET,))
    head = as_the_pool(delta_list_head_job, str(new_root), _QUIET, _INC)
    folds = await _started(new_root, log, workers, (_QUIET, _BUSY), version=6, at=f"{_INC}:{log.seq}")
    await _told(folds, log, new_root, _BUSY, "w0001")
    assert _reach_path(new_root, _QUIET).is_file()
    after = await asyncio.to_thread(_records_files, new_root, (_QUIET,))
    assert {path: body for path, body in after.items() if not path.endswith("reached.json")} == blocks
    assert as_the_pool(delta_list_head_job, str(new_root), _QUIET, _INC) == head
    await folds.close()


class _Here(ProcessWorkers):
    """the reader's workers, every job run on the test's own thread (the pool's ``inline``, its plain-data checks kept),
    so a step put between the job's two reads runs inside the job, exactly where the writer's can land."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test delta list reach, here")

    async def run_costed(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> tuple[Any, JobCost]:
        return await super().run_costed(job, *args, inline=True)


def _writer_between_the_reads(monkeypatch: pytest.MonkeyPatch, write: Callable[[], None]) -> list[str]:
    """``write`` runs once, just before the reader's first read of the writer's reach file (``reached.json``, one small
    file read by name): after its read of the list's blocks, as a writer on another worker lands there. The file is
    then read as the code reads it. Answers the reads of the reach file, in order, each named by when it came (``after
    the writer``)."""
    real = Path.read_bytes
    reads: list[str] = []

    def between(path: Path) -> bytes:
        if path.name == "reached.json":
            if not reads:
                write()
            reads.append("after the writer")
        return real(path)

    monkeypatch.setattr(Path, "read_bytes", between)
    return reads


def _quiet_list_then_a_round_between_the_reads(root: Path) -> tuple[_Log, str, Callable[[], None]]:
    """a quiet table listed at position 1, its point recorded past it; then the writer's next round, ready to run: a
    record of the table and the log moved on, written as the fold writes them (its entry, then its point,
    ``DeltaFolds._advance_list`` then ``_record_reaches``). Retention has let go of the list's old end, not the new
    record. Answers the log, the reader's token, and the round."""
    log = _Log()
    token = log.commit(_QUIET, f"{_QUIET}/v1-a1.arrow")
    as_the_pool(append_delta_list_job, str(root), _QUIET, _INC, f"{_INC}:0", (delta_list_entry(1, log.records[1]),))
    log.others(4)
    _write_point(root, _QUIET, f"{_INC}:{log.seq}", 1)
    old_head = log.seq
    late = log.commit(_QUIET, f"{_QUIET}/v2-a2.arrow")
    log.others(2)
    log.age_out(through=old_head)  # the list's old end (and its old point) left the log; the new record is held

    def round_() -> None:
        entry = delta_list_entry(2, log.records[int(late.rpartition(":")[2])])
        as_the_pool(append_delta_list_job, str(root), _QUIET, _INC, f"{_INC}:0", (entry,))
        _write_point(root, _QUIET, f"{_INC}:{log.seq}", 2)

    return log, token, round_


async def test_a_reader_that_sees_the_list_before_a_round_and_its_point_after_reads_the_round_s_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reader whose read of the list's blocks came before the writer's round and whose read of the point
    came after it (the point names an entry this reader's blocks did not hold) is answered ``list_behind_log``, final,
    though the round's entry is on the volume: it reads the list's tail again, once, by block number, and reads on.
    (Replay 1209b, Cause B: a cut's keyed read alternated between read and ``list_behind_log`` on one unchanged
    position, each failure right after new records.)"""
    log, token, round_ = _quiet_list_then_a_round_between_the_reads(tmp_path)
    head = f"{_INC}:{log.seq}"
    here = _Here()
    try:
        reads = _writer_between_the_reads(monkeypatch, round_)
        raced = await _range(log, tmp_path, here, _QUIET, DeltaListPosition(token, 1), head)
        assert reads, "the reader read the point after the writer's round"
        assert (raced.span.outcome, raced.span.reason) == ("complete", None), raced.span
        assert [(r.token, r.position) for r in raced.span.records] == [(f"{_INC}:6", 2)]
        assert raced.reached == DeltaListPosition(head, 2)
        assert log.walks == [], "the list holds the table through the point: no walk"
        # the same read with the round already on the volume: the same answer
        again = await _range(log, tmp_path, here, _QUIET, DeltaListPosition(token, 1), head)
        assert (again.span, again.reached) == (raced.span, raced.reached)
    finally:
        await here.close()


async def test_a_token_adopted_while_a_round_lands_between_the_head_and_the_point_is_placed_from_the_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a token-only position is answered ``list_behind_log`` when the writer's round landed between the
    reader's read of the list's newest entry and its read of the point: the head is read again, once, and the token is
    placed from the point, with no walk."""
    log, _, round_ = _quiet_list_then_a_round_between_the_reads(tmp_path)
    head = f"{_INC}:{log.seq}"
    here = _Here()
    try:
        reads = _writer_between_the_reads(monkeypatch, round_)
        at = await delta_list_position(log, tmp_path, _QUIET, head, workers=here)
        assert reads, "the reader read the point after the writer's round"
        assert (at.position, at.reason) == (DeltaListPosition(head, 2), None)
        assert log.walks == []
    finally:
        await here.close()


async def test_a_point_ahead_of_the_list_the_reader_sees_is_not_trusted(tmp_path: Path, workers: _Counted) -> None:
    """Flips if a reader trusts a recorded point whose list position is past every entry it could read, its one more
    read of the list's tail included (a block written before the point but not visible to this reader yet): the range
    is read as if there were no point, ``list_behind_log``, final."""
    log = _Log()
    token = log.commit(_QUIET, f"{_QUIET}/v1-a1.arrow")
    as_the_pool(append_delta_list_job, str(tmp_path), _QUIET, _INC, f"{_INC}:0", (delta_list_entry(1, log.records[1]),))
    log.others(4)
    _write_point(tmp_path, _QUIET, f"{_INC}:{log.seq}", 2)
    log.age_out()
    seen = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(token, 1), f"{_INC}:{log.seq}")
    assert (seen.span.outcome, seen.span.reason) == ("incomplete", "list_behind_log")
    at = await delta_list_position(log, tmp_path, _QUIET, f"{_INC}:{log.seq}", workers=workers)
    assert (at.position, at.reason) == (None, "list_behind_log")


# --- a quiet table marked at the log's head, past the writer's reach (dev round 2's 612 stuck cuts) ------------------


async def _quiet_on_the_real_log(
    root: Path, client: FakeNatsClient
) -> tuple[EpochGenerationSource, EpochGenerationReader, str, str]:
    """a quiet table on 3tears' own epoch log (``EpochGenerationReader`` over the in-memory broker): its one record
    listed at position 1, then other tables' records, and the writer's reach recorded at the head of then (R), as its
    list round leaves it. Answers the source, the reader, the table's record and R."""
    source, reader = EpochGenerationSource(client), EpochGenerationReader(client)
    before = await source.current(_QUIET)
    own = await source.advance(_QUIET)
    change = await reader.change(_QUIET, own)
    assert change is not None
    incarnation = own.rpartition(":")[0]
    as_the_pool(append_delta_list_job, str(root), _QUIET, incarnation, before, (delta_list_entry(1, change),))
    for _ in range(3):
        reach = await source.advance(_BUSY)
    _reach_path(root, _QUIET, incarnation).write_text(json.dumps({"format": 1, "reached": reach, "position": 1}))
    return source, reader, own, reach


async def test_a_quiet_table_marked_at_the_log_s_head_past_the_writer_s_reach_is_known_and_nothing_moved(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a copy's mark of a QUIET table at the log's head (a full's token, or the first-sight quiet move at a
    pod's start: a record of ANOTHER table), past what the writer last recorded as reached, is answered
    ``list_behind_log``, final, though no record of the table lies after its list's end: the walk took the copy's mark
    for one of the table's own records and called it dropped. Nothing moved, so the range is known and empty, and a
    full's token there is placed at the list's end. (Dev round 2, 612 cuts stuck at start: marks 593523 / 593529, the
    writer's reach at most 593526.)"""
    source, reader, own, _reach = await _quiet_on_the_real_log(tmp_path, FakeNatsClient())
    for _ in range(3):
        head = await source.advance(_BUSY)
    quiet = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (quiet.span.outcome, quiet.span.reason) == ("complete", None), quiet.span
    assert quiet.span.records == () and quiet.reached == DeltaListPosition(head, 1)
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (DeltaListPosition(head, 1), None)


async def test_a_quiet_table_s_own_records_past_the_reach_are_answered_and_a_mark_at_its_own_record_reads_as_before(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if the table's own records between the writer's reach and the copy's mark (a head of another table's
    record) are dropped or misnumbered, or a mark that IS the table's own newest record reads any other way than
    before: complete, its records numbered on from the list's end."""
    source, reader, own, _reach = await _quiet_on_the_real_log(tmp_path, FakeNatsClient())
    late = [await source.advance(_QUIET) for _ in range(2)]
    head = await source.advance(_BUSY)
    moved = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert moved.span.outcome == "complete", moved.span
    assert [(r.token, r.position) for r in moved.span.records] == [(late[0], 2), (late[1], 3)]
    assert moved.reached == DeltaListPosition(head, 3)
    at_own = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), late[1])
    assert at_own.span.outcome == "complete" and [r.position for r in at_own.span.records] == [2, 3]
    assert at_own.reached == DeltaListPosition(late[1], 3)


async def test_a_quiet_table_whose_walk_the_log_s_retention_passed_is_still_list_behind_log_and_says_which_walk(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a quiet table's walk from the writer's reach, which the log's retention has passed (``aged_out``: a
    record of the table may have left unheard), is answered anything but ``list_behind_log``, final; or if the answer
    does not say the walk's own reason, where it started, where the list ended, the reach it trusted and where it was
    asked to reach (``detail``, what the reader's log line names)."""
    client = FakeNatsClient()
    source, reader, own, reach = await _quiet_on_the_real_log(tmp_path, client)
    head = ""
    for _ in range(3):
        head = await source.advance(_BUSY)
    # retention lets go of every record before the head: the walk's start among them
    client.change_log(EPOCH_CHANGES_BUCKET).age_out(int(head.rpartition(":")[2]) - 1)
    lost = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (lost.span.outcome, lost.span.reason, lost.reached) == ("incomplete", "list_behind_log", None)
    assert lost.detail is not None
    for said in ("aged_out", f"from {reach}", f"the list ends at {own}", f"trusted: {reach}", f"to {head}"):
        assert said in lost.detail, (said, lost.detail)
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (None, "list_behind_log")
    assert at.detail is not None and "aged_out" in at.detail and f"to {head}" in at.detail


class _TailLog(_Log):
    """the log as 3tears' own walk answers it (``EpochGenerationReader.changes_after``): a walk that ends before the
    position asked is ``record_dropped`` when the log still holds its start, ``aged_out`` when not. ``hidden``: records
    of the table the log's newest says are there that the walk does not find (a record really lost); as the real
    walk's chain tells it (each record names its key's previous one), a walk that finds a record of the table after a
    hidden one is not complete. ``other_resets``: resets of another database's table of the name, which the walk
    skips but names in ``EpochWalk.resets``. Counts the records each walk hands back (``handed``) and each newest read,
    by the tables it asked (``newest_reads``)."""

    def __init__(self) -> None:
        super().__init__()
        self.hidden: set[int] = set()
        self.other_resets: set[int] = set()
        self.handed = 0
        self.newest_reads: list[tuple[str, ...]] = []

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks.append((table_name, after, upto))
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        held = self.first <= low + 1
        found = tuple(
            record
            for seq, record in sorted(self.records.items())
            if held and low < seq <= high and record.table == table_name and seq not in self.hidden
        )
        self.handed += len(found)
        last = int(found[-1].token.rpartition(":")[2]) if found else low
        resets = tuple(sorted(seq for seq in self.other_resets if held and low < seq <= high))
        named = any(low < seq < last and self.records[seq].table == table_name for seq in self.hidden)
        complete = held and max(last, *resets, low) >= high and not named
        return EpochWalk(
            changes=found,
            complete=complete,
            first_missing=None if complete else f"{_INC}:{low + 1}",
            reason="record_dropped" if held else "aged_out",
            resets=resets,
        )

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        self.newest_reads.append(tuple(tables))
        return await super().newest_epochs(tables)


def _quiet_list(root: Path, log: _Log) -> tuple[str, str]:
    """a quiet table's one record listed at position 1, other tables' records after it, and the writer's reach at the
    head of then. Answers the table's record and the reach."""
    own = log.commit(_QUIET, f"{_QUIET}/v1-a1.arrow")
    as_the_pool(append_delta_list_job, str(root), _QUIET, _INC, f"{_INC}:0", (delta_list_entry(1, log.records[1]),))
    log.others(3)
    reach = f"{_INC}:{log.seq}"
    _write_point(root, _QUIET, reach, 1)
    return own, reach


async def test_a_record_of_the_table_the_walk_did_not_find_or_one_past_the_mark_stays_list_behind_log(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a walk that missed a record of the table the log says it holds (its newest, not found: a record really
    lost), or one whose table was written after the copy's mark over such a lost record (its newest past the mark: the
    second walk to it finds the later record naming the lost one), is answered complete: both stay
    ``list_behind_log``, final, as before. A mark at the table's own
    newest record reads as before, with no read beyond the walk."""
    log = _TailLog()
    own, _reach = _quiet_list(tmp_path, log)
    lost = log.commit(_QUIET, f"{_QUIET}/v2-a2.arrow")
    log.hidden.add(int(lost.rpartition(":")[2]))
    log.others(2)
    mark = f"{_INC}:{log.seq}"
    dropped = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), mark)
    assert (dropped.span.outcome, dropped.span.reason) == ("incomplete", "list_behind_log")
    assert dropped.detail is not None and "record_dropped" in dropped.detail
    log.hidden.clear()
    reads = len(log.newest_reads)
    at_own = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), lost)
    assert at_own.span.outcome == "complete" and [r.token for r in at_own.span.records] == [lost]
    assert len(log.newest_reads) == reads, "a walk that reached its mark reads nothing more"
    written_after = log.commit(_QUIET, f"{_QUIET}/v3-a3.arrow")
    log.hidden.add(int(lost.rpartition(":")[2]))
    past = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), mark)
    assert (past.span.outcome, past.span.reason) == ("incomplete", "list_behind_log")
    assert written_after != mark


async def test_a_quiet_table_s_range_at_night_size_reads_no_record_of_the_log_and_one_newest_record(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a quiet table's range from the writer's reach to a mark at the head of a night's log (100,000 records
    of other tables) reads more than change-sized work: the walk hands back no record (the table has none there), and
    the judgement reads the log's newest record of the one table once (the log's state, then one record a key); the
    log's state once more only when the log holds none of the table. Nothing scales with the log."""
    log = _TailLog()
    own, reach = _quiet_list(tmp_path, log)
    log.others(_NIGHT_RECORDS)
    head = f"{_INC}:{log.seq}"
    quiet = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (quiet.span.outcome, quiet.span.records, quiet.reached) == ("complete", (), DeltaListPosition(head, 1))
    assert log.walks == [(_QUIET, reach, head)] and log.handed == 0
    assert log.newest_reads == [(_QUIET,)], "one read of the table's newest record, no front read: the log holds it"
    # the table's record left the log by its front, which has not passed the walk's start: one more state read
    log.age_out(through=int(own.rpartition(":")[2]))
    log.walks.clear()
    log.newest_reads.clear()
    again = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (again.span.outcome, again.reached) == ("complete", DeltaListPosition(head, 1))
    assert log.handed == 0 and log.newest_reads == [(_QUIET,), ()], "the front read once more, after the newest"


# --- a quiet mark, then a later write (cobalt dev replay 2026-12-12: 208 cuts refused in one move) -------------------


def _count(token: str) -> int:
    return int(token.rpartition(":")[2])


async def test_a_quiet_table_marked_at_the_head_and_written_again_before_the_read_is_known_and_nothing_moved(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a copy's mark of a QUIET table at the log's head (H, a record of another table), past the writer's
    reach, is answered ``list_behind_log`` because the table was written again after H before the read (its newest
    record past the mark): nothing of the table lies between the reach and H, so the range is complete, empty, and
    reached at H. Fails on the code before it (dev replay 2026-12-12: reach 704241, mark 704263, the table's next
    record 704269; 208 cuts refused in one move)."""
    source, reader, own, reach = await _quiet_on_the_real_log(tmp_path, FakeNatsClient())
    head = ""
    for _ in range(3):
        head = await source.advance(_BUSY)
    for _ in range(5):
        await source.advance(_BUSY)
    later = await source.advance(_QUIET)
    assert _count(later) == _count(head) + 6 and _count(reach) < _count(head)
    quiet = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (quiet.span.outcome, quiet.span.reason) == ("complete", None), (quiet.span, quiet.detail)
    assert quiet.span.records == () and quiet.reached == DeltaListPosition(head, 1)
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (DeltaListPosition(head, 1), None)


async def test_a_record_of_the_table_lost_before_the_mark_and_named_by_its_later_write_stays_list_behind_log(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a record of the table between the writer's reach and the copy's mark that the log no longer holds is
    passed over because the table's newest record lies past the mark: the later record names it (the chain), so the
    second walk is not complete and the range stays ``list_behind_log``, final."""
    client = FakeNatsClient()
    source, reader, own, _reach = await _quiet_on_the_real_log(tmp_path, client)
    lost = await source.advance(_QUIET)
    head = ""
    for _ in range(3):
        head = await source.advance(_BUSY)
    await source.advance(_QUIET)
    log = client.change_log(EPOCH_CHANGES_BUCKET)
    entry = await log.at(_count(lost))
    assert entry is not None
    await log.remove_through(entry.key, _count(lost))
    dropped = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (dropped.span.outcome, dropped.span.reason) == ("incomplete", "list_behind_log"), dropped.span
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (None, "list_behind_log")


async def test_a_reset_of_the_table_after_the_mark_stays_list_behind_log(tmp_path: Path, workers: _Counted) -> None:
    """Flips if the table's later record is a reset and the range is answered complete: the reset's rollup removed the
    table's record between the reach and the mark, and nothing names it, so only the reset says it may be gone.
    ``list_behind_log``, final."""
    client = FakeNatsClient()
    source, reader, own, _reach = await _quiet_on_the_real_log(tmp_path, client)
    lost = await source.advance(_QUIET)
    head = ""
    for _ in range(3):
        head = await source.advance(_BUSY)
    log = client.change_log(EPOCH_CHANGES_BUCKET)
    await log.raise_bound(1 << 30, rollups=True)
    await source.advance_with_change(_QUIET, None, reason=RESET_REASON)
    assert await log.at(_count(lost)) is None, "the reset's rollup removed the record before the mark"
    reset = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (reset.span.outcome, reset.span.reason) == ("incomplete", "list_behind_log"), reset.span
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (None, "list_behind_log")


async def test_another_database_s_reset_the_walk_skips_stays_list_behind_log(tmp_path: Path, workers: _Counted) -> None:
    """Flips if a reset of another database's table of the name (skipped by the walk, its rollup removing this
    database's records of the key all the same) between the mark and the table's later record is passed over: the
    walk names it in ``EpochWalk.resets``, and the range stays ``list_behind_log``, final."""
    log = _TailLog()
    own, _reach = _quiet_list(tmp_path, log)
    log.others(2)
    mark = f"{_INC}:{log.seq}"
    log.others(1)
    log.other_resets.add(log.seq)
    log.commit(_QUIET, f"{_QUIET}/v2-a2.arrow")
    other = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), mark)
    assert (other.span.outcome, other.span.reason) == ("incomplete", "list_behind_log")


class _WrittenDuringTheWalk(_TailLog):
    """the table written once more while the second walk reads (a reset past its end, say): appended as that walk
    is answered."""

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        walk = await super().changes_after(table_name, after, upto)
        if len(self.walks) == 2:
            self.commit(_QUIET, f"{_QUIET}/v9-a9.arrow")
        return walk


async def test_a_write_of_the_table_while_the_second_walk_reads_stays_list_behind_log(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a record of the table appended after the newest read (a reset's rollup among the possibilities) is not
    seen by the read after the walk: the table's newest moved, so the walk vouches for nothing, ``list_behind_log``."""
    log = _WrittenDuringTheWalk()
    own, _reach = _quiet_list(tmp_path, log)
    log.others(2)
    mark = f"{_INC}:{log.seq}"
    log.others(5)
    log.commit(_QUIET, f"{_QUIET}/v2-a2.arrow")
    moved = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), mark)
    assert (moved.span.outcome, moved.span.reason) == ("incomplete", "list_behind_log")
    assert log.newest_reads == [(_QUIET,), (_QUIET,)], "the table's newest read again after the walk"


async def test_the_second_walk_at_night_size_reads_only_the_table_s_own_records_since_the_pin(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if the walk past a quiet mark to the table's later record reads more than change-sized work at night
    size (100,000 records of other tables between the reach and the mark): the two walks hand back only the table's
    own record past the mark, the table's newest is read twice by key (before the walk and after), and nothing
    scales with the log."""
    log = _TailLog()
    own, reach = _quiet_list(tmp_path, log)
    log.others(_NIGHT_RECORDS)
    head = f"{_INC}:{log.seq}"
    log.others(5)
    later = log.commit(_QUIET, f"{_QUIET}/v2-a2.arrow")
    quiet = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (quiet.span.outcome, quiet.span.records, quiet.reached) == ("complete", (), DeltaListPosition(head, 1))
    assert log.walks == [(_QUIET, reach, head), (_QUIET, reach, later)]
    assert log.handed == 1, "only the table's own record past the mark"
    assert log.newest_reads == [(_QUIET,), (_QUIET,)]


# --- the second walk bounded (cobalt dev 2026-12-16 11:35:39Z: an idle writer's reach a night behind) -----------------

#: the night's quiet-time cleanup records of the table between an idle writer's reach and the head (cobalt dev
#: 2026-12-16: :945032 to :1050406), the floor they were worked out against, and the longest second walk run
_NIGHT_CLEANUP = 105_374
_CLEANUP_FLOOR = 7
_WALKED_SPAN = 4096


def _cleanup(log: _Log, count: int) -> None:
    """``count`` quiet-time cleanup records of the quiet table, each its own log sequence (built as the log reads them
    back, unvalidated: a night of them)."""
    for _ in range(count):
        log.seq += 1
        token = f"{_INC}:{log.seq}"
        log.records[log.seq] = EpochChange.model_construct(table=_QUIET, token=token, cleanup_floor=_CLEANUP_FLOOR)


async def test_the_second_walk_over_a_night_of_the_table_s_records_is_never_run_and_waits_for_the_list(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a copy's quiet mark past an idle writer's reach, the table written again after it by a night of
    quiet-time cleanup (105,374 records, cobalt dev 2026-12-16: reach :945032 to head :1050406, ~64 MiB a pod over
    NATS, NATS' slow-consumer limit tripped on both pods at 11:35:39Z), is vouched by walking the table's records from
    the reach to its newest: the reader's range, its list place and the writer's own read past a full's floor
    (``delta_list_past``) each read the table's newest by key once and walk nothing past the first walk, and are told
    to wait (``list_not_reached``, a wait every list reader takes, never final), saying why. Fails on the code before
    it: the second walk hands back 105,374 records."""
    log = _TailLog()
    own, reach = _quiet_list(tmp_path, log)
    log.others(2)
    mark = f"{_INC}:{log.seq}"
    await asyncio.to_thread(_cleanup, log, _NIGHT_CLEANUP)
    waits = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), mark)
    assert log.handed == 0, f"the reader's range pulled {log.handed:,} log records to vouch a quiet mark"
    assert (waits.span.outcome, waits.span.reason) == ("incomplete", LIST_NOT_REACHED), (waits.span, waits.detail)
    assert waits.detail is not None and "writer's next list round" in waits.detail, waits.detail
    assert delta_range_keys(waits.span, {}).outcome == "wait", "a list reader waits on it, never a full"
    assert log.walks == [(_QUIET, reach, mark)] and log.newest_reads == [(_QUIET,)]
    at = await delta_list_position(log, tmp_path, _QUIET, mark, workers=workers)
    assert (at.position, at.reason) == (None, LIST_NOT_REACHED)
    past = await delta_list_past(log, tmp_path, _QUIET, own, mark, workers=workers)
    assert (past.complete, past.reason) == (False, LIST_NOT_REACHED)
    assert log.handed == 0, f"the list's reads pulled {log.handed:,} log records to vouch a quiet mark"


async def test_a_second_walk_that_reads_the_first_walk_s_records_again_past_the_bound_waits(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if a second walk that reads the first walk's records again is run past the bound: the first walk handed
    back more than ``_WALKED_SPAN`` records of the table between the reach and the mark, the table written once just
    past the mark; the range waits (``list_not_reached``) and nothing is walked twice. Fails on the code before it: the
    first walk's records read once more."""
    log = _TailLog()
    own, _reach = _quiet_list(tmp_path, log)
    await asyncio.to_thread(_cleanup, log, _WALKED_SPAN)
    log.others(2)
    mark = f"{_INC}:{log.seq}"
    log.commit(_QUIET, f"{_QUIET}/v2-a2.arrow")
    waits = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), mark)
    assert (waits.span.outcome, waits.span.reason) == ("incomplete", LIST_NOT_REACHED), waits.span
    assert log.handed == _WALKED_SPAN, f"{log.handed:,} records handed: the first walk's {_WALKED_SPAN:,} alone"
    assert len(log.walks) == 1


async def test_a_wait_for_the_list_ends_at_the_writer_s_next_list_round_with_no_walk(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if what releases ``list_not_reached`` does not: the writer, idle while its table was written again far
    past the copy's quiet mark, runs its next list round (it lists the table to its generation, past the mark), and
    the same range read is then complete, empty and reached at the mark from the list alone, with no walk of the
    log."""
    log = _TailLog()
    folds = await _started(tmp_path, log, workers, (_QUIET, _BUSY))
    quiet = await _told(folds, log, tmp_path, _QUIET, "w0001")
    await _told(folds, log, tmp_path, _BUSY, "w0002")
    await folds.close()  # the writer idle: its reach stays where it was
    log.others(2)
    mark = f"{_INC}:{log.seq}"
    log.others(_WALKED_SPAN)
    log.commit(_QUIET, _save(tmp_path, _QUIET, "hub0003", version=6))
    head = f"{_INC}:{log.seq}"
    waits = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), mark)
    assert (waits.span.outcome, waits.span.reason) == ("incomplete", LIST_NOT_REACHED), waits.span
    again = await _started(tmp_path, log, workers, (_QUIET, _BUSY), version=9, at=head)
    await _list_round(again, _BUSY)
    log.walks.clear()
    read = await _range(log, tmp_path, workers, _QUIET, DeltaListPosition(quiet, 1), mark)
    assert (read.span.outcome, read.span.reason) == ("complete", None), (read.span, read.detail)
    assert read.span.records == () and read.reached == DeltaListPosition(mark, 1)
    assert log.walks == [], "the list holds the table past the mark: no walk"
    await again.close()


# --- another database's record of the table's name past the writer's reach (cobalt dev pod roll, 2026-12-12) ---------


async def _quiet_of_two_databases(
    root: Path, client: FakeNatsClient
) -> tuple[EpochGenerationSource, EpochGenerationSource, EpochGenerationReader, str, str]:
    """a quiet table of this database ("ours") on 3tears' own epoch log, listed and reached as
    :func:`_quiet_on_the_real_log` leaves it, beside another database ("theirs") writing a table of the same name.
    Answers our source, theirs, our reader, our record and the reach."""
    source, reader = EpochGenerationSource(client, database="ours"), EpochGenerationReader(client, database="ours")
    theirs = EpochGenerationSource(client, database="theirs")
    before = await source.current(_QUIET)
    own = await source.advance(_QUIET)
    change = await reader.change(_QUIET, own)
    assert change is not None
    incarnation = own.rpartition(":")[0]
    as_the_pool(append_delta_list_job, str(root), _QUIET, incarnation, before, (delta_list_entry(1, change),))
    reach = ""
    for _ in range(3):
        reach = await source.advance(_BUSY)
    _reach_path(root, _QUIET, incarnation).write_text(json.dumps({"format": 1, "reached": reach, "position": 1}))
    return source, theirs, reader, own, reach


async def test_another_database_s_record_of_the_name_past_the_reach_is_read_and_the_quiet_range_is_known(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if another database's record of the quiet table's name between the writer's reach and the copy's mark
    (the walk reads and skips it; the log's newest record of the table's keys is it) makes the range
    ``list_behind_log``: nothing of this database lies there, so it is complete, empty, and reached at the mark. Fails
    on the code before it (cobalt dev pod roll 2026-12-12: reach 712000, marks 712148, every report's cuts refused
    "record_dropped ... first missing 712001", County Comparison's 51 among them)."""
    source, theirs, reader, own, _reach = await _quiet_of_two_databases(tmp_path, FakeNatsClient())
    await theirs.advance(_QUIET)
    head = await source.advance(_BUSY)
    quiet = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (quiet.span.outcome, quiet.span.reason) == ("complete", None), (quiet.span, quiet.detail)
    assert quiet.span.records == () and quiet.reached == DeltaListPosition(head, 1)
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (DeltaListPosition(head, 1), None)


async def test_another_database_s_reset_of_the_name_past_the_reach_stays_list_behind_log(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if another database's RESET of the table's name between the reach and the mark is counted as read: its
    rollup removes this database's older records of the key too, so nothing is vouched past it and the range stays
    ``list_behind_log``, final."""
    client = FakeNatsClient()
    source, theirs, reader, own, _reach = await _quiet_of_two_databases(tmp_path, client)
    await client.change_log(EPOCH_CHANGES_BUCKET).raise_bound(1 << 30, rollups=True)
    await theirs.advance_with_change(_QUIET, None, reason=RESET_REASON)
    head = await source.advance(_BUSY)
    reset = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (reset.span.outcome, reset.span.reason) == ("incomplete", "list_behind_log"), reset.span
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (None, "list_behind_log")


async def test_a_record_of_ours_in_the_gap_is_never_vouched_by_another_database_s_later_record(
    tmp_path: Path, workers: _Counted
) -> None:
    """Flips if another database's record of the name lets a record of THIS database in the gap pass unread: one the
    walk finds is answered among the range's records (numbered on, never vouched empty); one the log no longer holds,
    named by the other database's later record of the key (the chain), stays ``list_behind_log``, final. The fix
    never calls a real miss of ours quiet."""
    client = FakeNatsClient()
    source, theirs, reader, own, _reach = await _quiet_of_two_databases(tmp_path, client)
    ours = await source.advance(_QUIET)
    await theirs.advance(_QUIET)
    head = await source.advance(_BUSY)
    held = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert held.span.outcome == "complete", (held.span, held.detail)
    assert [(r.token, r.position) for r in held.span.records] == [(ours, 2)]
    assert held.reached == DeltaListPosition(head, 2)
    log = client.change_log(EPOCH_CHANGES_BUCKET)
    entry = await log.at(_count(ours))
    assert entry is not None
    await log.remove_through(entry.key, _count(ours))
    lost = await _range(reader, tmp_path, workers, _QUIET, DeltaListPosition(own, 1), head)
    assert (lost.span.outcome, lost.span.reason) == ("incomplete", "list_behind_log"), lost.span
    at = await delta_list_position(reader, tmp_path, _QUIET, head, workers=workers)
    assert (at.position, at.reason) == (None, "list_behind_log")
