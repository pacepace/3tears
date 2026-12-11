"""the fill of the kept-rows record (:mod:`threetears.core.collections.keep_fill`): every run a state holds decided
once, by key, a page at a time in a worker, the decisions written before the cover rows, and a failed fill leaving the
old cover trusted.

The table and the record live in an in-process DuckDB behind a reader that names no dialect, so the keyset helpers take
it for L3 (as ``test_keep_record.py`` does); every statement it is sent is kept. The writer appends each table the fill
hands it into DuckDB under the write version the test holds, as the product's load does under its LSF lane's version.
The worker pool is a stand-in that checks each job's arguments are plain data and runs it in place (one test runs the
real :class:`~threetears.core.process_workers.ProcessWorkers`).
"""

from __future__ import annotations

import random
from collections.abc import AsyncIterator, Iterator
from typing import Any, ClassVar

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

from threetears.core.collections import keep_fill  # noqa: E402
from threetears.core.collections.copy_key_work import from_ipc  # noqa: E402
from threetears.core.collections.delta_fold import FoldedTable  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule  # noqa: E402
from threetears.core.collections.keep_fill import FillReport, fill_decisions  # noqa: E402
from threetears.core.collections.keep_record import (  # noqa: E402
    DECISION_SCHEMA,
    RUN_SCHEMA,
    KeepRecord,
    keep_cover_schema,
    keep_decisions_schema,
    read_cover,
    read_decisions,
)
from threetears.core.keyed import ThreadedDuckDB  # noqa: E402
from threetears.core.process_memory import job_name  # noqa: E402
from threetears.core.process_workers import ProcessWorkers, require_plain  # noqa: E402

_FEED = "kf_feed"
_DECISIONS = "kf_keep_decisions"
_COVER = "kf_keep_cover"
_EPOCHS = "kf_scope_epochs"

#: the record's tables as a product declares them: declaring registers each as versioned, so every read is newest
_DECISIONS_SCHEMA = keep_decisions_schema(_DECISIONS, epochs=_EPOCHS, scope_prefix="lsf:")
_COVER_SCHEMA = keep_cover_schema(_COVER, epochs=_EPOCHS)

_RECORD = KeepRecord(decisions=_DECISIONS, cover=_COVER, fill_command="fill {table} {state}")

_DECISIONS_DDL = (
    "(state VARCHAR, tbl VARCHAR, grp VARCHAR, model VARCHAR, rule INTEGER, instant BIGINT, run_id BIGINT, "
    "kept BOOLEAN, rule_version INTEGER, decided_by VARCHAR, epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, "
    "PRIMARY KEY (state, tbl, grp, model, rule, instant, run_id, epoch))"
)
_COVER_DDL = (
    "(tbl VARCHAR, state VARCHAR, rule_version INTEGER, fill_id VARCHAR, decisions BIGINT, epoch BIGINT, "
    "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (tbl, state, epoch))"
)
_FEED_DDL = (
    "(state VARCHAR, grp VARCHAR, run_id BIGINT, seq BIGINT, instant BIGINT, value BIGINT, "
    "PRIMARY KEY (state, grp, run_id, seq))"
)

#: an hour in microseconds: the test rule keeps every run on the hour
_HOUR = 3_600_000_000

#: a quarter hour in microseconds: the runs' spacing
_QUARTER = _HOUR // 4

#: the first run's time, on the hour
_T0 = 1_762_300_800_000_000

#: the run's identity columns, as the test rule's decisions group them
_GROUP = ["state", "tbl", "grp", "model", "rule"]


class _Rule(DeltaKeepRule):
    """keeps each (state, group)'s newest run and every run on the hour; monotone (a run off the hour and not the newest
    is let go for good once a newer run lands)."""

    version: ClassVar[int] = 1
    run_columns: ClassVar[tuple[str, ...]] = ("grp", "run_id", "instant")

    @classmethod
    def runs_of(cls, table: str, rows: Any) -> Any:
        runs = rows.group_by(["state", "grp", "run_id", "instant"], use_threads=False).aggregate([])
        count = runs.num_rows
        return pa.table(
            {
                "state": runs.column("state"),
                "tbl": pa.repeat(pa.scalar(table, pa.string()), count),
                "grp": runs.column("grp"),
                "model": pa.repeat(pa.scalar("m1", pa.string()), count),
                "rule": pa.repeat(pa.scalar(0, pa.int32()), count),
                "instant": runs.column("instant"),
                "run_id": runs.column("run_id"),
            },
            schema=RUN_SCHEMA,
        )

    @classmethod
    def decide(cls, runs: Any) -> Any:
        newest = runs.group_by(_GROUP, use_threads=False).aggregate([("instant", "max")])
        joined = runs.join(newest, keys=_GROUP)
        kept = pc.or_(pc.equal(joined.column("instant"), joined.column("instant_max")), _on_hour(joined))
        return joined.select(RUN_SCHEMA.names).append_column("kept", kept)

    @classmethod
    def keep(cls, rows: Any) -> Any:
        newest = rows.group_by(["state", "grp"], use_threads=False).aggregate([("instant", "max")])
        joined = rows.join(newest, keys=["state", "grp"])
        kept = pc.or_(pc.equal(joined.column("instant"), joined.column("instant_max")), _on_hour(joined))
        return joined.filter(kept).drop_columns(["instant_max"])


class _Unrecorded(DeltaKeepRule):
    """a rule of version 0: its table keeps no record."""


def _on_hour(rows: Any) -> Any:
    instant = rows.column("instant")
    return pc.equal(pc.multiply(pc.divide(instant, _HOUR), _HOUR), instant)


def _table(rule: type[DeltaKeepRule] = _Rule) -> FoldedTable:
    return FoldedTable(
        name=_FEED,
        key=("state", "grp", "run_id", "seq"),
        columns=("state", "grp", "run_id", "seq", "instant", "value"),
        scope=("state", "lsf:"),
        keep=rule,
        kinds=(
            ("state", "string"),
            ("grp", "string"),
            ("run_id", "bigint"),
            ("seq", "bigint"),
            ("instant", "bigint"),
            ("value", "bigint"),
        ),
    )


@pytest.fixture
def db() -> Iterator[Any]:
    conn = duckdb.connect()
    conn.execute(f"CREATE TABLE {_FEED} {_FEED_DDL}")
    conn.execute(f"CREATE TABLE {_DECISIONS} {_DECISIONS_DDL}")
    conn.execute(f"CREATE TABLE {_COVER} {_COVER_DDL}")
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    yield conn
    conn.close()


class _Events:
    """what happened, in order: the table's statements and the workers' jobs."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, Any]] = []


class _L3:
    """an L3 reader answering from DuckDB, naming no dialect; it keeps every statement sent and its parameters."""

    def __init__(self, conn: Any, events: _Events) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.events = events
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.sent.append((query, params))
        answer: list[dict[str, Any]] = await self._inner.fetch(query, *params)
        if _FEED in query and '"seq"' in query:  # a page of the table's rows (the states' read selects the state alone)
            self.events.seen.append(("read", len(answer)))
        return answer


class _Workers:
    """the worker pool, stood in: each job's arguments checked plain (as the real pool checks them) and run in place."""

    def __init__(self, events: _Events) -> None:
        self.events = events

    async def run(self, job: Any, *args: Any, inline: bool = False) -> Any:
        name = job_name(job)
        require_plain(args, what=name)
        if job is keep_fill.runs_job:
            self.events.seen.append(("runs_job", from_ipc(args[2]).num_rows))
        else:
            self.events.seen.append((name, None))
        _IN_A_JOB.append(name)
        try:
            answer = job(*args)
        finally:
            _IN_A_JOB.pop()
        require_plain(answer, what=name)
        return answer


#: the job the stand-in pool is running now, if any: what the frame job checks it is called inside
_IN_A_JOB: list[str] = []


def _framed_for_test(name: str, rows: Any) -> Any:
    """a product's frame job, as the writer writes it: the record table's name and its rows as one struct column,
    called only inside a worker job (the stand-in pool's)."""
    assert _IN_A_JOB, "the frame was made outside a worker job"
    return pa.table({"made_in": pa.repeat(pa.scalar(_IN_A_JOB[-1]), rows.num_rows), name: rows.to_struct_array()})


class _Writer:
    """the caller's writer: each table appended to DuckDB under the write version held (``epoch``), every call kept in
    order; ``fail_at`` makes that call (counting from 1) raise."""

    def __init__(self, conn: Any, *, epoch: int, fail_at: int | None = None) -> None:
        self.conn = conn
        self.epoch = epoch
        self.fail_at = fail_at
        self.calls: list[tuple[str, Any]] = []

    async def __call__(self, rows: Any, name: str) -> None:
        if self.fail_at is not None and len(self.calls) + 1 == self.fail_at:
            raise RuntimeError("the write failed")
        self.calls.append((name, rows))
        self.conn.register("incoming", rows)
        try:
            self.conn.execute(f"INSERT INTO {name} SELECT *, {self.epoch}, false FROM incoming")  # noqa: S608
        finally:
            self.conn.unregister("incoming")


def _seed(conn: Any, rows: Any) -> None:
    conn.register("seeded", rows)
    try:
        conn.execute(f"INSERT INTO {_FEED} SELECT * FROM seeded")  # noqa: S608
    finally:
        conn.unregister("seeded")


def _rows(spec: list[tuple[str, str, int, int, int]]) -> Any:
    """the feed's rows: ``(state, grp, run_id, instant, rows of the run)`` a run."""
    state: list[str] = []
    grp: list[str] = []
    run_id: list[int] = []
    seq: list[int] = []
    instant: list[int] = []
    for run_state, run_grp, run, at, count in spec:
        for index in range(count):
            state.append(run_state)
            grp.append(run_grp)
            run_id.append(run)
            seq.append(index)
            instant.append(at)
    return pa.table(
        {
            "state": pa.array(state, pa.string()),
            "grp": pa.array(grp, pa.string()),
            "run_id": pa.array(run_id, pa.int64()),
            "seq": pa.array(seq, pa.int64()),
            "instant": pa.array(instant, pa.int64()),
            "value": pa.array(range(len(state)), pa.int64()),
        }
    )


def _two_states() -> Any:
    """PA and OH, two groups each, five runs a group a quarter hour apart (the first on the hour), three rows a run."""
    spec = [
        (state, grp, 1000 * s + 100 * g + run, _T0 + run * _QUARTER, 3)
        for s, state in enumerate(("PA", "OH"))
        for g, grp in enumerate(("a", "b"))
        for run in range(5)
    ]
    return _rows(spec)


def _decided(calls: list[tuple[str, Any]]) -> Any:
    tables = [rows for name, rows in calls if name == _DECISIONS]
    return pa.concat_tables(tables) if tables else DECISION_SCHEMA.empty_table()


async def _fill(
    db: Any, *, writer: _Writer, states: list[str] | None = None, fill_id: str = "f1", page_size: int = 4
) -> tuple[FillReport, _L3, _Events]:
    events = _Events()
    l3 = _L3(db, events)
    report = await fill_decisions(
        l3,
        writer,
        _RECORD,
        _table(),
        states=states,
        fill_id=fill_id,
        page_size=page_size,
        workers=_Workers(events),  # type: ignore[arg-type]
    )
    return report, l3, events


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test keep fill")
    try:
        yield made
    finally:
        await made.close()


async def test_fill_writes_one_decision_per_state_run_rule(db: Any, workers: ProcessWorkers) -> None:
    """Flips if a fill writes a run twice or misses one, stamps the wrong rule version or fill, or reports counts that
    are not what it wrote. Real worker processes: the jobs and the rule cross the process boundary."""
    _seed(db, _two_states())
    writer = _Writer(db, epoch=10)
    report = await fill_decisions(
        _L3(db, _Events()), writer, _RECORD, _table(), states=None, fill_id="f1", page_size=4, workers=workers
    )
    decided = _decided(writer.calls)
    assert decided.schema == DECISION_SCHEMA
    assert decided.num_rows == 20
    keys = decided.group_by(RUN_SCHEMA.names, use_threads=False).aggregate([])
    assert keys.num_rows == 20
    assert set(decided.column("rule_version").to_pylist()) == {1}
    assert set(decided.column("decided_by").to_pylist()) == {"fill:f1"}
    # each group keeps its newest run and its run on the hour: two of five, eight in all
    assert pc.sum(decided.column("kept").cast(pa.int64())).as_py() == 8
    assert report == FillReport(
        table=_FEED, states=report.states, rows_read=60, runs=20, decisions=20, kept=8, seconds=report.seconds
    )
    assert sorted(report.states) == ["OH", "PA"]
    cover = await read_cover(_L3(db, _Events()), _RECORD, _FEED)
    counts = dict(zip(cover.column("state").to_pylist(), cover.column("decisions").to_pylist(), strict=True))
    assert counts == {"PA": 10, "OH": 10, "*": 0}
    assert set(cover.column("fill_id").to_pylist()) == {"f1"}
    assert set(cover.column("rule_version").to_pylist()) == {1}


async def test_fill_twice_gives_the_same_decisions(db: Any) -> None:
    """Flips if a second fill decides any key differently from the first, or its decisions are not the newest read
    (re-running the fill must be safe: same ``kept`` for every key, newer versions)."""
    _seed(db, _two_states())
    first = _Writer(db, epoch=10)
    await _fill(db, writer=first, fill_id="f1")
    second = _Writer(db, epoch=11)
    await _fill(db, writer=second, fill_id="f2")
    one, two = _decided(first.calls), _decided(second.calls)
    assert one.num_rows == two.num_rows == 20
    joined = one.select([*RUN_SCHEMA.names, "kept"]).join(
        two.select([*RUN_SCHEMA.names, "kept"]), keys=RUN_SCHEMA.names, right_suffix="_2"
    )
    assert joined.num_rows == 20
    assert joined.column("kept").to_pylist() == joined.column("kept_2").to_pylist()
    for state in ("PA", "OH"):
        read = await read_decisions(_L3(db, _Events()), _RECORD, _FEED, state)
        assert read.num_rows == 10
        assert set(read.column("decided_by").to_pylist()) == {"fill:f2"}
    cover = await read_cover(_L3(db, _Events()), _RECORD, _FEED)
    assert set(cover.column("fill_id").to_pylist()) == {"f2"}


async def test_a_frame_job_hands_the_writer_frames_made_in_the_workers(db: Any) -> None:
    """Flips if the frame of the decisions or of the cover rows is made outside a worker job (in the serving process),
    the cover rows are built and framed in more than one job, or a frame holds other rows than the rows the fill
    writes with no frame job."""
    _seed(db, _two_states())
    plain = _Writer(db, epoch=10)
    await _fill(db, writer=plain)
    framed: list[tuple[str, Any]] = []

    async def writer(rows: Any, name: str) -> None:
        framed.append((name, rows))

    events = _Events()
    await fill_decisions(
        _L3(db, events),
        writer,
        _RECORD,
        _table(),
        states=None,
        fill_id="f1",
        page_size=4,
        workers=_Workers(events),  # type: ignore[arg-type]
        frame=_framed_for_test,
    )
    assert [name for name, _ in framed] == [name for name, _ in plain.calls] == [_DECISIONS, _DECISIONS, _COVER]
    assert [frame.column("made_in").unique().to_pylist() for _, frame in framed] == [
        ["decide_job"],
        ["decide_job"],
        ["cover_job"],
    ]
    assert [event for event in events.seen if event[0] == "cover_job"] == [("cover_job", None)]
    for (name, frame), (_, rows) in zip(framed, plain.calls, strict=True):
        assert pa.Table.from_struct_array(frame.column(name).combine_chunks()) == rows


async def test_cover_rows_are_written_after_every_decision(db: Any) -> None:
    """Flips if a cover row is written before any state's decisions, or in more than one write (the cover is the
    swap: one write, last)."""
    _seed(db, _two_states())
    writer = _Writer(db, epoch=10)
    await _fill(db, writer=writer)
    names = [name for name, _ in writer.calls]
    assert names[-1] == _COVER
    assert names.count(_COVER) == 1
    assert names[:-1] == [_DECISIONS, _DECISIONS]


async def test_fill_of_one_state_writes_only_that_state_and_its_cover(db: Any) -> None:
    """Flips if a fill asked for one state decides, reads or covers another, or writes the every-state ``*`` row."""
    _seed(db, _two_states())
    writer = _Writer(db, epoch=10)
    report, l3, _ = await _fill(db, writer=writer, states=["OH"])
    assert report.states == ("OH",)
    assert set(_decided(writer.calls).column("state").to_pylist()) == {"OH"}
    cover = [rows for name, rows in writer.calls if name == _COVER]
    assert len(cover) == 1
    assert cover[0].column("state").to_pylist() == ["OH"]
    assert cover[0].column("decisions").to_pylist() == [10]
    for sql, params in l3.sent:
        if _FEED in sql:
            assert "PA" not in repr(params), (sql, params)


async def test_fill_reads_by_state_prefix_and_only_the_rule_columns(db: Any) -> None:
    """Flips if a statement of the table's rows reads more than one state, or selects a column past the key and the
    rule's run columns (``value`` is never read), or the states are found by reading rows."""
    _seed(db, _two_states())
    _, l3, _ = await _fill(db, writer=_Writer(db, epoch=10))
    reads = [(sql, params) for sql, params in l3.sent if _FEED in sql]
    assert reads
    row_reads = [(sql, params) for sql, params in reads if '"seq"' in sql]
    assert row_reads
    for sql, params in reads:
        assert '"value"' not in sql, sql
    for sql, params in row_reads:
        projection = sql.split(" FROM ", 1)[0]
        assert projection.endswith('"state", "grp", "run_id", "seq", "instant"'), projection
        named = [state for state in ("PA", "OH") if state in repr(params)]
        assert len(named) == 1, (sql, params)
    # the states themselves: only the state column is selected
    state_reads = [sql for sql, _ in reads if '"seq"' not in sql]
    assert state_reads
    for sql in state_reads:
        assert '"grp"' not in sql.split(" FROM ", 1)[0], sql


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
async def test_fill_matches_the_whole_keep_rule(db: Any, seed: int) -> None:
    """Flips if the rows of the runs the fill keeps differ from what the rule's whole-state ``keep`` keeps: a run's
    rows split across pages, a group's runs not all decided together, or a decision lost on the way to the writer."""
    chance = random.Random(seed)  # noqa: S311 - test data
    spec: list[tuple[str, str, int, int, int]] = []
    run = 0
    for state in ("PA", "OH", "MI"):
        for grp in ("a", "b", "c"):
            for _ in range(chance.randint(1, 12)):
                run += 1
                spec.append((state, grp, run, _T0 + chance.randint(0, 40) * _QUARTER, chance.randint(1, 4)))
    rows = _rows(spec)
    _seed(db, rows)
    writer = _Writer(db, epoch=10)
    await _fill(db, writer=writer, page_size=3)
    decided = _decided(writer.calls)
    kept_runs = decided.filter(decided.column("kept")).select(["state", "grp", "run_id"])
    by_fill = rows.join(kept_runs, keys=["state", "grp", "run_id"], join_type="inner")
    by_rule = _Rule.keep(rows)

    def keys(table: Any) -> set[tuple[Any, ...]]:
        return set(zip(*(table.column(name).to_pylist() for name in ("state", "grp", "run_id", "seq")), strict=True))

    assert keys(by_fill) == keys(by_rule)


async def test_fill_never_holds_more_than_a_page_of_rows(db: Any) -> None:
    """Flips if the fill reads a second page of a state's rows before the first went to a worker, or hands a worker
    more than a page: pages are reduced to runs as they come, never gathered."""
    _seed(db, _two_states())
    _, _, events = await _fill(db, writer=_Writer(db, epoch=10), page_size=4)
    seen = [event for event in events.seen if event[0] in {"read", "runs_job"}]
    reads = [event for event in seen if event[0] == "read" and event[1] > 0]
    assert len(reads) > 4  # 30 rows a state, pages of 4: many pages
    for earlier, later in zip(seen, seen[1:], strict=False):
        if earlier[0] == "read" and earlier[1] > 0:
            assert later[0] == "runs_job", seen
    assert all(rows <= 4 for kind, rows in seen if kind == "runs_job"), seen


async def test_failed_fill_writes_no_cover(db: Any) -> None:
    """Flips if a fill that fails part-way writes any cover row: readers must go on trusting the old cover."""
    _seed(db, _two_states())
    await _fill(db, writer=_Writer(db, epoch=10), fill_id="old")
    failing = _Writer(db, epoch=11, fail_at=2)
    with pytest.raises(RuntimeError, match="the write failed"):
        await _fill(db, writer=failing, fill_id="new")
    assert [name for name, _ in failing.calls] == [_DECISIONS]
    cover = await read_cover(_L3(db, _Events()), _RECORD, _FEED)
    assert set(cover.column("fill_id").to_pylist()) == {"old"}


async def test_a_table_that_keeps_no_record_is_refused(db: Any) -> None:
    """Flips if a fill of a table whose rule is version 0 reads or writes anything."""
    writer = _Writer(db, epoch=10)
    events = _Events()
    l3 = _L3(db, events)
    with pytest.raises(ValueError, match="keeps no decisions record"):
        await fill_decisions(
            l3,
            writer,
            _RECORD,
            _table(_Unrecorded),
            states=None,
            fill_id="f1",
            page_size=4,
            workers=_Workers(events),  # type: ignore[arg-type]
        )
    assert l3.sent == []
    assert writer.calls == []
