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
import pickle
import time

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pytest
from prometheus_client import REGISTRY
from threetears.core.backends.broker_generation import named_copy_prefixes
from threetears.core.backends.protocol import DurableStore, FileLoad, LoadFile, LoadResult
from threetears.core.collections.delta_files import LoadDelta, TableDelta
from threetears.core.collections.delta_list import (
    DeltaListPosition,
    append_delta_list_job,
)
from threetears.core.collections.epoch_change import (
    LIST_NOT_STARTED,
    LOG_RESTORING,
    OWED_KEYS,
    RECORD_DROPPED,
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
from threetears.core.shared_arrow import JobKind, SharedArrowPool, SharedArrowStore, job_kind

from packages.core.tests.durable_support import ConnOnlyPool
from packages.core.tests.unit.collections.moved_keys_world import (
    CUT_RULE,
    INCARNATION,
    MovedLog,
    NIGHT_ROWS,
    NamedAsks,
    RESULTS_TABLE,
    RESULT_COLUMNS,
    SCOPES,
    SCOPE_COLUMN,
    SHARED,
    UNSCOPED,
    prefixes_said,
    results_commit,
    written_file,
)

from threetears.core.collections.moved_keys import (
    CUT_COLUMN,
    DELETED_COLUMN,
    EVERY_CUT,
    EVERY_SCOPE_CUT,
    STOPPED_FILE_UNREAD,
    STOPPED_OWED,
    STOPPED_UNCONFIRMED,
    DeltaKeyMismatchError,
    KeysVerdict,
    MovedKeys,
    MovedSource,
    MovedTable,
    UnknownReason,
    WaitReason,
    clears_of_cut,
    moved_keys,
)
from threetears.core.collections.recreate_answers import RecreateAnswer, RecreateOutcome
from threetears.core.collections.volume_fulls import FullTable, publish_full_manifest
from packages.core.tests.copy_workers_support import as_the_pool
from packages.core.tests.unit.shared_arrow import jobs as job_jobs

_RACES: Final = "located"
_BINS: Final = "bins"

_RACE_COLUMNS: Final = (
    Column(name="item_key", column_type=STRING_TYPE),
    Column(name=SCOPE_COLUMN, column_type=STRING_TYPE),
    Column(name="amount", column_type=BIGINT_TYPE),
)

RESULTS = MovedSource(table=RESULTS_TABLE, key=(SCOPE_COLUMN, "geo_id"), scope_column=SCOPE_COLUMN, cuts=CUT_RULE)
RACES = MovedSource(table=_RACES, key=("item_key",), scope_column=SCOPE_COLUMN, cuts=CUT_RULE)
BINS = MovedSource(table=_BINS, key=(SCOPE_COLUMN, "geo_id"), scope_column=SCOPE_COLUMN, shared=True, cuts=CUT_RULE)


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


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    """the process workers the durable lists' blocks are read in, as the pod's reader-file workers."""
    made = ProcessWorkers(workers=1, name="delta-list-test")
    yield made
    await made.close()


@pytest.fixture
def night(tmp_path: Path) -> tuple[MovedLog, Path]:
    """the night's load of the results table, a million rows across 51 scopes, committed and on the volume: set up
    off the event loop (a sync fixture), as the writer made it in its own process."""
    root = tmp_path / "delta"
    log = MovedLog()
    rows = [(SCOPES[n % len(SCOPES)], n) for n in range(NIGHT_ROWS)]
    log.commit(RESULTS_TABLE, written_file(root, results_commit(rows), "v1-night"))
    return log, root


async def _moved(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    log: MovedLog,
    root: Path,
    sources: Sequence[MovedSource],
    start: dict[str, str],
    *,
    fold: bool = True,
    asks: NamedAsks | None = None,
    whole_on_reset: bool = False,
) -> MovedKeys:
    """the moves from ``start`` to the log's head; the writer's fold run first (``fold``), as it runs after each
    commit. No file is asked for unless ``asks`` is given (the default refuses any ask); ``whole_on_reset`` as
    ``moved_keys`` takes it."""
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
        asks=NamedAsks() if asks is None else asks,
        whole_on_reset=whole_on_reset,
    )


async def _until_true(condition: Callable[[], bool], seconds: float = 30.0) -> None:
    """wait, yielding to the loop, until ``condition()`` holds."""
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.01)


def _keys(moved: MovedKeys, table: str, cut: str) -> list[tuple[Any, ...]]:
    rows = moved.tables[table].of_cut(cut)
    assert rows is not None
    return list(zip(*(rows[column].to_pylist() for column in moved.tables[table].source.key), strict=True))


def _close(moved: MovedKeys) -> None:
    if moved.segment is not None:
        moved.segment.close()


async def test_a_five_row_move_at_night_size_reads_only_the_commit_in_range(
    pool: SharedArrowPool, lists: ProcessWorkers, night: tuple[MovedLog, Path]
) -> None:
    """Flips if the read is the table's size and not the move's: the night's million-row load before the cut's
    position is in the log and on the volume, and a 5-row move in VA reads one file of 5 rows, its 5 keys under
    VA's cut alone. The range is read from the durable delta list by the cut's list position: one block."""
    log, root = night
    log.fold(root)
    start = log.at(log.head())
    moved_rows = [("VA", 10 + n) for n in range(5)]
    log.commit(RESULTS_TABLE, written_file(root, results_commit(moved_rows), "v2-move"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None
        assert moved.files_read == 1, "the commits in range, not the night's"
        assert moved.key_rows_read == 5, "the rows of the files in range"
        assert moved.list_blocks_read == 1, "the list block holding the range, by name"
        assert _keys(moved, RESULTS_TABLE, "VA") == [("VA", 10 + n) for n in range(5)]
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
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1), ("VA", 2)]), "v1-a"))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 2), ("IL", 3)]), "v2-b"))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v3-c"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        assert moved.files_read == 3 and moved.key_rows_read == 5
        assert _keys(moved, RESULTS_TABLE, "VA") == [("VA", 1), ("VA", 2)]
        assert _keys(moved, RESULTS_TABLE, "IL") == [("IL", 3)]
        rows = moved.tables[RESULTS_TABLE].rows
        assert rows is not None and rows.num_rows == 3
    finally:
        _close(moved)


async def test_the_moved_keys_job_takes_the_kind_its_caller_set_and_is_ordinary_otherwise(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if 3tears' own moved-keys job, submitted with no kind of its own, does not take the kind its caller set
    (``job_kind``): a reset's whole rewrite then competes with the live loads for the workers again. Outside the
    block, the job is ordinary. The pool's one worker is held while each read's job asks for it, so the pool's
    waiting counts say the kind the job asked with."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1-a"))
    log.fold(root)
    started = tmp_path / "started"
    waited: list[dict[str, int]] = []
    read: list[MovedKeys] = []
    for round_, kind in enumerate((JobKind.REWRITE, None)):
        signals = tmp_path / f"signals-{round_}"
        signals.mkdir()
        busy = asyncio.ensure_future(
            pool.run(job_jobs.note_start_then_wait, str(started), f"busy-{round_}", str(signals), read=False)
        )
        holder = f"busy-{round_}"
        await _until_true(lambda: started.exists() and holder in started.read_text(encoding="utf-8").split())
        if kind is None:
            moving = asyncio.ensure_future(
                _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start}, fold=False)
            )
        else:
            with job_kind(kind):
                moving = asyncio.ensure_future(
                    _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start}, fold=False)
                )
        await _until_true(lambda: sum(pool.waiting.values()) == 1)
        waited.append(pool.waiting)
        (signals / "go").touch()
        await busy
        read.append(await moving)
        _close(read[-1])

    assert waited == [{"reader": 0, "background": 0, "rewrite": 1}, {"reader": 0, "background": 1, "rewrite": 0}]
    assert [moved.files_read for moved in read] == [1, 1], "each read ran its job"


async def test_a_file_keyed_otherwise_than_its_table_is_refused_as_a_key_mismatch_with_its_keys(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a delta file whose key is not the table's declared key is refused as a plain ``ValueError`` (a caller
    cannot tell a definition that does not match the writer from any other refusal but by the text), if it loses the
    table, the file and both keys on its way back from the worker, or if it stops being a ``ValueError``."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    file = written_file(root, results_commit([("VA", 1)]), "v1-a")
    log.commit(RESULTS_TABLE, file)
    declared = MovedSource(table=RESULTS_TABLE, key=("geo_id",), scope_column=SCOPE_COLUMN, cuts=CUT_RULE)
    with pytest.raises(DeltaKeyMismatchError) as raised:
        await _moved(pool, lists, log, root, [declared], {RESULTS_TABLE: start})
    refused = raised.value
    assert isinstance(refused, ValueError)
    assert (refused.table, refused.file) == (RESULTS_TABLE, file)
    assert (refused.found, refused.declared) == ((SCOPE_COLUMN, "geo_id"), ("geo_id",))
    again = pickle.loads(pickle.dumps(refused))
    assert type(again) is DeltaKeyMismatchError and again.args == refused.args
    assert (again.table, again.file, again.found, again.declared) == (
        refused.table,
        refused.file,
        refused.found,
        refused.declared,
    )


def test_another_refusal_of_moved_keys_is_not_a_key_mismatch() -> None:
    """Flips if a refusal that is not a file keyed otherwise is raised as :class:`DeltaKeyMismatchError`: a table's
    keys said known with a reason they are unknown stays a plain ``ValueError``."""
    with pytest.raises(ValueError, match="with reason") as raised:
        MovedTable(
            source=RESULTS,
            verdict=KeysVerdict.KNOWN,
            why=None,
            start="a",
            upto="b",
            reached="b",
            stopped_by=None,
            rows=None,
            prefixes=None,
            files_read=0,
            key_rows_read=0,
            reason=UnknownReason.FILE_UNREAD,
        )
    assert not isinstance(raised.value, DeltaKeyMismatchError)


async def test_a_delete_and_a_prefix_clear_are_carried(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a deleted key is dropped from the moved keys (a reader would keep a deleted row) or a prefix clear
    is lost (it would keep every row the clear removed)."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([], deletes=[("VA", 7)]), "v1-del"))
    cleared = results_commit([("IL", 100)], clears=[{SCOPE_COLUMN: "IL"}])
    log.add(
        RESULTS_TABLE,
        whole_table=True,
        prefixes=[{SCOPE_COLUMN: "IL"}],
        delta_file=written_file(root, cleared, "v2-clear"),
    )
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN
        assert _keys(moved, RESULTS_TABLE, "VA") == [("VA", 7)]
        assert _keys(moved, RESULTS_TABLE, "IL") == [("IL", 100)]
        assert prefixes_said(table.prefixes) == ({SCOPE_COLUMN: "IL"},)
    finally:
        _close(moved)


async def test_a_table_keyed_without_its_scope_files_keys_by_its_scope_column(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a table keyed by a locator value code naming no scope loses the scope its rows and delete markers carry in
    the scope column: its keys could not be filed under a cut."""
    root = tmp_path / "delta"
    log = MovedLog()
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN)
    delta.arrow(
        pa.table({"item_key": ["G1", "S2"], SCOPE_COLUMN: ["VA", "IL"], "amount": pa.array([1, 2], pa.int64())}),
        ["item_key", SCOPE_COLUMN, "amount"],
    )
    delta.deletes([("H9",)], scope="VA")
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    log.commit(_RACES, written_file(root, delta, "v1-located"))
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
    log = MovedLog()
    # a writer that does not record the scope on its markers: no scope column declared
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",))
    delta.arrow(
        pa.table({"item_key": ["G1", "S2"], SCOPE_COLUMN: ["VA", "IL"], "amount": pa.array([1, 2], pa.int64())}),
        ["item_key", SCOPE_COLUMN, "amount"],
    )
    delta.deletes([("H9",)])
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    log.commit(_RACES, written_file(root, delta, "v1-located"))
    moved = await _moved(pool, lists, log, root, [RACES], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.cuts().to_pylist() == sorted([EVERY_SCOPE_CUT, "IL", "VA"])
        assert sorted(_keys(moved, _RACES, "VA")) == [("G1",), ("H9",)]
        assert sorted(_keys(moved, _RACES, "IL")) == [("H9",), ("S2",)]
        assert sorted(_keys(moved, _RACES, "TX")) == [("H9",)], "a scope no row moved in still takes the delete"
        assert _keys(moved, _RACES, UNSCOPED) == []
        assert _keys(moved, _RACES, SHARED) == []
    finally:
        _close(moved)


def _races_commit(rows: Sequence[tuple[str, str]], clears: Sequence[dict[str, str]]) -> TableDelta:
    """a locator value-keyed commit: its clears, then its rows (locator value, scope), the scope in the scope column."""
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN)
    delta.clears(clears)
    if rows:
        delta.arrow(
            pa.table(
                {
                    "item_key": [value for value, _ in rows],
                    SCOPE_COLUMN: [scope for _, scope in rows],
                    "amount": pa.array([0] * len(rows), pa.int64()),
                }
            ),
            ["item_key", SCOPE_COLUMN, "amount"],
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
    log = MovedLog()
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    clears = [{"item_key": value} for value in ("VA-G", "US-P", "GONE", "TWICE")]
    log.commit(
        _RACES, written_file(root, _races_commit([("VA-G", "VA"), ("US-P", "US"), ("TWICE", "VA")], clears), "v1")
    )
    log.commit(_RACES, written_file(root, _races_commit([("TWICE", "IL")], []), "v2"))
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=SCOPE_COLUMN, locator="item_key", cuts=CUT_RULE)
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    plain = await _moved(pool, lists, log, root, [RACES], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.prefix_cuts is not None
        filed = dict(
            zip((p["item_key"] for p in prefixes_said(table.prefixes)), table.prefix_cuts.to_pylist(), strict=True)
        )
        assert filed == {"VA-G": "VA", "US-P": UNSCOPED, "GONE": EVERY_CUT, "TWICE": EVERY_CUT}
        assert table.clears_unplaced == 2, "a locator value the keys do not place is counted"
        assert plain.tables[_RACES].prefix_cuts is not None
        assert set(plain.tables[_RACES].prefix_cuts.to_pylist()) == {EVERY_CUT}
        assert plain.tables[_RACES].clears_unplaced == 0, "no locator: no locator value is named, nothing is counted"
    finally:
        _close(moved)
        _close(plain)


#: the race cleared with nothing written back, and its scope (the night files race ``I<n>`` under scope ``n % 51``)
_GONE_RACE: Final = "I7"
_GONE_SCOPE: Final = SCOPES[7]
#: the five races written back in VA in the same commit: the move's changed keys
_WRITTEN_RACES: Final = tuple(f"I{50 + 51 * n}" for n in range(5))


@pytest.fixture
def race_night(tmp_path: Path) -> tuple[MovedLog, Path]:
    """the night's load of a table keyed without its scope (by race, its scope in the scope column), a million rows
    across 51 scopes, committed and on the volume, off the event loop as the writer made it."""
    root = tmp_path / "delta"
    log = MovedLog()
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN)
    delta.arrow(
        pa.table(
            {
                "item_key": pa.array([f"I{n}" for n in range(NIGHT_ROWS)], pa.string()),
                SCOPE_COLUMN: pa.array([SCOPES[n % len(SCOPES)] for n in range(NIGHT_ROWS)], pa.string()),
                "amount": pa.array(np.zeros(NIGHT_ROWS, dtype=np.int64)),
            }
        ),
        ["item_key", SCOPE_COLUMN, "amount"],
    )
    log.commit(_RACES, written_file(root, delta, "v1-race-night"))
    return log, root


def _race_gone(scope: str | None) -> TableDelta:
    """one commit: race :data:`_GONE_RACE` cleared (in ``scope``, as the writer's caller names it, or naming none) and
    nothing of it written back; five other races written in VA."""
    delta = TableDelta(name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN)
    delta.clears([{"item_key": _GONE_RACE}], scope=scope)
    delta.arrow(
        pa.table(
            {
                "item_key": pa.array(list(_WRITTEN_RACES), pa.string()),
                SCOPE_COLUMN: pa.array(["VA"] * len(_WRITTEN_RACES), pa.string()),
                "amount": pa.array([1] * len(_WRITTEN_RACES), pa.int64()),
            }
        ),
        ["item_key", SCOPE_COLUMN, "amount"],
    )
    return delta


def _cuts_taking(moved: MovedKeys) -> list[str]:
    """every cut of the night (each scope's, the unscoped cut, the shared cut) that takes a group of the race table's
    cleared prefixes, as the update's writer takes them (``moved_keys.clears_of_cut``)."""
    table = moved.tables[_RACES]
    assert table.clears is not None
    return [cut for cut in (*SCOPES, UNSCOPED, SHARED) if len(clears_of_cut(table.clears, cut, CUT_RULE))]


async def test_a_race_cleared_with_nothing_written_back_lands_in_its_scopes_cut_alone_at_night_size(
    pool: SharedArrowPool, lists: ProcessWorkers, race_night: tuple[MovedLog, Path]
) -> None:
    """Flips if a race cleared with nothing written back, its scope named by the writer (``delete_prefixes
    (delta_scope=)``, carried in the change file beside the prefix), is filed into any cut but its scope's, or reads
    more than the move to place it: at night size (a million rows across 51 scopes before the cut), the clear and five
    changed keys read one file of 5 key rows from one list block, the clear lands in exactly one cut, no other cut
    takes it, and nothing is counted every cut. The scope costs no row read: it is in the file. The same commit
    naming no scope is still every cut's (52 cuts), and counted, as before."""
    log, root = race_night
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=SCOPE_COLUMN, locator="item_key", cuts=CUT_RULE)
    log.fold(root)
    start = log.at(log.head())
    log.commit(_RACES, written_file(root, _race_gone(_GONE_SCOPE), "v2-race-gone"))
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.verdict is KeysVerdict.KNOWN
        assert moved.files_read == 1, "the commit in range, not the night's"
        assert moved.key_rows_read == 5, "the five keys written; the clear is no key row, its scope in the file"
        assert moved.list_blocks_read == 1
        assert _keys(moved, _RACES, "VA") == sorted((race,) for race in _WRITTEN_RACES)
        assert prefixes_said(table.prefixes) == ({"item_key": _GONE_RACE},)
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == [_GONE_SCOPE]
        assert table.clears_unplaced == 0, "a scoped clear is never counted every cut"
        assert _cuts_taking(moved) == [_GONE_SCOPE], "exactly one cut's file takes the clear"
    finally:
        _close(moved)
    # the same clear whose writer named no scope: nothing in the range places it, so every cut takes it, counted
    after = log.at(log.head())
    log.commit(_RACES, written_file(root, _race_gone(None), "v3-race-gone-unscoped"))
    unplaced = await _moved(pool, lists, log, root, [located], {_RACES: after})
    try:
        table = unplaced.tables[_RACES]
        assert unplaced.files_read == 1 and unplaced.key_rows_read == 5
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == [EVERY_CUT]
        assert table.clears_unplaced == 1
        assert _cuts_taking(unplaced) == [*SCOPES, UNSCOPED], "52 cuts: every scope's and the unscoped one"
    finally:
        _close(unplaced)


class _CopyDropSource:
    """a direct pool's generation source: keeps each advance's record as it writes it."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def current(self, table_name: str) -> str:
        return f"{INCARNATION}:{len(self.records)}"

    async def advance(self, table_name: str) -> str:
        return f"{INCARNATION}:{len(self.records) + 1}"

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
        return f"{INCARNATION}:{len(self.records)}"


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
    race_night: tuple[MovedLog, Path],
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
        delta_scope=SCOPE_COLUMN,
    )

    class _Race(BaseEntity):
        primary_key_field = "item_key"

    source, registry = _CopyDropSource(), CollectionRegistry()
    registry.set_generation_source(source)
    base = collection_for_schema(schema, entity_class=_Race)
    races = type("_Races", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    races.l3_pool = ConnOnlyPool()
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=SCOPE_COLUMN, locator="item_key", cuts=CUT_RULE)
    log.fold(root)
    start = log.at(log.head())
    conn = _StatementsConn()
    async with CallerTransaction(conn) as transaction:
        transaction.record_copy_only_prefixes(races, [{"item_key": _GONE_RACE}], scope=_GONE_SCOPE)
        await races.save_rows(
            [{"item_key": race, SCOPE_COLUMN: "VA", "amount": 1} for race in _WRITTEN_RACES], conn=conn
        )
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
        assert prefixes_said(table.prefixes) == ({"item_key": _GONE_RACE},)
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
    race_night: tuple[MovedLog, Path],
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
        delta_scope=SCOPE_COLUMN,
    )

    class _Race(BaseEntity):
        primary_key_field = "item_key"

    source, registry = _CopyDropSource(), CollectionRegistry()
    registry.set_generation_source(source)
    base = collection_for_schema(schema, entity_class=_Race)
    races = type("_Races", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    store = _LoadingStore()
    races.l3_pool = store
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=SCOPE_COLUMN, locator="item_key", cuts=CUT_RULE)
    log.fold(root)
    start = log.at(log.head())
    rows = pa.table(
        {
            "item_key": pa.array(list(_WRITTEN_RACES), pa.string()),
            SCOPE_COLUMN: pa.array(["VA"] * len(_WRITTEN_RACES), pa.string()),
            "amount": pa.array([1] * len(_WRITTEN_RACES), pa.int64()),
        }
    )
    await races.load_files(
        [LoadFile(url="https://bucket/races.parquet", rows=rows.num_rows)],
        columns=["item_key", SCOPE_COLUMN, "amount"],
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
        assert prefixes_said(table.prefixes) == ({"item_key": _GONE_RACE},)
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
    log = MovedLog()
    start = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    delta = _races_commit([("R-OLD", "VA"), ("R-NEW", "VA")], [])
    delta.copy_clears([{"item_key": "R-OLD"}], scope="VA")
    log.add(
        _RACES,
        whole_table=True,
        prefixes=[{"item_key": "R-OLD"}, {"item_key": "R-NEW"}],
        copy_prefixes=[{"item_key": "R-OLD"}],
        delta_file=written_file(root, delta, "v1-two-runs"),
    )
    located = MovedSource(table=_RACES, key=("item_key",), scope_column=SCOPE_COLUMN, locator="item_key", cuts=CUT_RULE)
    moved = await _moved(pool, lists, log, root, [located], {_RACES: start})
    try:
        table = moved.tables[_RACES]
        assert table.verdict is KeysVerdict.KNOWN
        assert _keys(moved, _RACES, "VA") == [("R-NEW",)]
        assert moved.key_rows_read == 1, "the older run's row is no moved key"
        assert prefixes_said(table.prefixes) == ({"item_key": "R-OLD"},)
        assert table.prefix_cuts is not None and table.prefix_cuts.to_pylist() == ["VA"]
    finally:
        _close(moved)


async def test_unscoped_rows_and_a_shared_table_land_in_their_own_cuts_only(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a row held under ``US`` lands in a scope's cut, or a shared table's keys (held under ``US`` or a
    scope) are filed under a scope: a reader of one scope would get unscoped rows."""
    root = tmp_path / "delta"
    log = MovedLog()
    start_results = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    start_bins = log.add(_BINS, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("US", 1), ("VA", 2)]), "v1-us"))
    bins = TableDelta(name=_BINS, types=rail_arrow_types(RESULT_COLUMNS), key=(SCOPE_COLUMN, "geo_id"))
    bins.arrow(
        pa.table(
            {SCOPE_COLUMN: ["US", "VA"], "geo_id": pa.array([5, 6], pa.int64()), "amount": pa.array([1, 1], pa.int64())}
        ),
        [SCOPE_COLUMN, "geo_id", "amount"],
    )
    log.commit(_BINS, written_file(root, bins, "v1-bins"))
    moved = await _moved(pool, lists, log, root, [RESULTS, BINS], {RESULTS_TABLE: start_results, _BINS: start_bins})
    try:
        assert _keys(moved, RESULTS_TABLE, UNSCOPED) == [("US", 1)]
        assert _keys(moved, RESULTS_TABLE, "VA") == [("VA", 2)]
        assert moved.tables[_BINS].cuts().to_pylist() == [SHARED]
        assert _keys(moved, _BINS, SHARED) == [("US", 5), ("VA", 6)]
        assert _keys(moved, _BINS, "VA") == []
        rows = moved.tables[RESULTS_TABLE].rows
        assert rows is not None and set(rows[CUT_COLUMN].to_pylist()) == {UNSCOPED, "VA"}
    finally:
        _close(moved)


async def test_an_unconfirmed_record_stops_the_range_and_a_superseded_one_does_not(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if an unconfirmed file is read as the change (rows L3 may never have taken), the position reached does
    not stop before it, or a superseded intent stops the range for ever."""
    root = tmp_path / "delta"
    log = MovedLog()
    prefixes = [{SCOPE_COLUMN: "IL"}]
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    load = results_commit([("IL", 1)], clears=prefixes)
    loaded = written_file(root, load, "v1-load")
    log.add(
        RESULTS_TABLE,
        whole_table=True,
        prefixes=prefixes,
        delta_file=loaded,
        delta_file_unconfirmed=True,
        unconfirmed_writer="write-ledger.hub.1",
    )
    landed = log.add(RESULTS_TABLE, whole_table=True, prefixes=prefixes, delta_file=loaded)
    failed = results_commit([("IL", 2)], clears=prefixes)
    stop = log.add(
        RESULTS_TABLE,
        whole_table=True,
        prefixes=prefixes,
        delta_file=written_file(root, failed, "v2-failed"),
        delta_file_unconfirmed=True,
    )
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 3)]), "v3-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN
        assert table.reached == landed and table.stopped_by == stop and table.stopped_why == STOPPED_UNCONFIRMED
        # the landed load's file once, and the stop's own file for its confirmed mark (its rows not taken); nothing past
        assert moved.files_read == 2 and moved.key_rows_read == 2, "nothing past the stop"
        assert _keys(moved, RESULTS_TABLE, "IL") == [("IL", 1)]
        assert table.cuts().to_pylist() == ["IL"]
    finally:
        _close(moved)


async def test_an_unconfirmed_record_whose_file_was_confirmed_from_l3_does_not_stop_the_range(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a failed load's file the writer wrote again from L3 (its record stays unconfirmed) stops the cut for
    ever: 3tears' rule passes it, as a copy applies it, so the range goes on past it."""
    root = tmp_path / "delta"
    log = MovedLog()
    prefixes = [{SCOPE_COLUMN: "IL"}]
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    again = written_file(root, results_commit([("IL", 2)], clears=prefixes), "v1-failed", confirmed=True)
    log.add(RESULTS_TABLE, whole_table=True, prefixes=prefixes, delta_file=again, delta_file_unconfirmed=True)
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 3)]), "v2-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.reached == log.head()
        assert _keys(moved, RESULTS_TABLE, "IL") == [("IL", 2)] and _keys(moved, RESULTS_TABLE, "VA") == [("VA", 3)]
    finally:
        _close(moved)


async def test_a_commit_too_big_to_list_is_known_from_its_file_and_cleanup_is_skipped(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a keys-unknown record (its keys only in its file, which a lost one is never recreated as) makes the
    table's keys unknown where its file names every key, or quiet-time cleanup's record (no file; it moves no key a reader of
    the copy sees) reads as a record naming no file."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.add(
        RESULTS_TABLE,
        keys_unknown=True,
        delta_file=written_file(root, results_commit([("VA", 1), ("VA", 2)]), "v1-big"),
    )
    log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["VA", "9"])], cleanup_floor=7)
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("IL", 3)]), "v2-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None and table.reached == log.head()
        assert moved.files_read == 2 and moved.key_rows_read == 3
        assert _keys(moved, RESULTS_TABLE, "VA") == [("VA", 1), ("VA", 2)] and _keys(moved, RESULTS_TABLE, "IL") == [
            ("IL", 3)
        ]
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
    log = MovedLog()
    start_results = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    start_races = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    if bad == "reset":
        log.add(RESULTS_TABLE, whole_table=True, reason=RESET_REASON)
    elif bad == "recreated_partial":
        log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1-part", partial=True))
    gapped = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 2)]), "v2-after"))
    located = TableDelta(
        name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN
    )
    located.arrow(
        pa.table({"item_key": ["G1"], SCOPE_COLUMN: ["VA"], "amount": pa.array([1], pa.int64())}), ["item_key"]
    )
    log.commit(_RACES, written_file(root, located, "v1-located"))
    fold = True
    if bad == "no_list":
        # the writer has listed the locator values alone
        log.fold(root, [_RACES])
        fold = False
    elif bad == "before_list":
        # the results' list starts after the cut's position
        log.fold(root, [RESULTS_TABLE], starts_after=int(start_races.rpartition(":")[2]))
    elif bad == "list_gap":
        # the writer was down past the log's retention: the commit after the cut's position is a gap in the list
        log.fold(root, [RESULTS_TABLE], gap=int(gapped.rpartition(":")[2]))
    elif bad == "list_behind_log":
        # the results' list reaches the cut's position alone, and the log no longer holds what follows it
        log.fold(root, [RESULTS_TABLE], upto=int(start_results.rpartition(":")[2]))
        log.fold(root, [_RACES])
        log.first = int(start_races.rpartition(":")[2]) + 1
        fold = False
    elif bad == "incarnation":
        start_results = "other:1"
    moved = await _moved(
        pool, lists, log, root, [RESULTS, RACES], {RESULTS_TABLE: start_results, _RACES: start_races}, fold=fold
    )
    try:
        results = moved.tables[RESULTS_TABLE]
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


def _quiet_before_its_list(root: Path, *, between: int = 0) -> tuple[MovedLog, str, str]:
    """a reset's world (cobalt dev 2026-12-16): the results table written once at its cut's position and quiet since,
    the races written after (``between`` more times before their position); both lists begun again after the races'
    position, the results' holding none of its records. Blocking. Returns the log, the results' position and the
    races'."""
    log = MovedLog()
    start_results = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    for _ in range(between):
        log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    start_races = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    located = TableDelta(
        name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN
    )
    located.arrow(
        pa.table({"item_key": ["G1"], SCOPE_COLUMN: ["VA"], "amount": pa.array([1], pa.int64())}), ["item_key"]
    )
    log.commit(_RACES, written_file(root, located, "v1-located"))
    log.fold(root, starts_after=int(start_races.rpartition(":")[2]))
    return log, start_results, start_races


def _published_mark(root: Path, floor: str, data: str | None) -> None:
    """the writer's full holding the results table at ``floor``, saying its newest data record at or before it is
    ``data`` (``FullTable.data_mark``); None says none (an older writer, a rebuild). Blocking."""
    mark = None if data is None else (floor, data)
    publish_full_manifest(root, term=1, tables={RESULTS_TABLE: FullTable(version=floor, data_mark=mark)})


@pytest.mark.parametrize("mark", ["unchanged", "moved", "none", "no-full"])
async def test_a_quiet_table_before_its_restarted_list_is_judged_by_the_writers_data_mark(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path, mark: str
) -> None:
    """Flips if a table whose position stands before its restarted list is answered by anything but the writer's data
    mark: with the current full's mark at or before the position (its data unchanged since), no key moved and it reads
    on to the copy's position; with the mark past the position (a write between), no mark for the floor, or no full at
    all, it stays ``before_list``, loud, never "unchanged" without proof. Fails on the code before it, which answered
    ``before_list`` whatever the mark said (cobalt dev 2026-12-16: 746 of 767 cuts failed at every move for three
    quiet geography tables after a reset)."""
    root = tmp_path / "delta"
    log, start_results, start_races = await asyncio.to_thread(_quiet_before_its_list, root)
    head = log.head()
    if mark != "no-full":
        data = {"unchanged": start_results, "moved": start_races, "none": None}[mark]
        await asyncio.to_thread(_published_mark, root, head, data)
    moved = await _moved(
        pool, lists, log, root, [RESULTS, RACES], {RESULTS_TABLE: start_results, _RACES: start_races}, fold=False
    )
    try:
        results = moved.tables[RESULTS_TABLE]
        if mark == "unchanged":
            assert results.verdict is KeysVerdict.KNOWN and results.why is None and results.reason is None
            assert results.rows is None and results.of_cut("VA") is None, "no key of the quiet table moved"
            assert results.reached == head, "its position moves on to the copy's"
        else:
            assert results.verdict is KeysVerdict.UNKNOWN and results.reason is UnknownReason.BEFORE_LIST
            assert results.reached_at is None
        races_moved = moved.tables[_RACES]
        assert races_moved.verdict is KeysVerdict.KNOWN and _keys(moved, _RACES, "VA") == [("G1",)]
    finally:
        _close(moved)


@pytest.mark.parametrize("span", ["at", "past", "lifted-to-upto"])
async def test_an_empty_span_before_its_restarted_list_is_known_with_no_key_and_no_list_read(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path, span: str
) -> None:
    """Flips if a table whose position is at or past the token it reads up to (an empty span: nothing can have moved)
    is answered by the durable list rather than known with no key: ``at``, the cobalt dev case of 2026-12-16 (quiet
    geography tables, position == the copy's token 945032, before their restarted lists, the writer's data mark
    vouching them: lifted to that same token, then answered ``before_list`` forever, 746 cuts failing at every move);
    ``past``, the position past the copy's token; ``lifted-to-upto``, a position before the copy's token that the data
    mark lifts to exactly it (its keys "none when it is E", never read again from the list). No list block, placing
    job or manifest read for it past the one placing of a position before the copy's token. Fails on the code before
    it, which answered ``at`` and ``lifted-to-upto`` ``before_list`` and read the list for ``past``."""
    root = tmp_path / "delta"
    log, start_results, start_races = await asyncio.to_thread(_quiet_before_its_list, root, between=1)
    head = log.head()
    # the writer's full vouches the results unchanged since their position (its mark at it, its floor the head)
    await asyncio.to_thread(_published_mark, root, head, start_results)
    # a token after the results' position and before both restarted lists
    before_lists = f"{start_results.rpartition(':')[0]}:{int(start_results.rpartition(':')[2]) + 1}"
    start, upto = {
        "at": (start_results, start_results),
        "past": (before_lists, start_results),
        "lifted-to-upto": (start_results, before_lists),
    }[span]
    lifted = REGISTRY.get_sample_value("moved_keys_quiet_lifted_total", {"table": RESULTS_TABLE}) or 0.0
    moved = await moved_keys(
        pool, log, [RESULTS], {RESULTS_TABLE: start}, {RESULTS_TABLE: upto}, root, list_workers=lists, asks=NamedAsks()
    )
    try:
        results = moved.tables[RESULTS_TABLE]
        assert results.verdict is KeysVerdict.KNOWN and results.reason is None and results.why is None, (
            f"an empty span was answered {results.why!r}"
        )
        assert results.rows is None and results.of_cut("VA") is None and results.prefixes is None, "a key moved"
        assert results.files_read == 0 and results.key_rows_read == 0 and results.list_blocks_read == 0
        # the position before the copy's token is placed once (before its list), then lifted: nothing read after
        placings = 1 if span == "lifted-to-upto" else 0
        assert len(moved.list_costs) == placings, "the durable list was read for an empty span"
        assert results.reached == upto
        if span != "lifted-to-upto":
            # at or past the copy's token, nothing to lift: no manifest read, no lift said
            after = REGISTRY.get_sample_value("moved_keys_quiet_lifted_total", {"table": RESULTS_TABLE}) or 0.0
            assert after == lifted, "an empty span was lifted by the data mark"
    finally:
        _close(moved)


async def test_a_span_with_a_record_in_it_is_still_read_from_the_list(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a position before the token it reads up to (``S < E``, one incarnation) is answered known-empty with
    no read: the range is read from the durable list and its keys named, as before the empty-span rule."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        results = moved.tables[RESULTS_TABLE]
        assert results.verdict is KeysVerdict.KNOWN and results.reached == log.head()
        assert results.list_blocks_read > 0 and results.files_read == 1
        assert _keys(moved, RESULTS_TABLE, "VA") == [("VA", 1)]
    finally:
        _close(moved)


def _reset_file(root: Path, rows: Sequence[tuple[str, int]], name: str) -> str:
    """a reset's file as a writer from 0.97 writes it: the empty prefix (every row of the table), then the rows the
    reset's transaction wrote after it."""
    reset = results_commit(rows)
    reset.prefixes = ({},)
    return written_file(root, reset, name)


#: keyed commits of the results on each side of a reset (each one key)
_AROUND_RESET: Final = 6


async def test_a_reset_written_whole_is_read_without_a_key_and_says_what_a_read_of_every_key_says(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a range whose list names a reset, read for a caller writing resets whole, decodes a key of the reset
    table, or says anything else than a read of every key: the verdict, the reach and its list place, the prefixes
    and the cuts they name. The other table's keys are read as ever. WHY (dev replay, 2026-12-12): each set's read
    after a reset decoded 15 to 17 million key rows of the range, then every cut was answered the reset."""
    root = tmp_path / "delta"
    log = MovedLog()
    start_results = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    start_races = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    for at in range(_AROUND_RESET):
        log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 100 + at)]), f"v{at}-before"))
    log.add(
        RESULTS_TABLE,
        whole_table=True,
        reason=RESET_REASON,
        delta_file=_reset_file(root, [("VA", 1), ("IL", 2), ("VA", 3)], "v-reset"),
    )
    for at in range(_AROUND_RESET):
        log.commit(RESULTS_TABLE, written_file(root, results_commit([("IL", 200 + at)]), f"v{at}-after"))
    located = TableDelta(
        name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN
    )
    located.arrow(
        pa.table({"item_key": ["G1"], SCOPE_COLUMN: ["VA"], "amount": pa.array([1], pa.int64())}), ["item_key"]
    )
    log.commit(_RACES, written_file(root, located, "v1-located"))
    start = {RESULTS_TABLE: start_results, _RACES: start_races}
    every = await _moved(pool, lists, log, root, [RESULTS, RACES], start)
    whole = await _moved(pool, lists, log, root, [RESULTS, RACES], start, fold=False, whole_on_reset=True)
    try:
        read, unread = every.tables[RESULTS_TABLE], whole.tables[RESULTS_TABLE]
        assert read.key_rows_read == 2 * _AROUND_RESET + 3 and not read.keys_unread
        assert unread.key_rows_read == 0 and unread.rows is None and unread.keys_unread, "a reset's key was decoded"
        assert whole.keys_unread and not every.keys_unread
        assert unread.files_read == read.files_read, "each record's file is judged, by its words"
        assert (unread.verdict, unread.reached, unread.recorded, unread.stopped_by, unread.stopped_why) == (
            read.verdict,
            read.reached,
            read.recorded,
            read.stopped_by,
            read.stopped_why,
        )
        assert unread.prefixes is not None and read.prefixes is not None
        assert unread.prefixes.equals(read.prefixes)
        assert unread.clears is not None and read.clears is not None
        assert unread.clears.column(CUT_COLUMN).to_pylist() == read.clears.column(CUT_COLUMN).to_pylist() == [EVERY_CUT]
        races_every, races_whole = every.tables[_RACES], whole.tables[_RACES]
        assert races_whole.key_rows_read == races_every.key_rows_read == 1 and not races_whole.keys_unread
        assert _keys(whole, _RACES, "VA") == _keys(every, _RACES, "VA") == [("G1",)]
    finally:
        _close(every)
        _close(whole)


async def test_a_range_naming_a_reset_that_stops_before_it_is_read_for_its_keys_as_ever(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a range whose list names a reset, but whose walk stops before it (an unconfirmed record first), is
    left without its keys for a caller writing resets whole: the keys before the stop are the change, read as a read
    of every key reads them."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    landed = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1), ("IL", 2)]), "v1-landed"))
    # a load whose request failed: its file named unconfirmed, on its whole-table record of the load's prefixes
    prefixes = [{SCOPE_COLUMN: "IL"}]
    stop = log.add(
        RESULTS_TABLE,
        whole_table=True,
        prefixes=prefixes,
        delta_file=written_file(root, results_commit([("IL", 9)], clears=prefixes), "v2-unconfirmed"),
        delta_file_unconfirmed=True,
    )
    log.add(
        RESULTS_TABLE,
        whole_table=True,
        reason=RESET_REASON,
        delta_file=_reset_file(root, [("VA", 3)], "v3-reset"),
    )
    every = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    whole = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start}, fold=False, whole_on_reset=True)
    try:
        read, again = every.tables[RESULTS_TABLE], whole.tables[RESULTS_TABLE]
        assert again.reached == read.reached == landed and again.stopped_by == read.stopped_by == stop
        assert not again.keys_unread and again.key_rows_read == read.key_rows_read
        assert _keys(whole, RESULTS_TABLE, "VA") == _keys(every, RESULTS_TABLE, "VA") == [("VA", 1)]
        assert _keys(whole, RESULTS_TABLE, "IL") == _keys(every, RESULTS_TABLE, "IL") == [("IL", 2)]
    finally:
        _close(every)
        _close(whole)


async def test_a_file_the_writer_recreated_is_taken_as_the_original(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a file the writer rebuilt from L3 (marked recreated, not partial) makes the table's keys unknown (every
    lost file a table that cannot advance) or is read for less than its keys: 3tears' rule takes it as the original, its key
    set the commit's (``epoch_change.delta_range_keys``: "a file the writer recreated ... is taken as the original")."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1-again", recreated=True))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 2)]), "v2-after"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None and table.reached == log.head()
        assert moved.files_read == 2 and _keys(moved, RESULTS_TABLE, "VA") == [("VA", 1), ("VA", 2)]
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
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    first_commit = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    lost = log.commit(RESULTS_TABLE, f"{RESULTS_TABLE}/v2-lost.arrow")
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 3)]), "v3"))
    asks = NamedAsks(
        "recreated", rebuild=lambda: written_file(root, results_commit([("VA", 2)]), "v2-lost", recreated=True)
    )
    first = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start}, asks=asks)
    try:
        table = first.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None
        assert table.stopped_by == lost and table.stopped_why == STOPPED_FILE_UNREAD and table.asked == "recreated"
        assert asks.asked == [(RESULTS_TABLE, f"{RESULTS_TABLE}/v2-lost.arrow", lost)]
        assert table.reached == first_commit and table.reached_at is not None
        assert table.reached_at.token == first_commit
        assert _keys(first, RESULTS_TABLE, "VA") == [("VA", 1)] and first.files_read == 1
    finally:
        _close(first)
    again = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: table.recorded})
    try:
        table = again.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.asked is None
        assert table.reached == log.head()
        assert _keys(again, RESULTS_TABLE, "VA") == [("VA", 2), ("VA", 3)] and again.files_read == 2
    finally:
        _close(again)


def _counted(name: str, **labels: str) -> float:
    """the results table's sample of the moved keys' counter ``name`` with ``labels``, in this process so far."""
    return REGISTRY.get_sample_value(name, {"table": RESULTS_TABLE, **labels}) or 0.0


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
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    lost = log.commit(RESULTS_TABLE, f"{RESULTS_TABLE}/v2-lost.arrow")
    asked_before = _counted("moved_keys_file_asks_total", answer=answer)
    waits_before = _counted("moved_keys_waits_total", reason=STOPPED_FILE_UNREAD)
    unknown_before = _counted("moved_keys_unknown_total", reason=STOPPED_FILE_UNREAD)
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start}, asks=NamedAsks(answer))
    try:
        # the ask counted once by the writer's answer; then once as keys unknown, or once as a wait asked again
        assert _counted("moved_keys_file_asks_total", answer=answer) - asked_before == 1
        assert _counted("moved_keys_waits_total", reason=STOPPED_FILE_UNREAD) - waits_before == (0 if never else 1)
        assert _counted("moved_keys_unknown_total", reason=STOPPED_FILE_UNREAD) - unknown_before == (1 if never else 0)
        table = moved.tables[RESULTS_TABLE]
        assert table.asked == answer and table.answered == RecreateAnswer(RecreateOutcome(answer))
        assert table.reason is (UnknownReason.FILE_UNREAD if never else None)
        if never:
            assert table.verdict is KeysVerdict.UNKNOWN and table.why == f"{STOPPED_FILE_UNREAD}: {answer}"
            assert table.rows is None and table.stopped_by is None and table.recorded == log.head()
        else:
            assert table.verdict is KeysVerdict.KNOWN and table.why is None
            assert table.stopped_by == lost and table.stopped_why is WaitReason.FILE_UNREAD
            assert _keys(moved, RESULTS_TABLE, "VA") == [("VA", 1)]
    finally:
        _close(moved)


async def test_a_named_ask_answered_in_words_this_version_does_not_know_is_asked_again_and_labelled_so(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a writer's answer this version does not know (a newer writer's word, with detail after it) is
    labelled in ``moved_keys_file_asks_total`` as anything but ``unrecognised`` (``other`` hid it among every other
    word), is read as another word's outcome, or makes the table's keys unknown: it is asked again on the next pass,
    the range stopped at its record, the answer's text whole for the log."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    lost = log.commit(RESULTS_TABLE, f"{RESULTS_TABLE}/v2-lost.arrow")
    answer = "rebuilt_elsewhere: by a newer writer"
    asked_before = _counted("moved_keys_file_asks_total", answer="unrecognised")
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start}, asks=NamedAsks(answer))
    try:
        assert _counted("moved_keys_file_asks_total", answer="unrecognised") - asked_before == 1
        table = moved.tables[RESULTS_TABLE]
        assert table.answered == RecreateAnswer(RecreateOutcome.UNRECOGNISED, answer) and table.asked == answer
        assert table.verdict is KeysVerdict.KNOWN and table.reason is None and table.why is None
        assert table.stopped_by == lost and table.stopped_why is WaitReason.FILE_UNREAD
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
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    listed = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    log.fold(root)
    held = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 2)]), "v2-held"))
    log.missing.add(int(held.rpartition(":")[2]))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 3)]), "v3"))
    waits_before = _counted("moved_keys_waits_total", reason="record_missing")
    first = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: log.at(start)})
    try:
        assert _counted("moved_keys_waits_total", reason="record_missing") - waits_before == 1
        table = first.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "a passing reason made the keys unknown"
        assert table.stopped_by == held and table.stopped_why == "record_missing"
        assert table.reached == listed and table.recorded == log.at(listed)
        assert _keys(first, RESULTS_TABLE, "VA") == [("VA", 1)] and first.files_read == 1 and first.key_rows_read == 1
        # the list's one block, opened once: the part before the stop is 3tears' answer's own (DeltaListRange.held)
        assert first.list_blocks_read == 1
    finally:
        _close(first)
    # the record is there now; the writer's fold lists it and the rest
    log.missing.clear()
    again = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: table.recorded})
    try:
        table = again.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.stopped_why is None
        assert table.reached == log.head() and table.recorded == log.at(log.head())
        assert _keys(again, RESULTS_TABLE, "VA") == [("VA", 2), ("VA", 3)] and again.files_read == 2
    finally:
        _close(again)


class _DroppedLog(MovedLog):
    """a log that dropped records for good (``dropped``): its walk over one is not complete under the mark's own
    incarnation, its front not past the mark, as 3tears' log walk answers a record gone for good (``RECORD_DROPPED``);
    the records it holds are still answered."""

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
        return EpochWalk(changes=held, complete=False, first_missing=f"{INCARNATION}:{low + 1}", reason=RECORD_DROPPED)


async def test_a_record_the_log_dropped_for_good_is_final_never_a_wait(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a record the log dropped for good (3tears' ``record_dropped``: the walk stopped short of the copy's
    position under the cut's own log, the log's front not past the cut) is taken as a wait: the cut then stopped at
    the list's last position every pass, for ever, since nothing brings the record back. It is final, the reason the
    list already answers when the log let go of records it had not reached (``list_behind_log``): the table's keys are
    unknown this pass, no wait is counted, and the cut takes the path a lost log already takes."""
    root = tmp_path / "delta"
    log = _DroppedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    log.fold(root)
    gone = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 2)]), "v2-gone"))
    log.dropped.add(int(gone.rpartition(":")[2]))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 3)]), "v3"))
    waits_before = _counted("moved_keys_waits_total", reason="record_missing")
    unknown_before = _counted("moved_keys_unknown_total", reason="list_behind_log")
    # the writer's list holds the records through v1; the rest the reader walks from the log
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: log.at(start)}, fold=False)
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.UNKNOWN and table.reason is UnknownReason.LIST_BEHIND_LOG
        assert table.stopped_why is None and table.stopped_by is None, "a dropped record is never a wait"
        assert _counted("moved_keys_waits_total", reason="record_missing") - waits_before == 0
        assert _counted("moved_keys_unknown_total", reason="list_behind_log") - unknown_before == 1
    finally:
        _close(moved)


async def test_a_table_the_log_s_walk_left_unknown_says_which_walk_decided_it(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a table whose keys are unknown because the log's walk past its list stopped short
    (``list_behind_log``) does not say which walk decided it: the walk's own reason (here ``record_dropped``), where it
    started and where it was asked to reach (``MovedTable.detail``, what the consumer's cannot-advance line names,
    3tears ``CannotAdvance.why``); or if saying so changes the reason or its word (both stay ``list_behind_log``). Why
    (dev round 2, 2026-12-10): 612 cuts logged ``list_behind_log`` alone."""
    root = tmp_path / "delta"
    log = _DroppedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    listed = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    log.fold(root)
    gone = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 2)]), "v2-gone"))
    log.dropped.add(int(gone.rpartition(":")[2]))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 3)]), "v3"))
    moved = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: log.at(start)}, fold=False)
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.reason is UnknownReason.LIST_BEHIND_LOG and table.why == "list_behind_log"
        assert table.detail is not None, "the walk that decided it is said"
        for said in ("record_dropped", f"from {listed}", f"to {table.upto}"):
            assert said in table.detail, (said, table.detail)
    finally:
        _close(moved)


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
    log = MovedLog()

    def spanned() -> tuple[str, str, str]:
        # the writer's 300 commits and its fold, off the event loop as the writer made them in its own process: on
        # the loop they stalled it past the stall limit on a loaded runner (testament: 4 of 11 runs, 2026-12-03)
        start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
        for n in range(_SPANNED):
            log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", n)]), f"v{n}"))
        listed = log.head()
        log.fold(root)
        held = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", _SPANNED)]), "v-held"))
        return start, listed, held

    start, listed, held = await asyncio.to_thread(spanned)
    log.missing.add(int(held.rpartition(":")[2]))
    first = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: log.at(start)})
    try:
        table = first.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by == held
        assert table.stopped_why == "record_missing" and table.reached == listed
        assert first.files_read == _SPANNED and len(_keys(first, RESULTS_TABLE, "VA")) == _SPANNED
        assert first.list_blocks_read == 3, "the three blocks the listed part spans, each once"
    finally:
        _close(first)
    log.missing.clear()
    again = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: table.recorded})
    try:
        table = again.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_why is None and table.reached == log.head()
        assert _keys(again, RESULTS_TABLE, "VA") == [("VA", _SPANNED)] and again.files_read == 1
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
    log = MovedLog()
    log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.fold(root)
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.missing.add(int(start.rpartition(":")[2]))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    first = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start})
    try:
        table = first.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None
        assert table.stopped_why == "record_missing" and table.stopped_by is None
        assert table.reached == start and table.reached_at is None and table.recorded == start
        assert table.rows is None and first.files_read == 0
    finally:
        _close(first)
    log.missing.clear()
    again = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: table.recorded})
    try:
        table = again.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_why is None and table.reached == log.head()
        assert _keys(again, RESULTS_TABLE, "VA") == [("VA", 1)]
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
    log = MovedLog()
    start_results = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    start_races = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    located = TableDelta(
        name=_RACES, types=rail_arrow_types(_RACE_COLUMNS), key=("item_key",), scope_column=SCOPE_COLUMN
    )
    located.arrow(
        pa.table({"item_key": ["G1"], SCOPE_COLUMN: ["VA"], "amount": pa.array([1], pa.int64())}), ["item_key"]
    )
    log.commit(_RACES, written_file(root, located, "v1-located"))
    # the results' writer keeps lists: a former log's list is on the volume, this log's not begun. No writer lists locator values
    as_the_pool(append_delta_list_job, str(root), RESULTS_TABLE, "before", "before:0", [])
    start = {RESULTS_TABLE: start_results, _RACES: start_races}
    first = await _moved(pool, lists, log, root, [RESULTS, RACES], start, fold=False)
    try:
        table = first.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "a list not begun made the keys unknown"
        assert table.stopped_why == LIST_NOT_STARTED == "list_not_started" and table.stopped_by is None
        assert table.reached == start_results and table.recorded == start_results and table.reached_at is None
        assert table.rows is None and first.files_read == 0
        never = first.tables[_RACES]
        assert never.verdict is KeysVerdict.UNKNOWN and never.why == "no_list" and never.stopped_why is None
    finally:
        _close(first)
    # the writer's round begins this log's list of the results
    log.fold(root, [RESULTS_TABLE])
    again = await _moved(pool, lists, log, root, [RESULTS, RACES], {**start, RESULTS_TABLE: table.recorded}, fold=False)
    try:
        table = again.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_why is None and table.reached == log.head()
        assert _keys(again, RESULTS_TABLE, "VA") == [("VA", 1)]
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
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    listed = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    log.fold(root)
    owed_rows = results_commit([("VA", 2)])
    # the file's name as the owner will write it; not on the volume yet
    owed_file = written_file(root, owed_rows, "v2-owed")
    (root / owed_file).unlink()
    owed = log.add(
        RESULTS_TABLE,
        rows=[ChangedRow(ids=["VA", "2"])],
        delta_file=owed_file,
        delta_file_unconfirmed=True,
        delta_file_owed=OWED_KEYS,
        delta_file_keys_only=True,
    )
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 3)]), "v3"))
    first = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: log.at(start)})
    try:
        table = first.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "an owed file made the keys unknown"
        assert table.stopped_by == owed and table.stopped_why == STOPPED_OWED == "owed"
        assert table.reached == listed and table.recorded == log.at(listed)
        assert _keys(first, RESULTS_TABLE, "VA") == [("VA", 1)]
    finally:
        _close(first)
    # the owner writes the file it owes, marked confirmed
    assert written_file(root, owed_rows, "v2-owed", confirmed=True) == owed_file
    again = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: table.recorded})
    try:
        table = again.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.stopped_why is None
        assert table.reached == log.head() and table.recorded == log.at(log.head())
        assert _keys(again, RESULTS_TABLE, "VA") == [("VA", 2), ("VA", 3)]
    finally:
        _close(again)


#: the incarnation of the log restored from the lost one (``INCARNATION``)
_RESTORED: Final = "restored"


class _RestoredLog(MovedLog):
    """an epoch log NATS lost (``INCARNATION``) and the keeper restores under :data:`_RESTORED` (3tears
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
        return (INCARNATION, 1) if self.labelled else LogRestoring(lost=INCARNATION)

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
    start = log.commit(RESULTS_TABLE, written_file(root, results_commit([("VA", 1)]), "v1"))
    log.fold(root)
    log.restore(RESULTS_TABLE, written_file(root, results_commit([("VA", 5)]), "v5-restored"))

    async def moved(at: str) -> MovedKeys:
        return await moved_keys(
            pool,
            log,
            [RESULTS],
            {RESULTS_TABLE: at},
            {RESULTS_TABLE: log.restored_head()},
            root,
            list_workers=lists,
            asks=NamedAsks(),
        )

    first = await moved(log.at(start))
    try:
        table = first.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.why is None, "a log being restored made the keys unknown"
        assert table.stopped_why == LOG_RESTORING == "log_restoring"
        assert table.reached == start and table.recorded == log.at(start)
        assert table.rows is None and first.files_read == 0
    finally:
        _close(first)
    log.labelled = True
    again = await moved(table.recorded)
    try:
        table = again.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN and table.stopped_by is None and table.stopped_why is None
        assert table.reached == log.restored_head()
        assert _keys(again, RESULTS_TABLE, "VA") == [("VA", 5)]
    finally:
        _close(again)


# -- a source every cut reads (``MovedSource.every_cut``) ---------------------------------------------------------------

#: the results table as a source every cut reads: what a consumer's national table feeding every state's derived data
#: declares
EVERYWHERE = replace(RESULTS, every_cut=True)


def _deleted(moved: MovedKeys, table: str, cut: str) -> list[bool]:
    rows = moved.tables[table].of_cut(cut)
    assert rows is not None
    return [bool(flag) for flag in rows[DELETED_COLUMN].to_pylist()]


async def test_a_five_row_upsert_to_a_source_every_cut_reads_names_every_cut_reading_its_five_keys_and_one_cut_row(
    pool: SharedArrowPool, lists: ProcessWorkers, night: tuple[MovedLog, Path]
) -> None:
    """Flips if a change to a source every cut reads names only its own scope's cut (a state's derived data would miss
    it), names the shared cut, gives a cut anything but its real moved keys, or reads more than the change: at night
    size (a million rows over 51 scopes before the cut's position), a five-row upsert under ``US`` reads one file of 5
    key rows and one list block, files them under one cut row (``EVERY_CUT``); each scope cut and the unscoped one
    takes the same 5 keys, their last word an upsert, the shared one none. The same change to the table unflagged
    files them under ``US`` alone. The set's naming read off that row (every cut but the shared one; ``US`` alone
    unflagged) is held at the set's front door: ``test_cut_updates``'
    ``test_a_change_to_a_source_every_cut_reads_names_every_cut_but_the_shared_one``."""
    log, root = night
    log.fold(root)
    start = log.at(log.head())
    upserted = [(UNSCOPED, 10 + n) for n in range(5)]
    log.commit(RESULTS_TABLE, written_file(root, results_commit(upserted), "v2-national"))
    moved = await _moved(pool, lists, log, root, [EVERYWHERE], {RESULTS_TABLE: start})
    plain = await _moved(pool, lists, log, root, [RESULTS], {RESULTS_TABLE: start}, fold=False)
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN
        print(  # noqa: T201
            f"five rows to a source every cut reads: {moved.files_read} file(s), {moved.key_rows_read} key row(s), "
            f"{moved.list_blocks_read} list block(s), {table.cut_counts.num_rows if table.cut_counts else 0} cut row(s)"
        )
        assert moved.files_read == 1 and moved.key_rows_read == 5 and moved.list_blocks_read == 1
        assert table.cut_counts is not None and table.cut_counts.num_rows == 1, "the cut list is one row"
        assert table.cuts().to_pylist() == [EVERY_CUT]
        for cut in ("VA", "S07", UNSCOPED):
            assert _keys(moved, RESULTS_TABLE, cut) == upserted, cut
            assert _deleted(moved, RESULTS_TABLE, cut) == [False] * 5, cut
        assert _keys(moved, RESULTS_TABLE, SHARED) == []
        assert plain.tables[RESULTS_TABLE].cuts().to_pylist() == [UNSCOPED], "unflagged, filed under US alone"
        assert _keys(plain, RESULTS_TABLE, "VA") == []
    finally:
        _close(moved)
        _close(plain)


async def test_a_change_to_a_source_every_cut_reads_beside_a_cuts_own_change_gives_that_cut_both_once(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a cut taking a source every cut reads loses its own change beside it, takes a key twice, or the
    flagged source's delete is told apart from its upsert by anything but its own key rows: one range carries an upsert
    and a delete to the flagged results table (under ``US`` and ``VA``, a key twice across two commits) and a change of
    VA's own to an unflagged table. VA takes the results keys once each and its own key; IL the results keys alone,
    a key's last word as the files said it; the unflagged table stays in VA's cut."""
    root = tmp_path / "delta"
    log = MovedLog()
    start_results = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    start_races = log.add(_RACES, rows=[ChangedRow(ids=["x"])])
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("US", 1), ("VA", 2)]), "v1-a"))
    log.commit(RESULTS_TABLE, written_file(root, results_commit([("US", 1)], deletes=[("US", 9)]), "v2-b"))
    log.commit(_RACES, written_file(root, _races_commit([("G1", "VA")], []), "v3-races"))
    moved = await _moved(
        pool, lists, log, root, [EVERYWHERE, RACES], {RESULTS_TABLE: start_results, _RACES: start_races}
    )
    try:
        results = [("US", 1), ("US", 9), ("VA", 2)]
        assert _keys(moved, RESULTS_TABLE, "VA") == results
        assert _deleted(moved, RESULTS_TABLE, "VA") == [False, True, False]
        assert _keys(moved, _RACES, "VA") == [("G1",)]
        assert _keys(moved, RESULTS_TABLE, "IL") == results and _keys(moved, _RACES, "IL") == []
        rows = moved.tables[RESULTS_TABLE].rows
        assert rows is not None and rows.num_rows == 3, "each key once, whatever cuts take it"
    finally:
        _close(moved)


async def test_a_clear_of_a_source_every_cut_reads_is_filed_under_every_cut(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a prefix a flagged source's change cleared reaches only the scope it names: every cut reading the
    table's rows takes the clear with its keys (every cut but the shared one)."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    cleared = results_commit([("US", 100)], clears=[{SCOPE_COLUMN: "US"}])
    log.add(
        RESULTS_TABLE,
        whole_table=True,
        prefixes=[{SCOPE_COLUMN: "US"}],
        delta_file=written_file(root, cleared, "v1-clear"),
    )
    moved = await _moved(pool, lists, log, root, [EVERYWHERE], {RESULTS_TABLE: start})
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.clears is not None and table.clears[CUT_COLUMN].to_pylist() == [EVERY_CUT]
        for cut in ("VA", UNSCOPED):
            assert len(clears_of_cut(table.clears, cut, CUT_RULE)) == 1, cut
        assert len(clears_of_cut(table.clears, SHARED, CUT_RULE)) == 0
    finally:
        _close(moved)


def test_a_source_both_shared_and_read_by_every_cut_is_refused() -> None:
    """Flips if a source is accepted with both rules: they file its keys apart (the shared cut alone, every cut but
    the shared one), and either answer would be a guess."""
    with pytest.raises(ValueError, match="shared or filed under every cut"):
        replace(BINS, every_cut=True)
