"""The writer's rebuild of its fulls from L3 keeps its streams busy: no stream idles while a read may start, a small
table is never queued behind a big table's parts, and the biggest table's parts are shared by every stream at the end.

Why (run 18, 2026-12-08: 19 tables, 48.6M rows read in 1,560 s): tables started in name order, each held one of the 4
tables at once while it waited for a stream, and a big table was cut into just 6 parts (one a stream). So
result_snapshots_geography (6,853 rows, ~3 s of reading) logged 370 s, ~367 of them queued behind the LSF tables'
parts, and lsf_projections (12.57M rows) read alone for the last 254 s as its six parts ended one by one.

And a split table's parts are sized by its rows, not a fixed count: cut into 48 parts however few rows it held, the
2.0M-row speed test (17 tables, 50 states) read in ~1,000 statements against one stream's ~45, and its 6 streams read
0.91-1.18x one stream's rows a second (2026-12-07 to 12-20).

The read is timed on a virtual clock: each statement of the fake L3 costs its rows' time (one virtual millisecond a
row), and for the parts' sizing also its round trip, its pages past the first sized to a reply cap as the broker's
are; a thread's work (DuckDB's statement, a page's write beside the full) costs none, so the schedule alone sets
every number and each run gives the same ones. A loop that moved its clock while a thread worked would make a stream
look idle while its page was written: this one waits for the thread first.
"""

from __future__ import annotations

import asyncio
import re
import selectors
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Executor, Future, ThreadPoolExecutor, wait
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

#: rows a part of a split table reads, as production's: under two of its biggest states (one state a part, run 18's
#: fix), at the test's sizes 60 rows against states of 20 to 100
_PART_ROWS = 60
#: the rebuild's shape under test: the default's 4 tables and 6 streams at once
_SHAPE = RebuildConcurrency(part_rows=_PART_ROWS)
#: one stream, one table at a time: the old rebuild's shape, the speed test's baseline
_SERIAL = RebuildConcurrency(tables=1, streams=1, part_rows=_PART_ROWS)
#: rows a table's first page asks for (the rebuild's ``page_size``)
_PAGE = 10
#: virtual seconds a row of a statement's answer costs
_ROW_SECONDS = 0.001
#: virtual seconds a statement's round trip costs whatever its rows (:class:`_CostedL3`): as 50 rows' (a cap-sized
#: page's), so a statement a state costs as the speed test's did (its 6 streams' ~1,000 statements took ~20
#: stream-seconds against one stream's 45 statements and 2.0M rows in ~3 s)
_STATEMENT_SECONDS = 0.05
#: the bytes a row's reply takes, and the cap the fake broker announces: pages past the first ask for 50 rows
_ROW_BYTES = 100
_REPLY_CAP = 6_250
#: how many times one stream's speed the default shape must read at (the speed test's margin)
_MARGIN = 2.0
#: how long, on the real clock, the loop waits for a thread or a worker process before calling the test stuck
_REAL_WAIT_SECONDS = 60.0
_SCOPE = ("state", "state:")
_T = TypeVar("_T")
_Args = TypeVarTuple("_Args")


@dataclass(frozen=True)
class _Shape:
    """a fake table: each state's rows; ``led`` when its state leads its key (split past its first page)."""

    states: tuple[int, ...]
    led: bool = True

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
#: for the parts' sizing, the same tables and small tables of many small states, as the night's fourteen small ones
#: (~400 rows a state over 50 states): cut into a part a state, each costs 48 round trips against a whole read's few
_SIZED: Mapping[str, _Shape] = {**_TABLES, **{f"m_many_{index}": _Shape((3,) * 48) for index in range(6)}}


def _schema(name: str, shape: _Shape) -> TableSchema:
    key = ("state", "geo_id") if shape.led else ("geo_id", "state")
    return TableSchema(
        name=name,
        primary_key=key,
        columns=[
            Column("state", STRING_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _rows(shape: _Shape) -> list[dict[str, Any]]:
    return [
        {"state": f"S{state:02d}", "geo_id": state * 1000 + geo, "votes": geo}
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
        if self._loop.answer_threads():
            # the moment's thread work answered, every result at once in the order it was asked: the clock stands
            return []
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
    """a selector event loop on a virtual clock that counts the thread work it waits for.

    A thread's result is handed back only when the loop would otherwise wait, every pending one at once and in the
    order it was asked (:meth:`answer_threads`), never as its thread happens to finish: six streams' threads ran at
    once, the first to finish on the real clock woke the loop first, and the dealer saw a different set of ended parts
    by the runner's speed (the many-states bound read 11 and 14 on one idle machine, 2026-12-20)."""

    def __init__(self) -> None:
        self.clock = 0.0
        self.threads = 0
        self._pool = ThreadPoolExecutor(thread_name_prefix="virtual-loop")
        #: the thread work asked and not yet answered, in the order asked: this loop's own, read only on its thread
        self._asked: list[tuple[Future[Any], asyncio.Future[Any]]] = []
        super().__init__(selector=_ThreadWaitingSelector(self))
        self.set_default_executor(self._pool)

    def time(self) -> float:
        return self.clock

    def run_in_executor(
        self, executor: Executor | None, func: Callable[[Unpack[_Args]], _T], *args: Unpack[_Args]
    ) -> asyncio.Future[_T]:
        if executor is None:
            answer: asyncio.Future[_T] = self.create_future()
            self._asked.append((self._pool.submit(func, *args), answer))
            return answer
        self.threads += 1
        future = super().run_in_executor(executor, func, *args)
        future.add_done_callback(self._thread_done)
        return future

    def answer_threads(self) -> bool:
        """wait on the real clock for every thread asked, then answer each in the order asked; whether any was.

        :return: whether any thread work was answered
        :rtype: bool
        """
        if not self._asked:
            return False
        asked, self._asked = self._asked, []
        _, late = wait([work for work, _ in asked], timeout=_REAL_WAIT_SECONDS)
        if late:
            raise RuntimeError("the loop waited for a thread that never answered: the test is stuck")
        for work, answer in asked:
            if answer.cancelled():
                continue
            error = work.exception()
            if error is not None:
                answer.set_exception(error)
            else:
                answer.set_result(work.result())
        return True

    def _thread_done(self, _: asyncio.Future[Any]) -> None:
        self.threads -= 1

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        # asyncio.run's bound on joining the executor's threads is a timer: on this clock it would pass at once
        await super().shutdown_default_executor(timeout=None)


class _WaitedWorkers(ProcessWorkers):
    """the rebuild's worker processes, whose runs the virtual loop waits for as it does a thread's: a run is handed to
    the process on a thread, but answered through a future no executor counts, so the clock moved on while the process
    worked, by the runner's real speed, and a loaded runner dealt different parts (the many-states bound read 14
    against 12 on two CI runners at 13 and 27 jobs, 2026-12-20, where an idle one read 12)."""

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        loop = asyncio.get_running_loop()
        assert isinstance(loop, _VirtualLoop)
        loop.threads += 1
        try:
            return await super().run(job, *args, inline=inline)
        finally:
            loop.threads -= 1


@dataclass(frozen=True)
class _Statement:
    """a statement the fake L3 answered: its table, its virtual start and end, and whether it read the table's rows
    (not its states: ``SELECT DISTINCT``, a page of them a statement, a few at production's page size)."""

    table: str
    start: float
    end: float
    rows: bool = True


class _TimedL3(ThreadedDuckDB):
    """L3 as a DuckDB whose every answer costs its rows' virtual time; keeps each statement's table, start and end."""

    #: what a statement costs besides its rows
    round_trip = 0.0

    def __init__(self, tables: Mapping[str, _Shape]) -> None:
        conn = duckdb.connect()
        for name, shape in tables.items():
            key = "state, geo_id" if shape.led else "geo_id, state"
            conn.execute(f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, PRIMARY KEY ({key}))")
            conn.register("held", pa.Table.from_pylist(_rows(shape)))
            conn.execute(f"INSERT INTO {name} SELECT * FROM held")  # noqa: S608 - the test's own names
            conn.unregister("held")
        super().__init__(conn)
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
        await asyncio.sleep(max(answer.num_rows, 1) * _ROW_SECONDS + self.round_trip)
        named = re.search(r'FROM\s+"?(\w+)"?', query)
        assert named is not None, query
        self.statements.append(_Statement(named.group(1), start, loop.time(), "DISTINCT" not in query))
        return answer


class _CostedL3(_TimedL3):
    """the timed L3 whose statements also cost a round trip, answered as the broker's pages: the bytes of the reply
    and the cap it cuts at, so pages past the first ask for about 50 rows."""

    round_trip = _STATEMENT_SECONDS

    async def fetch_arrow_page(self, query: str, /, *params: Any, types: Mapping[str, Any]) -> L3Page:
        answer = await self.fetch_arrow(query, *params, types=types)
        return L3Page(rows=answer, truncated=False, reply_bytes=answer.num_rows * _ROW_BYTES, reply_cap=_REPLY_CAP)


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


async def _rebuilt(
    root: Path,
    shape: RebuildConcurrency = _SHAPE,
    *,
    costed: bool = False,
    tables: Mapping[str, _Shape] | None = None,
) -> _TimedL3:
    if tables is None:
        tables = _SIZED if costed else _TABLES
    l3 = _CostedL3(tables) if costed else _TimedL3(tables)
    workers = _WaitedWorkers(workers=1, name="test rebuild schedule")
    folds = DeltaFolds(
        root,
        [FoldedTable.of(_schema(name, held), scope=_SCOPE if held.led else None) for name, held in tables.items()],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        rebuild=shape,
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


def _read_seconds(statements: Sequence[_Statement]) -> float:
    return max(each.end for each in statements) - min(each.start for each in statements)


def test_the_rebuild_sizes_a_split_tables_parts_by_its_rows(tmp_path: Path) -> None:
    """Flips if a split table's parts are a fixed count instead of sized by its rows: a small table of many small
    states then costs a round trip a state, the default shape's read is under _MARGIN times one stream's (the speed
    test's bar), and it takes more than twice one stream's statements; or if a big table's parts grow past one of its
    states (run 18's slow last part: the first test's bound)."""
    serial = asyncio.run(_rebuilt(tmp_path / "serial", _SERIAL, costed=True), loop_factory=_VirtualLoop).statements
    streamed = asyncio.run(_rebuilt(tmp_path / "streamed", costed=True), loop_factory=_VirtualLoop).statements
    ratio = _read_seconds(serial) / _read_seconds(streamed)
    # the statements that read rows: a split table's states are read a page of them a statement besides
    counts = tuple(sum(1 for each in statements if each.rows) for statements in (serial, streamed))
    many = [
        sum(1 for each in statements if each.rows and each.table == "m_many_0") for statements in (serial, streamed)
    ]

    # the speed test's bar, on the virtual clock. The old code (48 parts a table): 1.44x, 383 statements; now 2.82x
    assert ratio >= _MARGIN, (ratio, counts, many)
    # splitting costs at most a few times one stream's statements (here each one-state part of a big table asks its
    # first page of _PAGE rows and ends on a short page, beside its cap-sized pages), never a statement a state: the
    # old code 383 against 67, now 140
    assert counts[1] <= 3 * counts[0], (counts, many)
    # a small table of many states: its first page, its first parts a state each (at most a stream each before one
    # ends and says its rows a state), then one part of the rest
    assert many[1] <= many[0] + _SHAPE.streams + 2, many


#: a big table whose first part to end is a small state: the first part sized by rows a state hears 2 rows a state
_SMALL_FIRST: Mapping[str, _Shape] = {"t_tail": _Shape((40, 2) + (40,) * 16)}


def test_a_part_never_takes_a_big_tables_tail_on_the_first_small_state_it_hears(tmp_path: Path) -> None:
    """Flips if a part is sized by the first ended part's rows a state alone: the first to end is the smallest in
    flight, so a 2k-row state of lsf_projections' 51 (~246k rows a state on average) sized the next part at 100
    states, all 50 left on one stream (boundary review 2026-12-20). Here a 2-row state ends first and the part after
    it took the 16 states of 40 left onto one stream. A part now holds at most twice the states heard of."""
    l3 = asyncio.run(_rebuilt(tmp_path, tables=_SMALL_FIRST), loop_factory=_VirtualLoop)
    reads = [each for each in l3.statements if each.rows]
    span = max(each.end for each in reads) - min(each.start for each in reads)
    shape = _SMALL_FIRST["t_tail"]
    # the table shared by every stream: its rows' time over the streams, and at most one part of two states besides
    # (the old code: the tail on one stream, 0.558 s; now 0.158 s, against 0.194 s)
    bound = shape.rows * _ROW_SECONDS / _SHAPE.streams + 2 * max(shape.states) * _ROW_SECONDS
    assert span <= bound, (span, bound)
