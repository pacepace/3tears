"""The writer's rebuild of its fulls from L3 keeps its streams busy: no stream idles while a read may start, a small
table is never queued behind a big table's parts, and the biggest table's parts are shared by every stream at the end.

Why (run 18, 2026-12-08: 19 tables, 48.6M rows read in 1,560 s): tables started in name order, each held one of the 4
tables at once while it waited for a stream, and a big table was cut into just 6 parts (one a stream). So
result_snapshots_geography (6,853 rows, ~3 s of reading) logged 370 s, ~367 of them queued behind the LSF tables'
parts, and lsf_projections (12.57M rows) read alone for the last 254 s as its six parts ended one by one.

The read is timed on a virtual clock: each statement of the fake L3 costs its rows' time (one virtual millisecond a
row), and a thread's work (DuckDB's statement, a page's write beside the full) costs none, so the schedule alone sets
every number and each run gives the same ones. A loop that moved its clock while a thread worked would make a stream
look idle while its page was written: this one waits for the thread first.
"""

from __future__ import annotations

import asyncio
import re
import selectors
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Executor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar, TypeVarTuple, Unpack

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.backends.protocol import L3Page  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable, RebuildConcurrency  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema  # noqa: E402
from threetears.core.collections.volume_fulls import current_full_manifest  # noqa: E402
from threetears.core.keyed import ThreadedDuckDB  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

#: the rebuild's shape under test: the default, 4 tables and 6 streams at once
_SHAPE = RebuildConcurrency()
#: rows a page; every full page costs the same
_PAGE = 10
#: virtual seconds a row of a statement's answer costs
_ROW_SECONDS = 0.001
#: how long, on the real clock, the loop waits for a thread or a worker process before calling the test stuck
_REAL_WAIT_SECONDS = 60.0
_SCOPE = ("state", "state:")
_T = TypeVar("_T")
_Args = TypeVarTuple("_Args")


@dataclass(frozen=True)
class _Shape:
    """a fake table: each state's rows; ``led`` when its state leads its key (split past its first page); ``note``
    the bytes of text a row holds besides, for a table of wide rows."""

    states: tuple[int, ...]
    led: bool = True
    note: int = 0

    @property
    def rows(self) -> int:
        return sum(self.states)


#: uneven tables, as a night's are: the biggest last in name order (lsf_projections in run 18), a tiny one after it
#: (the result_* tables), one table its state does not lead (read whole by one stream: the AP tables)
_TABLES: Mapping[str, _Shape] = {
    "a_whole": _Shape((120,), led=False),
    "b_big": _Shape((40,) * 12),
    "c_tiny": _Shape((5,)),
    "d_mid": _Shape((20,) * 12),
    "e_tiny": _Shape((5,)),
    "f_mid": _Shape((20,) * 12),
    # its states uneven, as a night's are (a big state beside small ones): two big states side by side
    "y_biggest": _Shape((40,) * 6 + (100, 100) + (40,) * 4),
    "z_tiny": _Shape((5,)),
}


def _schema(name: str, shape: _Shape) -> TableSchema:
    key = ("state", "geo_id") if shape.led else ("geo_id", "state")
    return TableSchema(
        name=name,
        primary_key=key,
        columns=[
            Column("state", STRING_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
            Column("note", STRING_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _rows(shape: _Shape) -> list[dict[str, Any]]:
    return [
        {"state": f"S{state:02d}", "geo_id": state * 1000 + geo, "votes": geo, "note": "n" * shape.note}
        for state, rows in enumerate(shape.states)
        for geo in range(rows)
    ]


class _ThreadWaitingSelector(selectors.BaseSelector):
    """the platform's selector, whose idle waits move the loop's virtual clock instead of passing, except while a
    thread works for the loop: then it waits for the thread on the real clock, so a thread's work costs no virtual
    time and the order of a moment's events is the schedule's alone."""

    def __init__(self, loop: _VirtualLoop) -> None:
        self._inner = selectors.DefaultSelector()
        self._loop = loop

    def register(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        return self._inner.register(fileobj, events, data)

    def unregister(self, fileobj: Any) -> selectors.SelectorKey:
        return self._inner.unregister(fileobj)

    def modify(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        return self._inner.modify(fileobj, events, data)

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = self._inner.select(0)
        if ready or (timeout is not None and timeout <= 0):
            return ready
        if self._loop.threads or timeout is None:
            # a thread (or the worker process) answers by waking the loop: wait for it, the clock standing still
            ready = self._inner.select(_REAL_WAIT_SECONDS)
            if not ready:
                raise RuntimeError("the loop waited for a thread or worker that never answered: the test is stuck")
            return ready
        self._loop.clock += timeout
        return []

    def close(self) -> None:
        self._inner.close()

    def get_key(self, fileobj: Any) -> selectors.SelectorKey:
        return self._inner.get_key(fileobj)

    def get_map(self) -> Any:
        return self._inner.get_map()


class _VirtualLoop(asyncio.SelectorEventLoop):
    """a selector event loop on a virtual clock that counts the thread work it waits for."""

    def __init__(self) -> None:
        self.clock = 0.0
        self.threads = 0
        super().__init__(selector=_ThreadWaitingSelector(self))

    def time(self) -> float:
        return self.clock

    def run_in_executor(
        self, executor: Executor | None, func: Callable[[Unpack[_Args]], _T], *args: Unpack[_Args]
    ) -> asyncio.Future[_T]:
        self.threads += 1
        future = super().run_in_executor(executor, func, *args)
        future.add_done_callback(self._thread_done)
        return future

    def _thread_done(self, _: asyncio.Future[Any]) -> None:
        self.threads -= 1

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        # asyncio.run's bound on joining the executor's threads is a timer: on this clock it would pass at once
        await super().shutdown_default_executor(timeout=None)


@dataclass(frozen=True)
class _Statement:
    """a statement the fake L3 answered: its table, its text, and its virtual start and end."""

    table: str
    query: str
    start: float
    end: float


class _TimedL3(ThreadedDuckDB):
    """L3 as a DuckDB whose every answer costs its rows' virtual time; keeps each statement's table, start and end."""

    def __init__(self, tables: Mapping[str, _Shape]) -> None:
        conn = duckdb.connect()
        for name, shape in tables.items():
            key = "state, geo_id" if shape.led else "geo_id, state"
            conn.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, note VARCHAR, PRIMARY KEY ({key}))"
            )
            conn.register("held", pa.Table.from_pylist(_rows(shape)))
            conn.execute(f"INSERT INTO {name} SELECT * FROM held")  # noqa: S608 - the test's own names
            conn.unregister("held")
        super().__init__(conn)
        self.shapes = tables
        self.statements: list[_Statement] = []

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        if query.startswith("SELECT version()"):
            return [{"v": "PostgreSQL 16.4"}]
        return await super().fetch(query, *params)

    async def fetch_arrow(
        self, query: str, /, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        loop = asyncio.get_running_loop()
        start = loop.time()
        answer = await super().fetch_arrow(query, *params, types=types, size=size)
        await asyncio.sleep(max(answer.num_rows, 1) * _ROW_SECONDS)
        named = re.search(r'FROM\s+"?(\w+)"?', query)
        assert named is not None, query
        self.statements.append(_Statement(named.group(1), query, start, loop.time()))
        return answer


#: the bytes a row of the capped L3's reply takes, and the cap it announces: a page after the first then asks for
#: 100 rows (keyset sizes it to 80% of the cap at the first page's bytes a row), ten times the first page's
_ROW_BYTES = 100
_REPLY_CAP = 12_500


class _CappedL3(_TimedL3):
    """the timed L3 as the rail's broker answers a keyset page: with its reply's bytes and the cap it cuts a reply at,
    so the read sizes each page after the first to the cap, as a pod's read of L3 does."""

    async def fetch_arrow_page(self, query: str, /, *params: Any, types: Mapping[str, Any]) -> L3Page:
        rows = await self.fetch_arrow(query, *params, types=types)
        return L3Page(rows=rows, truncated=False, reply_bytes=rows.num_rows * _ROW_BYTES, reply_cap=_REPLY_CAP)


class _Generations:
    """each table's current generation."""

    def __init__(self, tables: Sequence[str]) -> None:
        self.tokens = {name: "inc:1" for name in tables}

    async def current(self, table_name: str) -> str:
        return self.tokens[table_name]

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a rebuild advances nothing")


class _Log:
    """an epoch log of no change."""

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


def _in_flight(statements: Sequence[_Statement], at: float) -> list[_Statement]:
    return [each for each in statements if each.start <= at < each.end]


async def _rebuilt(root: Path, l3: _TimedL3 | None = None) -> _TimedL3:
    l3 = _TimedL3(_TABLES) if l3 is None else l3
    tables = l3.shapes
    workers = ProcessWorkers(workers=1, name="test rebuild schedule")
    folds = DeltaFolds(
        root,
        [FoldedTable.of(_schema(name, shape), scope=_SCOPE if shape.led else None) for name, shape in tables.items()],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        rebuild=_SHAPE,
    )
    try:
        rebuilt = await folds.start(l3, _Generations(list(tables)), changes=_Log(), version=9, page_size=_PAGE)
        assert sorted(rebuilt) == sorted(tables)
    finally:
        await folds.close()
        await workers.close()
    return l3


def test_the_rebuild_keeps_its_streams_busy_and_reads_a_small_table_first(tmp_path: Path) -> None:
    """Flips if the rebuild's read leaves streams idle while reads could start (past the list-scheduling bound),
    queues a small table behind a big table's parts, leaves the biggest table to read alone for longer than one state's
    read, reads more statements or tables at once than its shape (6 streams, 4 tables), or publishes a row other than
    L3's."""
    l3 = asyncio.run(_rebuilt(tmp_path), loop_factory=_VirtualLoop)
    statements = l3.statements
    first = min(each.start for each in statements)
    last = max(each.end for each in statements)
    moments = sorted({each.start for each in statements})
    # the longest read no stream can share: one state of a table its state leads, or a page of any other
    state = max(rows for shape in _TABLES.values() if shape.led for rows in shape.states) * _ROW_SECONDS

    # never past the shape: 6 statements, 4 tables at once
    assert max(len(_in_flight(statements, at)) for at in moments) <= _SHAPE.streams
    assert max(len({each.table for each in _in_flight(statements, at)}) for at in moments) <= _SHAPE.tables

    # a tiny table is never queued behind a big table's parts: z_tiny, last in name order, is read before any table
    # its state leads has ended (the old code: 0.196 s in, behind b_big's and d_mid's parts; now 0.033 s)
    tiny_end = max(each.end for each in statements if each.table == "z_tiny")
    big_ends = [
        max(each.end for each in statements if each.table == name)
        for name, shape in _TABLES.items()
        if shape.led and shape.rows > _PAGE * 2
    ]
    assert tiny_end < min(big_ends), (tiny_end, big_ends)

    # no stream idles while a read could start: the read ends within the list-scheduling bound (Graham's: the streams'
    # work shared out, plus the longest read none can share). The old code: 0.436 s against a bound of 0.414 s
    work = sum(each.end - each.start for each in statements)
    assert last - first <= work / _SHAPE.streams + state + 1e-9, (last - first, work / _SHAPE.streams, state)

    # the biggest table is not left to read alone at the end: once every other table's read has ended, it reads for
    # at most one state's read (the old code: 0.208 s alone, its six parts ending one by one)
    others_end = max(each.end for each in statements if each.table != "y_biggest")
    assert last - others_end <= state + 1e-9, (last - others_end, state)

    # the same rows as L3's, each table whole
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    for name, shape in _TABLES.items():
        assert sum(held.rows for held in manifest.tables[name].parts) == shape.rows, name


class _HashedLeadL3(_TimedL3):
    """the timed L3 as YugabyteDB, whose keyset read walks a hashed lead: a page holds one state's rows, then a few
    states' at a time."""

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        if query.startswith("SELECT version()"):
            return [{"v": "PostgreSQL 15.12-YB-2025.1.0.0-b0"}]
        return await super().fetch(query, *params)


def _files_read(caplog: pytest.LogCaptureFixture) -> dict[str, int]:
    """the files each table's read from L3 was written to, by table: one a read."""
    return {
        record.__dict__["extra_data"]["table"]: record.__dict__["extra_data"]["streams"]
        for record in caplog.records
        if record.getMessage() == "a table read from L3 for its full's rebuild"
    }


@pytest.mark.parametrize("l3", [_CappedL3, _TimedL3, _HashedLeadL3])
def test_a_small_table_is_read_whole_and_one_that_goes_on_is_cut_about_a_part_a_state(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, l3: type[_TimedL3]
) -> None:
    """Flips if a small table whose first page holds several states is cut past its first pages, or if a big one whose
    first states are small is cut into a few big parts. Each part is a statement, a file and a split of its own: cut
    so, a 20,000-row table was read in 49 reads and the six streams' read of the speed test's tables ran slower than one
    stream's (brooks-nuc, 2026-12-16: 0.72-0.81x). What a page after the first holds is the L3's, so each kind is read:
    one that names its reply cap (a page of 100 rows here), one that names none (10), and a hashed lead (a few states').

    The probe ends at 50 pages' rows, 500 here: ``few`` (56 states, 448 rows) ends in it and is one file, though
    on the hashed lead each of its states is a page; ``skewed`` (small first
    states, then 24 of 100 rows) goes on past it, at least 18 of its states whole, each a part: never a few read alone at
    the end (run 18: 254 s); ``b_big``, whose first page lies inside one state, is cut past its first page."""
    tables = {"few": _Shape((8,) * 56), "skewed": _Shape((3,) * 4 + (100,) * 24), "b_big": _Shape((40,) * 12)}
    caplog.set_level("INFO", logger="threetears.core.collections.delta_fold")

    asyncio.run(_rebuilt(tmp_path, l3(tables)), loop_factory=_VirtualLoop)

    files = _files_read(caplog)
    assert files["few"] == 1, files
    assert files["skewed"] >= 18, files
    assert files["b_big"] >= 12, files
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    for name, shape in tables.items():
        assert sum(held.rows for held in manifest.tables[name].parts) == shape.rows, name


class _ShortPagesL3(_TimedL3):
    """the timed L3 behind a broker that cuts every page a row short and says so: a page inside one state looks short,
    as a versioned table's does once its gone keys are dropped."""

    keeps = _PAGE - 1

    async def fetch_arrow_page(self, query: str, /, *params: Any, types: Mapping[str, Any]) -> L3Page:
        rows = await self.fetch_arrow(query, *params, types=types)
        return L3Page(rows=rows.slice(0, self.keeps), truncated=rows.num_rows > self.keeps, reply_bytes=0)


class _SparsePagesL3(_ShortPagesL3):
    """the same, each page one row: a versioned table most of whose keys are gone."""

    keeps = 1


@pytest.mark.parametrize(
    ("l3", "states", "most"),
    [
        pytest.param(_ShortPagesL3, (400,) * 12, 6, id="a-first-page-that-looks-short"),
        pytest.param(_HashedLeadL3, (3,) + (400,) * 12, 6, id="a-small-state-before-big-ones"),
        pytest.param(_TimedL3, (3,) + (400,) * 12, 6, id="a-small-state-before-big-ones-ordered"),
        pytest.param(_SparsePagesL3, (3,) * 200, 100, id="pages-that-keep-one-row"),
    ],
)
def test_one_stream_reads_a_big_table_for_a_bounded_number_of_statements(
    tmp_path: Path, l3: type[_TimedL3], states: tuple[int, ...], most: int
) -> None:
    """Flips if one stream reads on through a big state until it has read 50 pages' rows, because the table's first page
    looked short or lay in a small state: 50 statements one after another, each of which, on a hashed lead, reads every
    row of the states it names again. A state's 4 pages' rows end it: at most 6 statements here, the small state's and
    the short pages' included, before the rest is listed by its states and cut. Pages that keep hardly a row (a
    versioned table most of whose keys are gone) end it at 100 of them, not at 50 pages' rows."""
    read = asyncio.run(_rebuilt(tmp_path, l3({"big": _Shape(states)})), loop_factory=_VirtualLoop)

    rows = [statement for statement in read.statements if "geo_id" in statement.query.split("FROM")[0]]
    listed = [statement for statement in read.statements if "DISTINCT" in statement.query and ">=" in statement.query]
    assert listed, "the rest of the table is read split by its states"
    alone = [statement for statement in rows if statement.end <= listed[0].start and "DISTINCT" not in statement.query]
    assert 1 < len(alone) <= most, len(alone)
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    assert sum(held.rows for held in manifest.tables["big"].parts) == sum(states)


def test_a_small_table_of_uneven_states_is_read_whole(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Flips if a small table is cut because one of its states is bigger than the rest: a page of rows or two in one state
    (a 20,000-row table's biggest, a tenth of it) does not make the table big."""
    tables = {"uneven": _Shape((4,) * 5 + (20,) + (4,) * 30)}
    caplog.set_level("INFO", logger="threetears.core.collections.delta_fold")

    asyncio.run(_rebuilt(tmp_path, _HashedLeadL3(tables)), loop_factory=_VirtualLoop)

    assert _files_read(caplog) == {"uneven": 1}


def test_wide_rows_end_the_one_stream_read_by_their_bytes(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Flips if a table's first rows are read by one stream however many bytes they hold: 50,000 rows of 12 KB are
    600 MB. The same 400 rows the test above reads whole are 60 MB here (150 KB a row), and are cut."""
    tables = {"wide": _Shape((8,) * 50, note=150_000)}
    caplog.set_level("INFO", logger="threetears.core.collections.delta_fold")

    asyncio.run(_rebuilt(tmp_path, _TimedL3(tables)), loop_factory=_VirtualLoop)

    assert _files_read(caplog)["wide"] > _SHAPE.streams
