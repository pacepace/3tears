"""The writer's rebuild of a feed table's full reads only the rows its keep rule keeps, by key, through the table's
keep decisions record (:mod:`threetears.core.collections.keep_record`); a state with rows whose record cannot be
trusted refuses the rebuild, naming the fill, and is never read whole instead.

Why (run 18, 2026-12-08): a cold start read 48.6M rows from L3 to keep about 16.0M (run 19: 48,247,186 rows in
1,344.9 s). Reading the kept runs' rows by key reads the 16.0M plus at most about 1.1M decision rows.

L3 here is an in-process DuckDB behind a reader that names no dialect, so the keyed helpers take it for L3 and read
the record's newest versions; it keeps every statement and the rows each answered. It refuses any statement that
reads a record table's rows without a ``run_id`` set filter: a whole read of a state is a failure of the test.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.keep_record import (  # noqa: E402
    KeepRecord,
    keep_cover_schema,
    keep_decisions_schema,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, INT_TYPE, STRING_TYPE, Column, TableSchema  # noqa: E402
from threetears.core.collections.delta_files import read_volume_file  # noqa: E402
from threetears.core.collections.volume_fulls import current_full_manifest  # noqa: E402
from threetears.core.keyed import ThreadedDuckDB  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_FEED = "kfr_feed"
_PROJ = "kfr_proj"
_DECISIONS = "kfr_keep_decisions"
_COVER = "kfr_keep_cover"
_EPOCHS = "kfr_scope_epochs"
_SCOPE = ("state", "state:")
_STATES = ("OH", "PA")
_RUNS = range(1, 11)
_WINDOWS = (15, 30)
_GEOS = range(5)
#: rows of one run of one state
_RUN_ROWS = len(_WINDOWS) * len(_GEOS)
_PAGE = 1_000
_T0 = 1_762_300_800_000_000
_COMMAND = "scripts/keep-fill.sh --env local --table {table} --state {state} --yes --wait"

#: declaring the two record tables registers each as versioned, so every read of them is a newest read
keep_decisions_schema(_DECISIONS, epochs=_EPOCHS, scope_prefix="lsf:")
keep_cover_schema(_COVER, epochs=_EPOCHS)

_RECORD = KeepRecord(decisions=_DECISIONS, cover=_COVER, fill_command=_COMMAND)


class _NewestTwo(DeltaKeepRule):
    """a feed's rule: each state's two newest runs, whole."""

    version = 1

    @classmethod
    def keep(cls, rows: Any) -> Any:
        if rows.num_rows == 0:
            return rows
        runs = pc.unique(rows.column("run_id")).sort()
        return rows.filter(pc.is_in(rows.column("run_id"), value_set=runs.slice(max(len(runs) - 2, 0))))


class _NewestTwoV2(_NewestTwo):
    """the same rule, changed: its version raised."""

    version = 2


class _Needle(DeltaKeepRule):
    """a feed's rule whose run 9 is kept only by its 15-minute window (reports' needle): the newest run whole, and run
    9's window rows."""

    version = 1

    @classmethod
    def keep(cls, rows: Any) -> Any:
        whole = pc.equal(rows.column("run_id"), 10)
        window = pc.and_(pc.equal(rows.column("run_id"), 9), pc.equal(rows.column("window_minutes"), 15))
        return rows.filter(pc.or_(whole, window))

    @classmethod
    def kept_prefixes(cls, kept: Any) -> Any:
        runs = pc.unique(kept.column("run_id")).sort()
        windows = pc.if_else(pc.equal(runs, 9), pa.scalar(15, pa.int32()), pa.scalar(None, pa.int32()))
        return pa.table({"run_id": runs, "window_minutes": windows})


class _Everything(DeltaKeepRule):
    """a projections-like rule: keeps every row, no record (version 0)."""


def _feed_schema(name: str, rule: type[DeltaKeepRule] | None) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key=("state", "run_id", "window_minutes", "geo_id"),
        columns=[
            Column("state", STRING_TYPE),
            Column("run_id", BIGINT_TYPE),
            Column("window_minutes", INT_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_keep=rule,
    )


_TABLE_DDL = (
    "(state VARCHAR, run_id BIGINT, window_minutes INTEGER, geo_id BIGINT, votes BIGINT, "
    "PRIMARY KEY (state, run_id, window_minutes, geo_id))"
)
_DECISIONS_DDL = (
    "(state VARCHAR, tbl VARCHAR, grp VARCHAR, model VARCHAR, rule INTEGER, instant BIGINT, run_id BIGINT, "
    "kept BOOLEAN, rule_version INTEGER, decided_by VARCHAR, epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, "
    "PRIMARY KEY (state, tbl, grp, model, rule, instant, run_id, epoch))"
)
_COVER_DDL = (
    "(tbl VARCHAR, state VARCHAR, rule_version INTEGER, fill_id VARCHAR, decisions BIGINT, epoch BIGINT, "
    "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (tbl, state, epoch))"
)


class _L3:
    """L3 as a DuckDB, through a reader that names no dialect (so the helpers take it for L3). Keeps every statement
    on a table and the rows each answered, by state, and refuses a read of a record table's rows (one selecting its
    ``votes``) that has no ``run_id`` set filter."""

    def __init__(self, record_tables: frozenset[str]) -> None:
        self.db = duckdb.connect()
        for name in (_FEED, _PROJ):
            self.db.execute(f"CREATE TABLE {name} {_TABLE_DDL}")
            self.db.execute(
                f"INSERT INTO {name} SELECT s.state, r.run_id, w.window_minutes, g.geo_id, r.run_id * 100 + g.geo_id "  # noqa: S608
                "FROM (VALUES ('OH'), ('PA')) s(state), range(1, 11) r(run_id), (VALUES (15), (30)) w(window_minutes), "
                "range(5) g(geo_id)"
            )
        self.db.execute(f"CREATE TABLE {_DECISIONS} {_DECISIONS_DDL}")
        self.db.execute(f"CREATE TABLE {_COVER} {_COVER_DDL}")
        self.db.execute(
            "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
        )
        self._inner = ThreadedDuckDB(self.db)
        self._record_tables = record_tables
        #: rows answered of each table's rows (a statement selecting ``votes``), by (table, state)
        self.rows: Counter[tuple[str, str]] = Counter()
        #: rows of the decisions table answered
        self.decisions = 0
        #: statements refused: a record table's rows read with no run set
        self.refused: list[str] = []

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        if query.lstrip().startswith("SELECT version()"):
            return [{"v": "PostgreSQL 16.4"}]
        self._judge(query)
        return await self._inner.fetch(query, *params)

    async def fetch_arrow(
        self, query: str, /, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        self._judge(query)
        answer = await self._inner.fetch_arrow(query, *params, types=types, size=size)
        for name in (_FEED, _PROJ):
            if f'FROM "{name}"' in query and '"votes"' in query and answer.num_rows:
                for state, count in zip(*_counts(answer.column("state")), strict=True):
                    self.rows[(name, state)] += count
        if f'FROM "{_DECISIONS}"' in query:
            self.decisions += answer.num_rows
        return answer

    def _judge(self, query: str) -> None:
        for name in self._record_tables:
            if f'FROM "{name}"' in query and '"votes"' in query and '"run_id" = ANY(' not in query:
                self.refused.append(query)
                raise AssertionError(f"a read of {name}'s rows with no run set: {query}")

    def read(self, table: str, state: str | None = None) -> int:
        return sum(count for (name, held), count in self.rows.items() if name == table and state in (None, held))

    def decide(self, state: str, kept: Sequence[int], *, version: int = 1, runs: Sequence[int] = _RUNS) -> None:
        values = ", ".join(
            f"('{state}', '{_FEED}', 'pres', 'm1', 1, {_T0 + run * 60_000_000}, {run}, {str(run in kept).lower()}, "
            f"{version}, 'load:1', 1, false)"
            for run in runs
        )
        self.db.execute(f"INSERT INTO {_DECISIONS} VALUES {values}")  # noqa: S608

    def cover(self, state: str, *, version: int = 1, epoch: int = 1) -> None:
        self.db.execute(
            f"INSERT INTO {_COVER} VALUES ('{_FEED}', '{state}', {version}, 'fill1', 10, {epoch}, false)"  # noqa: S608
        )


def _counts(column: Any) -> tuple[list[str], list[int]]:
    counted = pc.value_counts(column)
    return counted.field("values").to_pylist(), counted.field("counts").to_pylist()


class _Generations:
    async def current(self, table_name: str) -> str:
        return "inc:1"

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a rebuild advances nothing")


class _Log:
    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _RetryClock:
    """a fold's sleep for a failed rebuild's wait: each wait asked is kept, and runs until the test ends it."""

    def __init__(self) -> None:
        self.waits: list[float] = []
        self._ends: list[asyncio.Future[None]] = []

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        end: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._ends.append(end)
        await end

    def end(self) -> None:
        running = [end for end in self._ends if not end.done()]
        assert running, "no wait runs"
        running[0].set_result(None)


async def _until(done: Any, what: str, *, within: float = 20.0) -> None:
    ends = time.monotonic() + within
    while not done():
        assert time.monotonic() < ends, f"not within {within} s: {what}"
        await asyncio.sleep(0.02)


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test kept read")
    try:
        yield made
    finally:
        await made.close()


def _folds(
    root: Path,
    workers: ProcessWorkers,
    tables: Sequence[TableSchema],
    *,
    record: KeepRecord | None = _RECORD,
    retry_sleep: Any = asyncio.sleep,
) -> DeltaFolds:
    return DeltaFolds(
        root,
        [FoldedTable.of(schema, scope=_SCOPE) for schema in tables],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_sleep=retry_sleep,
        kept_record=record,
    )


async def _start(folds: DeltaFolds, l3: _L3) -> tuple[str, ...]:
    return tuple(await folds.start(l3, _Generations(), changes=_Log(), version=9, page_size=_PAGE))


def _held(root: Path, table: str) -> list[tuple[Any, ...]]:
    """every row the current full holds of ``table``, as (state, run, window, geo), sorted."""
    manifest = current_full_manifest(root)
    assert manifest is not None
    rows = [read_volume_file(root / part.whole_file) for part in manifest.tables[table].parts]
    held = pa.concat_tables([each.select(["state", "run_id", "window_minutes", "geo_id"]) for each in rows])
    return sorted(zip(*(held.column(name).to_pylist() for name in held.column_names), strict=True))


def _parts(root: Path, table: str) -> list[tuple[Any, ...]]:
    """each part of ``table``'s current full: its scope, rows and fingerprint."""
    manifest = current_full_manifest(root)
    assert manifest is not None
    return sorted((part.scope, part.rows, part.fingerprint) for part in manifest.tables[table].parts)


def _rebuilds(table: str, outcome: str) -> float:
    labels = {"table": table, "why": "cold_start", "outcome": outcome}
    return REGISTRY.get_sample_value("delta_fold_rebuilds_total", labels) or 0.0


def _rows_of(states: Sequence[str], runs: Sequence[int], windows: Sequence[int] = _WINDOWS) -> list[tuple[Any, ...]]:
    return sorted((state, run, window, geo) for state in states for run in runs for window in windows for geo in _GEOS)


async def test_a_record_table_reads_only_kept_runs_rows(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a rebuild of a table whose rule keeps a record reads every run of a state: L3 holds 10 runs a state,
    the record keeps 2, so rows read are the 2 runs' rows (the old code read all 10)."""
    l3 = _L3(frozenset())
    for state in _STATES:
        l3.decide(state, kept=(9, 10))
        l3.cover(state)
    folds = _folds(tmp_path, workers, [_feed_schema(_FEED, _NewestTwo)])
    try:
        assert await _start(folds, l3) == (_FEED,)
    finally:
        await folds.close()
    assert l3.read(_FEED) == len(_STATES) * 2 * _RUN_ROWS, l3.rows
    assert l3.decisions == len(_STATES) * len(_RUNS)
    assert _held(tmp_path, _FEED) == _rows_of(_STATES, (9, 10))


async def test_a_record_table_never_reads_a_state_whole(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if any statement reading the record table's rows has no run set filter: L3 refuses it, so the old whole
    read fails the rebuild."""
    l3 = _L3(frozenset({_FEED}))
    for state in _STATES:
        l3.decide(state, kept=(9, 10))
        l3.cover(state)
    folds = _folds(tmp_path, workers, [_feed_schema(_FEED, _NewestTwo)])
    try:
        assert await _start(folds, l3) == (_FEED,)
    finally:
        await folds.close()
    assert l3.refused == []
    assert _held(tmp_path, _FEED) == _rows_of(_STATES, (9, 10))


async def test_needle_rule_zero_prefix_reads_only_its_window(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a run the rule keeps only by its 15-minute window is read whole: the prefix ``(run_id 9,
    window_minutes 15)`` reads that window's rows of run 9 alone, beside run 10 whole."""
    l3 = _L3(frozenset({_FEED}))
    for state in _STATES:
        l3.decide(state, kept=(9, 10))
        l3.cover(state)
    folds = _folds(tmp_path, workers, [_feed_schema(_FEED, _Needle)])
    try:
        assert await _start(folds, l3) == (_FEED,)
    finally:
        await folds.close()
    window = len(_GEOS)
    assert l3.read(_FEED) == len(_STATES) * (_RUN_ROWS + window), l3.rows
    assert _held(tmp_path, _FEED) == sorted(_rows_of(_STATES, (10,)) + _rows_of(_STATES, (9,), (15,)))


async def _refused(
    tmp_path: Path,
    workers: ProcessWorkers,
    l3: _L3,
    rule: type[DeltaKeepRule],
    caplog: pytest.LogCaptureFixture,
    *,
    state: str,
    why: str,
) -> None:
    """the rebuild of the feed refuses for ``state`` with ``why``: the start answers, the refusal is logged with the
    fill command and counted, nothing is published, and no row of ``state`` is read."""
    refused = _rebuilds(_FEED, "refused")
    failed = _rebuilds(_FEED, "failed")
    clock = _RetryClock()
    folds = _folds(tmp_path, workers, [_feed_schema(_FEED, rule)], retry_sleep=clock.sleep)
    try:
        with caplog.at_level(logging.ERROR):
            assert await _start(folds, l3) == ()
    finally:
        await folds.close()
    assert _rebuilds(_FEED, "refused") == refused + 1
    assert _rebuilds(_FEED, "failed") == failed, "a refusal is counted refused, not failed"
    assert current_full_manifest(tmp_path) is None, "a refused rebuild publishes nothing"
    assert l3.read(_FEED, state) == 0, "no row of the state is read"
    command = _COMMAND.format(table=_FEED, state=state)
    logged = [
        getattr(record, "extra_data", {})
        for record in caplog.records
        if getattr(record, "extra_data", {}).get("command") == command
    ]
    assert logged == [{"table": _FEED, "state": state, "why": why, "command": command}], caplog.records


async def test_uncovered_state_refuses_naming_the_fill(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a state with rows and no cover is read (whole or otherwise) instead of refused naming the fill."""
    l3 = _L3(frozenset({_FEED}))
    for state in _STATES:
        l3.decide(state, kept=(9, 10))
    l3.cover("PA")
    await _refused(tmp_path, workers, l3, _NewestTwo, caplog, state="OH", why="no cover")
    assert l3.read(_FEED) == 0, "refused before any row is read"


async def test_cover_at_an_old_rule_version_refuses(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a cover written at an older rule version is trusted after the rule changed."""
    l3 = _L3(frozenset({_FEED}))
    for state in _STATES:
        l3.decide(state, kept=(9, 10))
    l3.cover("*")
    await _refused(tmp_path, workers, l3, _NewestTwoV2, caplog, state="OH", why="rule version 1, rule is 2")
    assert l3.read(_FEED) == 0, "refused before any row is read"


async def test_covered_state_with_no_kept_run_refuses(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a covered state whose record holds no kept run (the record was lost) is read whole or published
    empty: every state with rows keeps at least its newest run."""
    l3 = _L3(frozenset({_FEED}))
    l3.decide("PA", kept=(9, 10))
    l3.decide("OH", kept=())
    for state in _STATES:
        l3.cover(state)
    await _refused(tmp_path, workers, l3, _NewestTwo, caplog, state="OH", why="no kept run")


async def test_start_answers_while_refused(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a refused rebuild holds the writer's start: the start answers (so a write's begin, and the fill, go
    on) and the refused table waits for the recheck."""
    l3 = _L3(frozenset({_FEED}))
    l3.decide("PA", kept=(9, 10))
    clock = _RetryClock()
    folds = _folds(tmp_path, workers, [_feed_schema(_FEED, _NewestTwo)], retry_sleep=clock.sleep)
    try:
        assert await asyncio.wait_for(_start(folds, l3), 30) == ()
        await _until(lambda: clock.waits == [1.0], "the refused rebuild's wait")
        assert folds.started
    finally:
        await folds.close()


async def test_refused_rebuild_goes_on_after_the_fill(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a refused rebuild needs more than the fill to go on: once the decisions and cover are written and the
    recheck's wait passes, the full publishes the kept rows, by itself."""
    l3 = _L3(frozenset({_FEED}))
    clock = _RetryClock()
    folds = _folds(tmp_path, workers, [_feed_schema(_FEED, _NewestTwo)], retry_sleep=clock.sleep)
    try:
        assert await _start(folds, l3) == ()
        await _until(lambda: clock.waits == [1.0], "the refused rebuild's wait")
        # the fill: every state's decisions, then the cover rows last
        for state in _STATES:
            l3.decide(state, kept=(9, 10))
        l3.cover("*")
        clock.end()
        await _until(lambda: current_full_manifest(tmp_path) is not None, "the rebuild tried once its wait ended")
        await folds.wait()
    finally:
        await folds.close()
    assert _held(tmp_path, _FEED) == _rows_of(_STATES, (9, 10))
    assert l3.read(_FEED) == len(_STATES) * 2 * _RUN_ROWS


async def test_version_zero_table_reads_as_before(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a table whose rule keeps no record (version 0: the projections) is read by a record or refused: it is
    read whole, as today, beside a record table, and no decision of it is read."""
    l3 = _L3(frozenset({_FEED}))
    for state in _STATES:
        l3.decide(state, kept=(9, 10))
        l3.cover(state)
    folds = _folds(tmp_path, workers, [_feed_schema(_FEED, _NewestTwo), _feed_schema(_PROJ, _Everything)])
    try:
        assert sorted(await _start(folds, l3)) == [_FEED, _PROJ]
    finally:
        await folds.close()
    assert l3.read(_PROJ) == len(_STATES) * len(_RUNS) * _RUN_ROWS
    assert _held(tmp_path, _PROJ) == _rows_of(_STATES, _RUNS)
    assert l3.decisions == len(_STATES) * len(_RUNS), "decisions read only for the record table"


async def test_kept_read_full_equals_whole_read_full(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the full published from the kept rows differs from the full a whole read publishes (rows kept, parts,
    fingerprints), including when the record keeps too much: runs 8-10 kept, the rule keeps 9-10."""
    whole_root, kept_root = tmp_path / "whole", tmp_path / "kept"
    whole_l3 = _L3(frozenset())
    folds = _folds(whole_root, workers, [_feed_schema(_FEED, _NewestTwo)], record=None)
    try:
        assert await _start(folds, whole_l3) == (_FEED,)
    finally:
        await folds.close()
    assert whole_l3.read(_FEED) == len(_STATES) * len(_RUNS) * _RUN_ROWS, "read whole without a record"
    kept_l3 = _L3(frozenset({_FEED}))
    for state in _STATES:
        kept_l3.decide(state, kept=(8, 9, 10))
        kept_l3.cover(state)
    folds = _folds(kept_root, workers, [_feed_schema(_FEED, _NewestTwo)])
    try:
        assert await _start(folds, kept_l3) == (_FEED,)
    finally:
        await folds.close()
    assert kept_l3.read(_FEED) == len(_STATES) * 3 * _RUN_ROWS, "the record kept too much: its runs' rows read"
    assert _held(kept_root, _FEED) == _held(whole_root, _FEED) == _rows_of(_STATES, (9, 10))
    assert _parts(kept_root, _FEED) == _parts(whole_root, _FEED)
