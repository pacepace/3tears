"""What moved for a cut, from the writer's delta files (``moved_keys``): real delta files written by 3tears' own
writer, a fake epoch log as 3tears' own range-read tests keep one, folded into 3tears' durable delta list by its own
list writer, and the read run in a real worker process.

The contract: the work is the list blocks, the files in the range and the key rows they hold, never the table; the
range is read from the list by the cut's list position, and the cut's new position is its token and list place;
several commits coalesce to distinct keys, each under its scope's cut; unscoped rows and shared tables go to their own
cuts; a delete and a prefix clear are carried; an unconfirmed record stops the range at the last confirmed position,
unless its file was confirmed from L3; a range the list cannot give *yet* (a passing reason: a record the log does not
hold yet) stops at the last position the list holds, and the next pass reads on; a range the list can never give (by
its final reason, never an age) or a record that cannot name its keys (3tears' ``delta_range_keys``: a reset, a file
recreated in part) makes that table's keys unknown, and no other's; a file recreated whole is taken as the original; a
file that cannot be read is asked for by name and read on the next pass, its keys unknown only when the writer says it
will never be rebuilt; a commit too big to list is known from its file, and quiet-time cleanup's record is skipped.
"""

from __future__ import annotations

import asyncio

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pytest
from threetears.core.arrow_keys import PREFIX_WIDTH
from threetears.core.backends.broker_generation import named_copy_prefixes
from threetears.core.backends.protocol import DurableStore, FileLoad, LoadFile, LoadResult
from threetears.core.collections.delta_files import LoadDelta, TableDelta, write_delta_file
from threetears.core.collections.delta_list import (
    DeltaListPosition,
    append_delta_list_job,
    delta_list_entry,
    delta_list_gap,
)
from threetears.core.collections.epoch_change import (
    LIST_NOT_STARTED,
    LOG_RESTORING,
    OWED_KEYS,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochQuiet,
    EpochWalk,
    LogRestoring,
)
from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
    rail_arrow_types,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore

from packages.core.tests.durable_support import ConnOnlyPool

from threetears.core.collections.moved_keys import (
    CUT_COLUMN,
    EVERY_CUT,
    EVERY_SCOPE_CUT,
    STOPPED_FILE_UNREAD,
    STOPPED_OWED,
    STOPPED_UNCONFIRMED,
    KeysVerdict,
    MovedKeys,
    CutRule,
    MovedSource,
    clears_of_cut,
    moved_keys,
    position_text,
)

_INC: Final = "inc"
#: the cut a key of no scope, or of the scope ``US``, is filed under; a shared table's keys go to ``shared``
_UNSCOPED: Final = "US"
_SHARED: Final = "shared"
_RULE: Final = CutRule(unscoped=_UNSCOPED, shared=_SHARED)
_SCOPE: Final = "scope_code"
_RESULTS: Final = "results"
_RACES: Final = "located"
_BINS: Final = "bins"

_RESULT_COLUMNS: Final = (
    Column(name=_SCOPE, column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="amount", column_type=BIGINT_TYPE),
)
_RACE_COLUMNS: Final = (
    Column(name="item_key", column_type=STRING_TYPE),
    Column(name=_SCOPE, column_type=STRING_TYPE),
    Column(name="amount", column_type=BIGINT_TYPE),
)

RESULTS = MovedSource(table=_RESULTS, key=(_SCOPE, "geo_id"), scope_column=_SCOPE, cuts=_RULE)
RACES = MovedSource(table=_RACES, key=("item_key",), scope_column=_SCOPE, cuts=_RULE)
BINS = MovedSource(table=_BINS, key=(_SCOPE, "geo_id"), scope_column=_SCOPE, shared=True, cuts=_RULE)

#: night size: a table of about a million rows across 51 scopes
_NIGHT_ROWS: Final = 1_000_000
_SCOPES: Final = tuple(f"S{n:02d}" for n in range(50)) + ("VA",)


class _Log:
    """an epoch log keeping every table's records at one sequence, its oldest ``first`` held (as
    ``test_delta_file_reads._Log`` in 3tears), and the writer's fold of them into each table's durable delta list
    (:meth:`fold`, with 3tears' own list writer)."""

    def __init__(self) -> None:
        self.records: dict[int, EpochChange] = {}
        self.seq = 0
        self.first = 1
        self.walks: list[tuple[str, str, str]] = []
        #: per table: the last sequence folded into its list, and its last list position
        self.folded: dict[str, tuple[int, int]] = {}
        #: each folded record's list position, by its token
        self.places: dict[str, int] = {}
        #: the sequences whose record the log does not hold yet (written, not yet readable): a walk of its table over
        #: one is not complete (``record_missing``), and the fold lists nothing of its table from one on, as 3tears'
        #: fold waits on it
        self.missing: set[int] = set()

    def head(self) -> str:
        return f"{_INC}:{self.seq}"

    def fold(
        self,
        root: Path,
        tables: Sequence[str] | None = None,
        *,
        upto: int | None = None,
        starts_after: int = 0,
        gap: int | None = None,
    ) -> None:
        """the writer's fold: each table's records not yet listed, up to ``upto``, added to its durable list as the
        fold adds them (``append_delta_list_job``); a list started after ``starts_after``; the record at ``gap`` written
        as a gap entry (its span not known), as a writer down past the log's retention writes one."""
        named = sorted({record.table for record in self.records.values()}) if tables is None else tables
        for table in named:
            last = self.seq if upto is None else upto
            held = [seq for seq in self.missing if self.records[seq].table == table]
            if held:
                # the fold's walk of the table is not complete past a record the log does not hold: it lists up to
                # the one before
                last = min(last, min(held) - 1)
            done, position = self.folded.get(table, (starts_after, 0))
            entries: list[Any] = []
            for seq in range(done + 1, last + 1):
                record = self.records.get(seq)
                if record is None or record.table != table:
                    continue
                position += 1
                if seq == gap:
                    entries.append(delta_list_gap(position, f"{_INC}:{done}", record.token))
                else:
                    entries.append(delta_list_entry(position, record))
                    self.places[record.token] = position
                done = seq
            append_delta_list_job(str(root), table, _INC, f"{_INC}:{starts_after}", entries)
            self.folded[table] = (last, position)

    def at(self, token: str) -> str:
        """a folded record's position as a cut records it: its token and list place (``cut_claims.position_text``)."""
        return position_text(DeltaListPosition(token=token, position=self.places[token]))

    def add(self, table: str, **fields: Any) -> str:
        self.seq += 1
        token = self.head()
        self.records[self.seq] = EpochChange(table=table, token=token, **fields)
        return token

    def commit(self, table: str, file: str) -> str:
        return self.add(table, rows=[ChangedRow(ids=["x"])], delta_file=file)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        seq = int(token.rpartition(":")[2])
        record = None if seq in self.missing else self.records.get(seq)
        return record if record is not None and record.table == table_name else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks.append((table_name, after, upto))
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        if self.first > low + 1:
            return EpochWalk(changes=(), complete=False, first_missing=f"{_INC}:{low + 1}", reason="aged_out")
        if any(low < seq <= high and self.records[seq].table == table_name for seq in self.missing):
            # as 3tears' log walk answers a record it does not find: not complete, the mark's next the first missing,
            # the walk's own reason (``record_missing``)
            return EpochWalk(changes=(), complete=False, first_missing=f"{_INC}:{low + 1}")
        changes = tuple(
            record
            for seq in range(low + 1, high + 1)
            if (record := self.records.get(seq)) is not None and record.table == table_name
        )
        return EpochWalk(changes=changes, complete=True)


def _results(
    rows: Sequence[tuple[str, int]],
    *,
    deletes: Sequence[tuple[str, int]] = (),
    clears: Sequence[dict[str, str]] = (),
) -> TableDelta:
    delta = TableDelta(name=_RESULTS, types=rail_arrow_types(_RESULT_COLUMNS), key=(_SCOPE, "geo_id"))
    if clears:
        delta.clears(clears)
    if rows:
        delta.arrow(
            pa.table(
                {
                    _SCOPE: pa.array([scope for scope, _ in rows], pa.string()),
                    "geo_id": pa.array([geo for _, geo in rows], pa.int64()),
                    "amount": pa.array([1] * len(rows), pa.int64()),
                }
            ),
            [_SCOPE, "geo_id", "amount"],
        )
    if deletes:
        delta.deletes(list(deletes))
    return delta


def _said(prefixes: pa.Table | None) -> tuple[dict[str, str], ...]:
    """typed cleared prefixes (``arrow_keys.prefix_table_schema``) as the columns each names and their values' text,
    for an assertion to read: the key's first ``width`` columns of each row, in order; none for None."""
    if prefixes is None:
        return ()
    key = [column for column in prefixes.column_names if column != PREFIX_WIDTH]
    return tuple({column: str(row[column]) for column in key[: row[PREFIX_WIDTH]]} for row in prefixes.to_pylist())


def _write(
    root: Path,
    delta: TableDelta,
    write: str,
    *,
    confirmed: bool = False,
    recreated: bool = False,
    partial: bool = False,
) -> str:
    at = datetime(2026, 12, 2, 3, 54, tzinfo=UTC) if recreated or partial else None
    return write_delta_file(root, delta, write, confirmed=confirmed, recreated_at=at, recreated_partial=partial)


@pytest.fixture
async def pool(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """one worker process over a shared store of its own."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    made = SharedArrowPool(
        store,
        workers=1,
        private_bytes=1 << 30,
        name="moved-keys-test",
        preload=("threetears.core.collections.moved_keys",),
    )
    yield made
    await made.close()


class _Asks:
    """the writer's side of a reader's named ask (3tears ``DeltaRecreateRequester.named_file``): each ask recorded and
    answered ``answer``; ``rebuild`` run first, as the writer writes the file back under its name. With no answer, an
    ask fails the test: nothing was to be asked."""

    def __init__(self, answer: str | None = None, rebuild: Callable[[], object] | None = None) -> None:
        self.answer = answer
        self.rebuild = rebuild
        self.asked: list[tuple[str, str, str]] = []

    async def named_file(self, table: str, file: str, token: str) -> str:
        self.asked.append((table, file, token))
        assert self.answer is not None, f"no file was to be asked for, and {file} of {table} at {token} was"
        if self.rebuild is not None:
            self.rebuild()
        return self.answer


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    """the process workers the durable lists' blocks are read in, as the pod's reader-file workers."""
    made = ProcessWorkers(workers=1, name="delta-list-test")
    yield made
    await made.close()


@pytest.fixture
def night(tmp_path: Path) -> tuple[_Log, Path]:
    """the night's load of the results table, a million rows across 51 scopes, committed and on the volume: set up
    off the event loop (a sync fixture), as the writer made it in its own process."""
    root = tmp_path / "delta"
    log = _Log()
    rows = [(_SCOPES[n % len(_SCOPES)], n) for n in range(_NIGHT_ROWS)]
    log.commit(_RESULTS, _write(root, _results(rows), "v1-night"))
    return log, root


async def _moved(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    log: _Log,
    root: Path,
    sources: Sequence[MovedSource],
    start: dict[str, str],
    *,
    fold: bool = True,
    asks: _Asks | None = None,
) -> MovedKeys:
    """the moves from ``start`` to the log's head; the writer's fold run first (``fold``), as it runs after each
    commit. No file is asked for unless ``asks`` is given (the default refuses any ask)."""
    if fold:
        log.fold(root)
    head = log.head()
    return await moved_keys(
        pool,
        log,
        sources,
        start,
        {source.table: head for source in sources},
        root,
        list_workers=lists,
        asks=_Asks() if asks is None else asks,
    )


def _keys(moved: MovedKeys, table: str, cut: str) -> list[tuple[Any, ...]]:
    rows = moved.tables[table].of_cut(cut)
    assert rows is not None
    return list(zip(*(rows[column].to_pylist() for column in moved.tables[table].source.key), strict=True))


def _close(moved: MovedKeys) -> None:
    if moved.segment is not None:
        moved.segment.close()


async def test_a_five_row_move_at_night_size_reads_only_the_commit_in_range(
    pool: SharedArrowPool, lists: ProcessWorkers, night: tuple[_Log, Path]
) -> None:
    """Flips if the read is the table's size and not the move's: the night's million-row load before the cut's
    position is in the log and on the volume, and a 5-row move in VA reads one file of 5 rows, its 5 keys under
    VA's cut alone. The range is read from the durable delta list by the cut's list position: one block."""
    log, root = night
    log.fold(root)
    start = log.at(log.head())
    moved_rows = [("VA", 10 + n) for n in range(5)]
    log.commit(_RESULTS, _write(root, _results(moved_rows), "v2-move"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        table = moved.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None
        assert moved.files_read == 1, "the commits in range, not the night's"
        assert moved.key_rows_read == 5, "the rows of the files in range"
        assert moved.list_blocks_read == 1, "the list block holding the range, by name"
        assert _keys(moved, _RESULTS, "VA") == [("VA", 10 + n) for n in range(5)]
        assert table.cuts().to_pylist() == ["VA"]
        assert table.reached == log.head() and table.stopped_by is None
        # what the cut records: the token reached and its place in the list
        assert table.reached_at == DeltaListPosition(token=log.head(), position=2)
        assert table.recorded == log.at(log.head())
    finally:
        _close(moved)


async def test_several_commits_coalesce_to_distinct_keys(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a key moved in two commits appears twice, or a commit in range is left out."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    log.commit(_RESULTS, _write(root, _results([("VA", 1), ("VA", 2)]), "v1-a"))
    log.commit(_RESULTS, _write(root, _results([("VA", 2), ("IL", 3)]), "v2-b"))
    log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v3-c"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        assert moved.files_read == 3 and moved.key_rows_read == 5
        assert _keys(moved, _RESULTS, "VA") == [("VA", 1), ("VA", 2)]
        assert _keys(moved, _RESULTS, "IL") == [("IL", 3)]
        rows = moved.tables[_RESULTS].rows
        assert rows is not None and rows.num_rows == 3
    finally:
        _close(moved)


async def test_a_delete_and_a_prefix_clear_are_carried(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a deleted key is dropped from the moved keys (a reader would keep a deleted row) or a prefix clear
    is lost (it would keep every row the clear removed)."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    log.commit(_RESULTS, _write(root, _results([], deletes=[("VA", 7)]), "v1-del"))
    cleared = _results([("IL", 100)], clears=[{_SCOPE: "IL"}])
    log.add(_RESULTS, whole_table=True, prefixes=[{_SCOPE: "IL"}], delta_file=_write(root, cleared, "v2-clear"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        table = moved.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN
        assert _keys(moved, _RESULTS, "VA") == [("VA", 7)]
        assert _keys(moved, _RESULTS, "IL") == [("IL", 100)]
        assert _said(table.prefixes) == ({_SCOPE: "IL"},)
    finally:
        _close(moved)


async def test_a_table_keyed_without_its_scope_files_keys_by_its_scope_column(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a table keyed by a locator value code naming no scope loses the scope its rows and delete markers carry in
    the scope column: its keys could not be filed under a cut."""
    root = tmp_path / "delta"
    log = _Log()
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=_SCOPE)
    delta.arrow(
        pa.table({"item_key": ["G1", "S2"], _SCOPE: ["VA", "IL"], "amount": pa.array([1, 2], pa.int64())}),
        ["item_key", _SCOPE, "amount"],
    )
    delta.deletes([("H9",)], scope="VA")
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    log.commit(_RACES, _write(root, delta, "v1-located"))
    moved = await _moved(pool, lists, log, root, [RACES], {_RACES: start})
    try:
        assert _keys(moved, _RACES, "VA") == [("G1",), ("H9",)]
        assert _keys(moved, _RACES, "IL") == [("S2",)]
    finally:
        _close(moved)


async def test_a_delete_marker_naming_no_scope_goes_to_every_scope_cut_and_not_the_unscoped_one(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a delete marker that names no scope, on a table keyed without its scope, is filed under the unscoped
    cut (a scope's reader would keep the deleted row) or is missing from any scope's cut: its scope is unknown, so
    every scope cut takes it, and the unscoped cut does not."""
    root = tmp_path / "delta"
    log = _Log()
    # a writer that does not record the scope on its markers: no scope column declared
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",))
    delta.arrow(
        pa.table({"item_key": ["G1", "S2"], _SCOPE: ["VA", "IL"], "amount": pa.array([1, 2], pa.int64())}),
        ["item_key", _SCOPE, "amount"],
    )
    delta.deletes([("H9",)])
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    log.commit(_RACES, _write(root, delta, "v1-located"))
    moved = await _moved(pool, lists, log, root, [RACES], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.cuts().to_pylist() == sorted([EVERY_SCOPE_CUT, "IL", "VA"])
        assert sorted(_keys(moved, _RACES, "VA")) == [("G1",), ("H9",)]
        assert sorted(_keys(moved, _RACES, "IL")) == [("H9",), ("S2",)]
        assert sorted(_keys(moved, _RACES, "TX")) == [("H9",)], "a scope no row moved in still takes the delete"
        assert _keys(moved, _RACES, _UNSCOPED) == []
        assert _keys(moved, _RACES, _SHARED) == []
    finally:
        _close(moved)


def _races_commit(rows: Sequence[tuple[str, str]], clears: Sequence[dict[str, str]]) -> TableDelta:
    """a locator value-keyed commit: its clears, then its rows (locator value, scope), the scope in the scope column."""
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=_SCOPE)
    delta.clears(clears)
    if rows:
        delta.arrow(
            pa.table(
                {
                    "item_key": [value for value, _ in rows],
                    _SCOPE: [scope for _, scope in rows],
                    "amount": pa.array([0] * len(rows), pa.int64()),
                }
            ),
            ["item_key", _SCOPE, "amount"],
        )
    return delta


async def test_a_clear_by_located_is_filed_under_the_scope_the_ranges_keys_name_and_every_cut_otherwise(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a clear by locator value on a locator value-keyed table (its locator declared) goes to every cut when the range's own
    keys of that locator value name its scope (one locator value's change would write a file into every scope cut and the unscoped cut),
    goes to a scope no key of the locator value names, or is placed when it cannot be exactly: a locator value written back under
    VA is VA's, one under ``US`` the unscoped cut's; a locator value nothing in the range names (a clear alone) and
    one whose keys name two scopes stay every cut's, and are counted; a table with no locator files by locator value nowhere."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    clears = [{"item_key": value} for value in ("VA-G", "US-P", "GONE", "TWICE")]
    log.commit(_RACES, _write(root, _races_commit([("VA-G", "VA"), ("US-P", "US"), ("TWICE", "VA")], clears), "v1"))
    log.commit(_RACES, _write(root, _races_commit([("TWICE", "IL")], []), "v2"))
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=_SCOPE, locator="item_key", cuts=_RULE)
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    plain = await _moved(pool, lists, log, root, [RACES], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.prefix_cuts is not None
        filed = dict(zip((p["item_key"] for p in _said(table.prefixes)), table.prefix_cuts.to_pylist(), strict=True))
        assert filed == {"VA-G": "VA", "US-P": _UNSCOPED, "GONE": EVERY_CUT, "TWICE": EVERY_CUT}
        assert table.clears_unplaced == 2, "a locator value the keys do not place is counted"
        assert plain.tables[_RACES].prefix_cuts is not None
        assert set(plain.tables[_RACES].prefix_cuts.to_pylist()) == {EVERY_CUT}
        assert plain.tables[_RACES].clears_unplaced == 0, "no locator: no locator value is named, nothing is counted"
    finally:
        _close(moved)
        _close(plain)


#: the race cleared with nothing written back, and its scope (the night files race ``I<n>`` under scope ``n % 51``)
_GONE_RACE: Final = "I7"
_GONE_SCOPE: Final = _SCOPES[7]
#: the five races written back in VA in the same commit: the move's changed keys
_WRITTEN_RACES: Final = tuple(f"I{50 + 51 * n}" for n in range(5))


@pytest.fixture
def race_night(tmp_path: Path) -> tuple[_Log, Path]:
    """the night's load of a table keyed without its scope (by race, its scope in the scope column), a million rows
    across 51 scopes, committed and on the volume, off the event loop as the writer made it."""
    root = tmp_path / "delta"
    log = _Log()
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=_SCOPE)
    delta.arrow(
        pa.table(
            {
                "item_key": pa.array([f"I{n}" for n in range(_NIGHT_ROWS)], pa.string()),
                _SCOPE: pa.array([_SCOPES[n % len(_SCOPES)] for n in range(_NIGHT_ROWS)], pa.string()),
                "amount": pa.array(np.zeros(_NIGHT_ROWS, dtype=np.int64)),
            }
        ),
        ["item_key", _SCOPE, "amount"],
    )
    log.commit(_RACES, _write(root, delta, "v1-race-night"))
    return log, root


def _race_gone(scope: str | None) -> TableDelta:
    """one commit: race :data:`_GONE_RACE` cleared (in ``scope``, as the writer's caller names it, or naming none) and
    nothing of it written back; five other races written in VA."""
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=_SCOPE)
    delta.clears([{"item_key": _GONE_RACE}], scope=scope)
    delta.arrow(
        pa.table(
            {
                "item_key": pa.array(list(_WRITTEN_RACES), pa.string()),
                _SCOPE: pa.array(["VA"] * len(_WRITTEN_RACES), pa.string()),
                "amount": pa.array([1] * len(_WRITTEN_RACES), pa.int64()),
            }
        ),
        ["item_key", _SCOPE, "amount"],
    )
    return delta


def _cuts_taking(moved: MovedKeys) -> list[str]:
    """every cut of the night (each scope's, the unscoped cut, the shared cut) that takes a group of the race table's
    cleared prefixes, as the update's writer takes them (``moved_keys.clears_of_cut``)."""
    table = moved.tables[_RACES]
    assert table.clears is not None
    return [cut for cut in (*_SCOPES, _UNSCOPED, _SHARED) if len(clears_of_cut(table.clears, cut, _RULE))]


async def test_a_race_cleared_with_nothing_written_back_lands_in_its_scopes_cut_alone_at_night_size(
    pool: SharedArrowPool, lists: ProcessWorkers, race_night: tuple[_Log, Path]
) -> None:
    """Flips if a race cleared with nothing written back, its scope named by the writer (``delete_prefixes
    (delta_scope=)``, carried in the change file beside the prefix), is filed into any cut but its scope's, or reads
    more than the move to place it: at night size (a million rows across 51 scopes before the cut), the clear and five
    changed keys read one file of 5 key rows from one list block, the clear lands in exactly one cut, no other cut
    takes it, and nothing is counted every cut. The scope costs no row read: it is in the file. The same commit
    naming no scope is still every cut's (52 cuts), and counted, as before."""
    log, root = race_night
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=_SCOPE, locator="item_key", cuts=_RULE)
    log.fold(root)
    start = log.at(log.head())
    log.commit(_RACES, _write(root, _race_gone(_GONE_SCOPE), "v2-race-gone"))
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.verdict is KeysVerdict.KNOWN
        assert moved.files_read == 1, "the commit in range, not the night's"
        assert moved.key_rows_read == 5, "the five keys written; the clear is no key row, its scope in the file"
        assert moved.list_blocks_read == 1
        assert _keys(moved, _RACES, "VA") == sorted((race,) for race in _WRITTEN_RACES)
        assert _said(table.prefixes) == ({"item_key": _GONE_RACE},)
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == [_GONE_SCOPE]
        assert table.clears_unplaced == 0, "a scoped clear is never counted every cut"
        assert _cuts_taking(moved) == [_GONE_SCOPE], "exactly one cut's file takes the clear"
    finally:
        _close(moved)
    # the same clear whose writer named no scope: nothing in the range places it, so every cut takes it, counted
    after = log.at(log.head())
    log.commit(_RACES, _write(root, _race_gone(None), "v3-race-gone-unscoped"))
    unplaced = await _moved(pool, lists, log, root, [located], {_RACES: after})
    try:
        table = unplaced.tables[_RACES]
        assert unplaced.files_read == 1 and unplaced.key_rows_read == 5
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == [EVERY_CUT]
        assert table.clears_unplaced == 1
        assert _cuts_taking(unplaced) == [*_SCOPES, _UNSCOPED], "52 cuts: every scope's and the unscoped one"
    finally:
        _close(unplaced)


class _CopyDropSource:
    """a direct pool's generation source: keeps each advance's record as it writes it."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def current(self, table_name: str) -> str:
        return f"{_INC}:{len(self.records)}"

    async def advance(self, table_name: str) -> str:
        return f"{_INC}:{len(self.records) + 1}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[dict[str, str]] | None = None,
        delta_file: str | None = None,
        copy_prefixes: Sequence[dict[str, str]] | None = None,
    ) -> str:
        self.records.append(
            {
                "whole_table": rows is None and not keys_unknown,
                "rows": list(rows or ()),
                "prefixes": [dict(prefix) for prefix in prefixes] if prefixes else None,
                "delta_file": delta_file,
                "copy_prefixes": [dict(prefix) for prefix in copy_prefixes] if copy_prefixes else None,
            }
        )
        return f"{_INC}:{len(self.records)}"


class _StatementsConn:
    """a caller's connection that keeps every statement it is sent; its commit lands."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        yield

    def transaction(self, **options: Any) -> Any:
        return self._transaction()

    async def execute(self, sql: str, *params: Any) -> str:
        self.statements.append(sql)
        return "INSERT 0 1"


async def test_a_race_dropped_from_the_copy_only_beside_five_keys_reads_the_change_alone_at_night_size(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    race_night: tuple[_Log, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a race dropped from the copy only (``CallerTransaction.record_copy_only_prefixes``, L3 keeping its
    rows) beside five keys written, by the writer's own commit, costs more than the change to read or file: at night
    size (a million rows across 51 scopes), the commit sends L3 one statement (its rows: nothing for the drop), its one
    file of 5 key rows is read from one list block, the drop is carried as the clear in its scope's one cut, and no
    other cut takes it. The record's reach is the five keys' races; its copy prefix is named apart."""
    log, root = race_night
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(root))
    schema = TableSchema(
        name=_RACES,
        primary_key=("item_key",),
        columns=list(_RACE_COLUMNS),
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_scope=_SCOPE,
    )

    class _Race(BaseEntity):
        primary_key_field = "item_key"

    source, registry = _CopyDropSource(), CollectionRegistry()
    registry.set_generation_source(source)
    base = collection_for_schema(schema, entity_class=_Race)
    races = type("_Races", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    races.l3_pool = ConnOnlyPool()
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=_SCOPE, locator="item_key", cuts=_RULE)
    log.fold(root)
    start = log.at(log.head())
    conn = _StatementsConn()
    async with CallerTransaction(conn) as transaction:
        transaction.record_copy_only_prefixes(races, [{"item_key": _GONE_RACE}], scope=_GONE_SCOPE)
        await races.save_rows([{"item_key": race, _SCOPE: "VA", "amount": 1} for race in _WRITTEN_RACES], conn=conn)
    assert len(conn.statements) == 1, "the five rows' one statement; nothing sent for the copy's drop"
    (record,) = source.records
    assert record["copy_prefixes"] == [{"item_key": _GONE_RACE}]
    assert record["prefixes"] == [{"item_key": race} for race in _WRITTEN_RACES]
    assert record["delta_file"] == transaction.delta_files[_RACES]
    log.add(_RACES, **{**record, "part": (0, 1)})
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.verdict is KeysVerdict.KNOWN
        assert moved.files_read == 1, "the commit in range, not the night's"
        assert moved.key_rows_read == 5, "the five keys written; the drop is no key row, its scope in the file"
        assert moved.list_blocks_read == 1
        assert _keys(moved, _RACES, "VA") == sorted((race,) for race in _WRITTEN_RACES)
        assert _said(table.prefixes) == ({"item_key": _GONE_RACE},)
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == [_GONE_SCOPE]
        assert _cuts_taking(moved) == [_GONE_SCOPE], "exactly one cut's file takes the drop"
    finally:
        _close(moved)


class _LoadingStore(DurableStore):
    """L3 as a load reaches it, keeping each request it is sent and refusing every other way in: a load's drop from the
    copy only must send nothing of its own."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, int, dict[str, Any]]] = []

    async def fetch_one(self, table: str, pk: Any, *, conn: Any = None) -> dict[str, Any] | None:
        raise AssertionError("a load reads no row")

    async def upsert(self, table: str, row: Any, **kwargs: Any) -> int:
        raise AssertionError("a load upserts no row")

    async def delete(self, table: str, pk: Any, *, conn: Any = None) -> None:
        raise AssertionError("a load deletes no row")

    async def scan(self, table: str, filters: Any = None) -> list[dict[str, Any]]:
        raise AssertionError("a load scans nothing")

    def acquire(self) -> Any:
        raise AssertionError("a load naming no replace opens no transaction")

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        self.requests.append((table, sum(file.rows for file in files), named_copy_prefixes()))
        return LoadResult(
            row_count=sum(file.rows for file in files),
            files=tuple(FileLoad(index=index, rows_loaded=file.rows) for index, file in enumerate(files)),
        )


async def test_a_bulk_load_of_five_keys_and_a_drop_reads_the_change_alone_at_night_size(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    race_night: tuple[_Log, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a bulk load (``load_files``) of five keys that drops one race from the copy only
    (``LoadDelta.copy_only_prefixes``, L3 keeping its rows) costs more than the change: at night size (a million rows
    across 51 scopes), the load sends L3 its one request and nothing else (no delete, no transaction, no read), its
    record names the drop beside its reach, its one file of 5 key rows is read from one list block, and the drop is
    carried as the clear in its scope's one cut. Counted, not timed: the reads are the change's, whatever the table."""
    log, root = race_night
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(root))
    schema = TableSchema(
        name=_RACES,
        primary_key=("item_key",),
        columns=list(_RACE_COLUMNS),
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_scope=_SCOPE,
    )

    class _Race(BaseEntity):
        primary_key_field = "item_key"

    source, registry = _CopyDropSource(), CollectionRegistry()
    registry.set_generation_source(source)
    base = collection_for_schema(schema, entity_class=_Race)
    races = type("_Races", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    store = _LoadingStore()
    races.l3_pool = store
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=_SCOPE, locator="item_key", cuts=_RULE)
    log.fold(root)
    start = log.at(log.head())
    rows = pa.table(
        {
            "item_key": pa.array(list(_WRITTEN_RACES), pa.string()),
            _SCOPE: pa.array(["VA"] * len(_WRITTEN_RACES), pa.string()),
            "amount": pa.array([1] * len(_WRITTEN_RACES), pa.int64()),
        }
    )
    await races.load_files(
        [LoadFile(url="https://bucket/races.parquet", rows=rows.num_rows)],
        columns=["item_key", _SCOPE, "amount"],
        prefixes=[{"item_key": race} for race in _WRITTEN_RACES],
        delta=LoadDelta(rows=[rows], copy_only_prefixes=[{"item_key": _GONE_RACE}], copy_only_scope=_GONE_SCOPE),
    )
    reach = [{"item_key": race} for race in _WRITTEN_RACES]
    assert store.requests == [(_RACES, 5, {_RACES: {"copy": [{"item_key": _GONE_RACE}], "reach": reach}})], (
        "the load's one request, naming the drop; nothing else sent"
    )
    (record,) = source.records
    assert record["copy_prefixes"] == [{"item_key": _GONE_RACE}] and record["prefixes"] == reach
    log.add(_RACES, **{**record, "part": (0, 1)})
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.verdict is KeysVerdict.KNOWN
        assert moved.files_read == 1, "the load's one file, not the night's"
        assert moved.key_rows_read == 5, "the five keys loaded; the drop is no key row, its scope in the file"
        assert moved.list_blocks_read == 1
        assert _keys(moved, _RACES, "VA") == sorted((race,) for race in _WRITTEN_RACES)
        assert _said(table.prefixes) == ({"item_key": _GONE_RACE},)
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == [_GONE_SCOPE]
        assert _cuts_taking(moved) == [_GONE_SCOPE], "exactly one cut's file takes the drop"
    finally:
        _close(moved)


async def test_a_commit_of_two_runs_and_a_drop_of_the_older_moves_the_newer_and_clears_the_older_in_its_cut(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a commit that wrote two runs of one group and dropped the older from the copy only (the drop applies
    after its rows) hands a cut the older run's key as moved (its file set would write the row back from a copy that
    no longer holds it, or as a delete of a key the clear already takes), or loses the drop or the newer run's key:
    the cut takes the newer key and the older run's clear, in its scope's cut."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    delta = _races_commit([("R-OLD", "VA"), ("R-NEW", "VA")], [])
    delta.copy_clears([{"item_key": "R-OLD"}], scope="VA")
    log.add(
        _RACES,
        whole_table=True,
        prefixes=[{"item_key": "R-OLD"}, {"item_key": "R-NEW"}],
        copy_prefixes=[{"item_key": "R-OLD"}],
        delta_file=_write(root, delta, "v1-two-runs"),
    )
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=_SCOPE, locator="item_key", cuts=_RULE)
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.verdict is KeysVerdict.KNOWN
        assert _keys(moved, _RACES, "VA") == [("R-NEW",)]
        assert moved.key_rows_read == 1, "the older run's row is no moved key"
        assert _said(table.prefixes) == ({"item_key": "R-OLD"},)
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == ["VA"]
    finally:
        _close(moved)


async def test_unscoped_rows_and_a_shared_table_land_in_their_own_cuts_only(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a row held under ``US`` lands in a scope's cut, or a shared table's keys (held under ``US`` or a
    scope) are filed under a scope: a reader of one scope would get unscoped rows."""
    root = tmp_path / "delta"
    log = _Log()
    start_results = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    start_bins = log.add(_BINS, rows=[ChangedRow(ids=["x"])])
    log.commit(_RESULTS, _write(root, _results([("US", 1), ("VA", 2)]), "v1-us"))
    bins = TableDelta(name=_BINS, types=rail_arrow_types(_RESULT_COLUMNS), key=(_SCOPE, "geo_id"))
    bins.arrow(
        pa.table(
            {_SCOPE: ["US", "VA"], "geo_id": pa.array([5, 6], pa.int64()), "amount": pa.array([1, 1], pa.int64())}
        ),
        [_SCOPE, "geo_id", "amount"],
    )
    log.commit(_BINS, _write(root, bins, "v1-bins"))
    moved = await _moved(pool, lists, log, root, [RESULTS, BINS], {_RESULTS: start_results, _BINS: start_bins})
    try:
        assert _keys(moved, _RESULTS, _UNSCOPED) == [("US", 1)]
        assert _keys(moved, _RESULTS, "VA") == [("VA", 2)]
        assert moved.tables[_BINS].cuts().to_pylist() == [_SHARED]
        assert _keys(moved, _BINS, _SHARED) == [("US", 5), ("VA", 6)]
        assert _keys(moved, _BINS, "VA") == []
        rows = moved.tables[_RESULTS].rows
        assert rows is not None and set(rows[CUT_COLUMN].to_pylist()) == {_UNSCOPED, "VA"}
    finally:
        _close(moved)


async def test_an_unconfirmed_record_stops_the_range_and_a_superseded_one_does_not(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if an unconfirmed file is read as the change (rows L3 may never have taken), the position reached does
    not stop before it, or a superseded intent stops the range for ever."""
    root = tmp_path / "delta"
    log = _Log()
    prefixes = [{_SCOPE: "IL"}]
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    load = _results([("IL", 1)], clears=prefixes)
    loaded = _write(root, load, "v1-load")
    log.add(
        _RESULTS,
        whole_table=True,
        prefixes=prefixes,
        delta_file=loaded,
        delta_file_unconfirmed=True,
        unconfirmed_writer="write-ledger.hub.1",
    )
    landed = log.add(_RESULTS, whole_table=True, prefixes=prefixes, delta_file=loaded)
    failed = _results([("IL", 2)], clears=prefixes)
    stop = log.add(
        _RESULTS,
        whole_table=True,
        prefixes=prefixes,
        delta_file=_write(root, failed, "v2-failed"),
        delta_file_unconfirmed=True,
    )
    log.commit(_RESULTS, _write(root, _results([("VA", 3)]), "v3-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        table = moved.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN
        assert table.reached == landed and table.stopped_by == stop and table.stopped_why == STOPPED_UNCONFIRMED
        # the landed load's file once, and the stop's own file for its confirmed mark (its rows not taken); nothing past
        assert moved.files_read == 2 and moved.key_rows_read == 2, "nothing past the stop"
        assert _keys(moved, _RESULTS, "IL") == [("IL", 1)]
        assert table.cuts().to_pylist() == ["IL"]
    finally:
        _close(moved)


async def test_an_unconfirmed_record_whose_file_was_confirmed_from_l3_does_not_stop_the_range(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a failed load's file the writer wrote again from L3 (its record stays unconfirmed) stops the cut for
    ever: 3tears' rule passes it, as a copy applies it, so the range goes on past it."""
    root = tmp_path / "delta"
    log = _Log()
    prefixes = [{_SCOPE: "IL"}]
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    again = _write(root, _results([("IL", 2)], clears=prefixes), "v1-failed", confirmed=True)
    log.add(_RESULTS, whole_table=True, prefixes=prefixes, delta_file=again, delta_file_unconfirmed=True)
    log.commit(_RESULTS, _write(root, _results([("VA", 3)]), "v2-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        table = moved.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.reached == log.head()
        assert _keys(moved, _RESULTS, "IL") == [("IL", 2)] and _keys(moved, _RESULTS, "VA") == [("VA", 3)]
    finally:
        _close(moved)


async def test_a_commit_too_big_to_list_is_known_from_its_file_and_cleanup_is_skipped(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a keys-unknown record (its keys only in its file, which a lost one is never recreated as) makes the
    table's keys unknown where its file names every key, or quiet-time cleanup's record (no file; it moves no key a reader of
    the copy sees) reads as a record naming no file."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    log.add(_RESULTS, keys_unknown=True, delta_file=_write(root, _results([("VA", 1), ("VA", 2)]), "v1-big"))
    log.add(_RESULTS, rows=[ChangedRow(ids=["VA", "9"])], cleanup_floor=7)
    log.commit(_RESULTS, _write(root, _results([("IL", 3)]), "v2-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        table = moved.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None and table.reached == log.head()
        assert moved.files_read == 2 and moved.key_rows_read == 3
        assert _keys(moved, _RESULTS, "VA") == [("VA", 1), ("VA", 2)] and _keys(moved, _RESULTS, "IL") == [("IL", 3)]
    finally:
        _close(moved)


#: each way a table's keys cannot be named: the list's typed reasons (never an age), and a record's (a file that
#: cannot be read is asked for: :func:`test_a_file_that_cannot_be_read_is_asked_for_by_name_and_read_on_the_next_pass`)
_UNNAMED: Final = (
    "no_list",
    "before_list",
    "list_gap",
    "list_behind_log",
    "incarnation",
    "reset",
    "recreated_partial",
)


@pytest.mark.parametrize("bad", _UNNAMED)
async def test_a_range_or_record_that_cannot_name_its_keys_makes_that_tables_keys_unknown_alone(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path, bad: str
) -> None:
    """Flips if a range the durable list cannot give (no list yet, a cut older than the list, a gap in it, the list
    behind a log that has moved past it, another incarnation), a reset, a file the writer recreated only in part (its
    keys may be fewer than the commit's) or a file lost from the volume is read as known keys (a delta made from part
    of the change), is answered by an age or as a wait, or makes another table's keys unknown too."""
    root = tmp_path / "delta"
    log = _Log()
    start_results = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    start_races = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    if bad == "reset":
        log.add(_RESULTS, whole_table=True, reason=RESET_REASON)
    elif bad == "recreated_partial":
        log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1-part", partial=True))
    gapped = log.commit(_RESULTS, _write(root, _results([("VA", 2)]), "v2-after"))
    located = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=_SCOPE)
    located.arrow(pa.table({"item_key": ["G1"], _SCOPE: ["VA"], "amount": pa.array([1], pa.int64())}), ["item_key"])
    log.commit(_RACES, _write(root, located, "v1-located"))
    fold = True
    if bad == "no_list":
        # the writer has listed the locator values alone
        log.fold(root, [_RACES])
        fold = False
    elif bad == "before_list":
        # the results' list starts after the cut's position
        log.fold(root, [_RESULTS], starts_after=int(start_races.rpartition(":")[2]))
    elif bad == "list_gap":
        # the writer was down past the log's retention: the commit after the cut's position is a gap in the list
        log.fold(root, [_RESULTS], gap=int(gapped.rpartition(":")[2]))
    elif bad == "list_behind_log":
        # the results' list reaches the cut's position alone, and the log no longer holds what follows it
        log.fold(root, [_RESULTS], upto=int(start_results.rpartition(":")[2]))
        log.fold(root, [_RACES])
        log.first = int(start_races.rpartition(":")[2]) + 1
        fold = False
    elif bad == "incarnation":
        start_results = "other:1"
    moved = await _moved(
        pool, lists, log, root, [RESULTS, RACES], {_RESULTS: start_results, _RACES: start_races}, fold=fold
    )
    try:
        results = moved.tables[_RESULTS]
        assert results.verdict is KeysVerdict.UNKNOWN and results.why == bad
        assert results.rows is None and results.of_cut("VA") is None and results.prefixes is None
        assert results.reached_at is None and results.recorded == log.head(), "an unknown table records no list place"
        # the partial file is read to see its mark; nothing past the record that decided it
        assert results.files_read == (1 if bad == "recreated_partial" else 0)
        races_moved = moved.tables[_RACES]
        assert races_moved.verdict is KeysVerdict.KNOWN
        assert _keys(moved, _RACES, "VA") == [("G1",)]
        assert races_moved.reached_at is not None and races_moved.reached_at.token == log.head()
    finally:
        _close(moved)


async def test_a_file_the_writer_recreated_is_taken_as_the_original(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a file the writer rebuilt from L3 (marked recreated, not partial) makes the table's keys unknown (every
    lost file a table that cannot advance) or is read for less than its keys: 3tears' rule takes it as the original, its key
    set the commit's (``epoch_change.delta_range_keys``: "a file the writer recreated ... is taken as the original")."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1-again", recreated=True))
    log.commit(_RESULTS, _write(root, _results([("VA", 2)]), "v2-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        table = moved.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None and table.reached == log.head()
        assert moved.files_read == 2 and _keys(moved, _RESULTS, "VA") == [("VA", 1), ("VA", 2)]
    finally:
        _close(moved)


async def test_a_file_that_cannot_be_read_is_asked_for_by_name_and_read_on_the_next_pass(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a file gone from the volume makes the table's keys unknown (a table that cannot advance for every
    lost file), is never asked for, is asked for and not read once rebuilt, or lets the range run past it (keys after a change not
    taken): the range stops at its record, the keys before it taken, the writer asked for it by name; the next pass
    reads the rebuilt file (marked recreated: taken as the original) and the rest."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    first_commit = log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1"))
    lost = log.commit(_RESULTS, f"{_RESULTS}/v2-lost.arrow")
    log.commit(_RESULTS, _write(root, _results([("VA", 3)]), "v3"))
    asks = _Asks("recreated", rebuild=lambda: _write(root, _results([("VA", 2)]), "v2-lost", recreated=True))
    first = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start}, asks=asks)
    try:
        table = first.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None
        assert table.stopped_by == lost and table.stopped_why == STOPPED_FILE_UNREAD and table.asked == "recreated"
        assert asks.asked == [(_RESULTS, f"{_RESULTS}/v2-lost.arrow", lost)]
        assert table.reached == first_commit and table.reached_at is not None
        assert table.reached_at.token == first_commit
        assert _keys(first, _RESULTS, "VA") == [("VA", 1)] and first.files_read == 1
    finally:
        _close(first)
    again = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: table.recorded})
    try:
        table = again.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.asked is None
        assert table.reached == log.head()
        assert _keys(again, _RESULTS, "VA") == [("VA", 2), ("VA", 3)] and again.files_read == 2
    finally:
        _close(again)


@pytest.mark.parametrize(
    ("answer", "never"),
    [
        ("covered", True),
        ("record_not_in_log", True),
        ("keys_not_listed", True),
        ("no_bracket", True),
        ("present", False),
        ("pending", False),
        ("superseded", False),
        ("no_writer", False),
        ("failed", False),
    ],
)
async def test_the_writers_answer_to_a_named_ask_decides_between_cannot_advance_and_the_next_pass(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path, answer: str, never: bool
) -> None:
    """Flips if an answer that says the file will never be rebuilt (3tears ``DeltaRecreateRequester.named_file``:
    covered, record not in the log, keys not listed, no bracket) leaves the cut waiting for ever, or an answer to ask
    again (it reads whole now, a load still pending or superseded, no writer, a failure) makes the table's keys
    unknown: the first is the table's keys unknown, named; the second stops the range at the record, to be read next
    pass."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1"))
    lost = log.commit(_RESULTS, f"{_RESULTS}/v2-lost.arrow")
    moved = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start}, asks=_Asks(answer))
    try:
        table = moved.tables[_RESULTS]
        assert table.asked == answer
        if never:
            assert table.verdict is KeysVerdict.UNKNOWN and table.why == f"{STOPPED_FILE_UNREAD}: {answer}"
            assert table.rows is None and table.stopped_by is None and table.recorded == log.head()
        else:
            assert table.verdict is KeysVerdict.KNOWN and table.why is None
            assert table.stopped_by == lost and table.stopped_why == STOPPED_FILE_UNREAD
            assert _keys(moved, _RESULTS, "VA") == [("VA", 1)]
    finally:
        _close(moved)


async def test_a_record_the_log_does_not_hold_yet_is_a_wait_at_the_last_listed_position(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a record the log does not hold yet (3tears' ``record_missing``: passing, the fold itself waits on it)
    makes the table's keys unknown, lets the range run past it, or loses the keys the list holds before it: the range
    stops at the list's last position, the keys before it taken and the cut advanced that far; once the record is
    there, the next pass reads on from that position and takes the rest."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    listed = log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1"))
    log.fold(root)
    held = log.commit(_RESULTS, _write(root, _results([("VA", 2)]), "v2-held"))
    log.missing.add(int(held.rpartition(":")[2]))
    log.commit(_RESULTS, _write(root, _results([("VA", 3)]), "v3"))
    first = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: log.at(start)})
    try:
        table = first.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "a passing reason made the keys unknown"
        assert table.stopped_by == held and table.stopped_why == "record_missing"
        assert table.reached == listed and table.recorded == log.at(listed)
        assert _keys(first, _RESULTS, "VA") == [("VA", 1)] and first.files_read == 1 and first.key_rows_read == 1
        # the list's one block, opened once: the part before the stop is 3tears' answer's own (DeltaListRange.held)
        assert first.list_blocks_read == 1
    finally:
        _close(first)
    # the record is there now; the writer's fold lists it and the rest
    log.missing.clear()
    again = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: table.recorded})
    try:
        table = again.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.stopped_why is None
        assert table.reached == log.head() and table.recorded == log.at(log.head())
        assert _keys(again, _RESULTS, "VA") == [("VA", 2), ("VA", 3)] and again.files_read == 2
    finally:
        _close(again)


#: records the range holds before its wait in :func:`test_a_wait_at_the_ranges_last_record_opens_each_list_block_once`:
#: positions 2 to 300 past a cut at 1, so the part read spans the list's first three blocks (3tears' 128 a block)
_SPANNED: Final = 299


async def test_a_wait_at_the_ranges_last_record_opens_each_list_block_once(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a range cut short by a wait opens its list blocks again for the part before the stop: a range of 299
    listed records past the cut, spanning three list blocks, whose last record the log does not hold yet
    (``record_missing``), opens those three blocks once; the pass after the record lands opens the one block holding
    it. Across both passes the blocks opened are the blocks each part spans, once (the old second read of the held
    part opened the three again: seven, not four)."""
    root = tmp_path / "delta"
    log = _Log()

    def spanned() -> tuple[str, str, str]:
        # the writer's 300 commits and its fold, off the event loop as the writer made them in its own process: on
        # the loop they stalled it past the stall limit on a loaded runner (testament: 4 of 11 runs, 2026-12-03)
        start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
        for n in range(_SPANNED):
            log.commit(_RESULTS, _write(root, _results([("VA", n)]), f"v{n}"))
        listed = log.head()
        log.fold(root)
        held = log.commit(_RESULTS, _write(root, _results([("VA", _SPANNED)]), "v-held"))
        return start, listed, held

    start, listed, held = await asyncio.to_thread(spanned)
    log.missing.add(int(held.rpartition(":")[2]))
    first = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: log.at(start)})
    try:
        table = first.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by == held
        assert table.stopped_why == "record_missing" and table.reached == listed
        assert first.files_read == _SPANNED and len(_keys(first, _RESULTS, "VA")) == _SPANNED
        assert first.list_blocks_read == 3, "the three blocks the listed part spans, each once"
    finally:
        _close(first)
    log.missing.clear()
    again = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: table.recorded})
    try:
        table = again.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_why is None and table.reached == log.head()
        assert _keys(again, _RESULTS, "VA") == [("VA", _SPANNED)] and again.files_read == 1
        assert again.list_blocks_read == 1, "the one block holding the record that landed"
    finally:
        _close(again)
    assert first.list_blocks_read + again.list_blocks_read == 4


async def test_a_cut_that_cannot_be_placed_yet_for_a_passing_reason_waits_where_it_stands(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a cut recording a token alone (a cold start's full), past the list's newest entry, whose place the
    log cannot count yet (a record it does not hold: ``record_missing``) is made unknown or moved: it waits where it
    stands, no file read; the next pass, the record there, places it and reads on."""
    root = tmp_path / "delta"
    log = _Log()
    log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    log.fold(root)
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    log.missing.add(int(start.rpartition(":")[2]))
    log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1"))
    first = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: start})
    try:
        table = first.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None
        assert table.stopped_why == "record_missing" and table.stopped_by is None
        assert table.reached == start and table.reached_at is None and table.recorded == start
        assert table.rows is None and first.files_read == 0
    finally:
        _close(first)
    log.missing.clear()
    again = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: table.recorded})
    try:
        table = again.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_why is None and table.reached == log.head()
        assert _keys(again, _RESULTS, "VA") == [("VA", 1)]
    finally:
        _close(again)


async def test_a_list_its_writer_has_not_begun_is_a_wait_and_a_table_no_writer_lists_is_no_list(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a cut holding a token alone (a full's), of a table whose writer keeps lists but has not begun this
    log's list yet (3tears' ``list_not_started``: a wait), makes the table's keys unknown or moves the cut: it waits
    where it stands with ``stopped_why`` naming the reason, no file read, and once the writer's round begins the list
    the next pass places it and reads on. A table no writer has ever listed stays final (``no_list``), beside it."""
    root = tmp_path / "delta"
    log = _Log()
    start_results = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    start_races = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1"))
    located = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=_SCOPE)
    located.arrow(pa.table({"item_key": ["G1"], _SCOPE: ["VA"], "amount": pa.array([1], pa.int64())}), ["item_key"])
    log.commit(_RACES, _write(root, located, "v1-located"))
    # the results' writer keeps lists: a former log's list is on the volume, this log's not begun. No writer lists locator values
    append_delta_list_job(str(root), _RESULTS, "before", "before:0", [])
    start = {_RESULTS: start_results, _RACES: start_races}
    first = await _moved(pool, lists, log, root, [RESULTS, RACES], start, fold=False)
    try:
        table = first.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "a list not begun made the keys unknown"
        assert table.stopped_why == LIST_NOT_STARTED == "list_not_started" and table.stopped_by is None
        assert table.reached == start_results and table.recorded == start_results and table.reached_at is None
        assert table.rows is None and first.files_read == 0
        never = first.tables[_RACES]
        assert never.verdict is KeysVerdict.UNKNOWN and never.why == "no_list" and never.stopped_why is None
    finally:
        _close(first)
    # the writer's round begins this log's list of the results
    log.fold(root, [_RESULTS])
    again = await _moved(pool, lists, log, root, [RESULTS, RACES], {**start, _RESULTS: table.recorded}, fold=False)
    try:
        table = again.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_why is None and table.reached == log.head()
        assert _keys(again, _RESULTS, "VA") == [("VA", 1)]
        assert again.tables[_RACES].verdict is KeysVerdict.UNKNOWN and again.tables[_RACES].why == "no_list"
    finally:
        _close(again)


async def test_a_record_naming_a_file_its_owner_owes_is_a_wait_and_the_next_pass_reads_on(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a record naming a change file its table's owner has not written yet (3tears' ``owed``: a wait) makes
    the table's keys unknown, is answered as an unconfirmed load, lets the range run past it, or loses the keys before
    it: the range stops at it with ``stopped_why`` naming it, the keys before it taken and the cut advanced that far;
    once the owner writes the file marked confirmed, the next pass reads on from there and takes the rest."""
    root = tmp_path / "delta"
    log = _Log()
    start = log.add(_RESULTS, rows=[ChangedRow(ids=["x"])])
    listed = log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1"))
    log.fold(root)
    owed_rows = _results([("VA", 2)])
    # the file's name as the owner will write it; not on the volume yet
    owed_file = _write(root, owed_rows, "v2-owed")
    (root / owed_file).unlink()
    owed = log.add(
        _RESULTS,
        rows=[ChangedRow(ids=["VA", "2"])],
        delta_file=owed_file,
        delta_file_unconfirmed=True,
        delta_file_owed=OWED_KEYS,
        delta_file_keys_only=True,
    )
    log.commit(_RESULTS, _write(root, _results([("VA", 3)]), "v3"))
    first = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: log.at(start)})
    try:
        table = first.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "an owed file made the keys unknown"
        assert table.stopped_by == owed and table.stopped_why == STOPPED_OWED == "owed"
        assert table.reached == listed and table.recorded == log.at(listed)
        assert _keys(first, _RESULTS, "VA") == [("VA", 1)]
    finally:
        _close(first)
    # the owner writes the file it owes, marked confirmed
    assert _write(root, owed_rows, "v2-owed", confirmed=True) == owed_file
    again = await _moved(pool, lists, log, root, [RESULTS], {_RESULTS: table.recorded})
    try:
        table = again.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.stopped_why is None
        assert table.reached == log.head() and table.recorded == log.at(log.head())
        assert _keys(again, _RESULTS, "VA") == [("VA", 2), ("VA", 3)]
    finally:
        _close(again)


#: the incarnation of the log restored from the lost one (``_INC``)
_RESTORED: Final = "restored"


class _RestoredLog(_Log):
    """an epoch log NATS lost (``_INC``) and the keeper restores under :data:`_RESTORED` (3tears
    ``EpochLogExtent.continues``): still restoring until :attr:`labelled`, then vouching for the lost log from its
    first sequence. The restored log's records are its own; the writer has not started its list yet."""

    def __init__(self) -> None:
        super().__init__()
        self.labelled = False
        self.restored: dict[int, EpochChange] = {}

    def restored_head(self) -> str:
        return f"{_RESTORED}:{len(self.restored)}"

    def restore(self, table: str, file: str) -> str:
        token = f"{_RESTORED}:{len(self.restored) + 1}"
        self.restored[len(self.restored) + 1] = EpochChange(
            table=table, token=token, rows=[ChangedRow(ids=["x"])], delta_file=file
        )
        return token

    async def continues(self, incarnation: str) -> tuple[str, int | None] | LogRestoring | None:
        if incarnation != _RESTORED:
            return None
        return (_INC, 1) if self.labelled else LogRestoring(lost=_INC)

    async def quiet_after(self, table_name: str, mark: str) -> EpochQuiet:
        raise AssertionError("the moved keys never ask a quiet stretch")

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        if not after.startswith(f"{_RESTORED}:"):
            return await super().changes_after(table_name, after, upto)
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        changes = tuple(
            record
            for seq in range(low + 1, high + 1)
            if (record := self.restored.get(seq)) is not None and record.table == table_name
        )
        return EpochWalk(changes=changes, complete=True)


async def test_a_log_being_restored_is_a_wait_and_the_next_pass_reads_on_from_the_restored_log(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a cut under a lost log, while the log restored from it is not labelled yet (3tears' ``log_restoring``:
    a wait), makes the table's keys unknown or moves the cut: it waits where it stands with ``stopped_why`` naming it,
    no file read; once the restore's label vouches for the cut, the next pass is carried onto the restored log and
    takes its keys."""
    root = tmp_path / "delta"
    log = _RestoredLog()
    start = log.commit(_RESULTS, _write(root, _results([("VA", 1)]), "v1"))
    log.fold(root)
    log.restore(_RESULTS, _write(root, _results([("VA", 5)]), "v5-restored"))

    async def moved(at: str) -> MovedKeys:
        return await moved_keys(
            pool,
            log,
            [RESULTS],
            {_RESULTS: at},
            {_RESULTS: log.restored_head()},
            root,
            list_workers=lists,
            asks=_Asks(),
        )

    first = await moved(log.at(start))
    try:
        table = first.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "a log being restored made the keys unknown"
        assert table.stopped_why == LOG_RESTORING == "log_restoring"
        assert table.reached == start and table.recorded == log.at(start)
        assert table.rows is None and first.files_read == 0
    finally:
        _close(first)
    log.labelled = True
    again = await moved(table.recorded)
    try:
        table = again.tables[_RESULTS]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.stopped_why is None
        assert table.reached == log.restored_head()
        assert _keys(again, _RESULTS, "VA") == [("VA", 5)]
    finally:
        _close(again)
