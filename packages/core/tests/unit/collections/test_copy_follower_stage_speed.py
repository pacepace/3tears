"""a copy follower stages one load of many epochs from their files at wire speed: one pass's change records read
together, never one round trip an epoch.

Replay run 20 (2026-11-29): one LSF load, about 175,000 rows over 560 scopes committing an epoch a scope, took a
copy follower's pass 23-47 s staging and 20-36 s applying, against about 12 s for the whole pass (0.07 s a 1,000 rows,
the wire's speed). A bare apply of that size in the shared copy took 0.6 s. The staging read each epoch's change
record in turn (``_merge_from_files``): 560 reads of the change log a pass, each one the log's state and a named
consumer made, read and deleted a key (``EpochGenerationReader.change``), tens of ms each on the cluster.

The world here is the real follower over the real shared copy (its apply and query workers), the real delta files on
a volume, and a change log that costs a round trip a read (:data:`_ROUND_TRIP`, under what the replay measured a
record: 23 s / 560 = 41 ms). The night it holds is 2,000 scopes; the load rewrites 560 of them, a file and an epoch
each. The contract this pins:

- the pass reads the change records of all its epochs in one read of the log a table, never one a record;
- the pass stages and applies the load at wire speed: within :data:`_WIRE_MULTIPLE` times the bare wire work for the
  same rows, every row of it as L3 holds it.

The bare wire work is the least a copy can do with the load: its 174,720 rows applied as one change, one bulk upsert,
by the same apply worker into a copy holding the same night (:func:`_bare_copy`), with no log, no epochs, no delta files
and no follower. Everything the pass adds to that -- reading the 560 records, the 560 files, merging each key's epochs,
staging -- is what "at wire speed" bounds. Both are measured the same way, turn about over :data:`_ROUNDS` rounds, each
side its least: the CPU of this process and the copy's workers
(:func:`~threetears.core.testing.calibrate.tree_cpu_seconds`), the pass's plus the round trips it waited on, counted
(:data:`_ROUND_TRIP` each). A CPU second and a counted round trip cost the same on a busy host as on a quiet one, and
the bare, measured on the same host in the same run, carries the host's speed for this work (its cores, caches, its
DuckDB and Arrow) into the bound, where a fixed figure in seconds scaled by a host-wide probe did not: brooks-nas, quiet
in the exclusive suite, ran this pass at 2.1x the reference while the probe rated it 1.4x, and failed 13 of 13 runs
(2026-11-29 to 12-02).

Measured 2026-12-02: the pass 2.58-2.62x its bare on the pool (bare 2.7-3.1 s of CPU, three runs), 2.3x on a 24-CPU
Linux host (pass 25.9-29.1 s, bare 11.4-12.7 s), and 2.3x there again with a CPU burner on every core (wall 4x, CPU
unchanged). The bound is 3.5x: a third over the worst seen. The pass's guarded regression, one read of the log an epoch
(560 round trips at 40 ms, 22.4 s), read 5.2x there (a scratch edit, 2026-12-02) and would read about 10x on the pool.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import logging
import resource
from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.shared_copy import ROWS, ChangePage  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    rail_arrow_types,
)
from threetears.core.testing.calibrate import tree_cpu_seconds  # noqa: E402
from threetears.core.testing.loop_lateness import TimesApart  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402

_TABLE = "results"
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
    Column(name="candidate", column_type=STRING_TYPE),
    Column(name="party", column_type=STRING_TYPE),
    Column(name="note", column_type=STRING_TYPE),
    Column(name="date_created", column_type=DATETIMETZ_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_TYPES = rail_arrow_types(_COLUMNS)
_FOLLOWED = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)

#: the night the copy holds: its scopes and each one's rows
_NIGHT_SCOPES = 2_000
_NIGHT_ROWS = 100
#: the load: the scopes it rewrites (an epoch and a file each) and each one's rows, 100 of them held, the rest new
_LOAD_SCOPES = 560
_LOAD_ROWS = 312
_LOADED = _LOAD_SCOPES * _LOAD_ROWS

#: what one read of the change log costs: a round trip to the broker (the replay's 23-47 s over 560 records is 41-84
#: ms a record, each its state read and a named consumer made, read and deleted; this is under it)
_ROUND_TRIP = 0.040

#: the most the pass may cost against the bare wire work for its rows (the module's docstring): 2.3-2.6x measured, a third
#: of headroom over it, under the 5.2x (a 24-CPU Linux host) to ~10x (the pool) a read of the log an epoch costs
_WIRE_MULTIPLE = 3.5

#: rounds of the pass and its bare, turn about; each side is judged on its least
_ROUNDS = 3

_BORN = datetime(2026, 11, 3, 21, 45, tzinfo=UTC)
_LATER = datetime(2026, 11, 4, 3, 0, tzinfo=UTC)

_OPENED: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while _OPENED:
        _OPENED.pop()()


@pytest.fixture(autouse=True)
def _files_open() -> Iterator[None]:
    """this process (and the workers it starts) may open as many files as the host allows, as a pod may: the night's
    2,000 scopes are a part file each, which a query worker maps at once (past the pool's default soft limit of
    1,024, "Too many open files")."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = hard if hard != resource.RLIM_INFINITY else max(soft, 65_536)
    resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _scope(at: int) -> str:
    return f"S{at:04d}"


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _L3:
    """L3 as a DuckDB answering ``fetch`` on a thread; counts every statement."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        self.db.execute("SET TimeZone = 'UTC'")
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, candidate VARCHAR, party VARCHAR, "
            "note VARCHAR, date_created TIMESTAMPTZ, PRIMARY KEY (state, geo_id))"
        )
        self.statements = 0

    def put(self, rows: Any) -> None:
        self.db.register("_put", rows)
        try:
            self.db.execute(f"INSERT OR REPLACE INTO {_TABLE} SELECT {', '.join(_NAMES)} FROM _put")  # noqa: S608
        finally:
            self.db.unregister("_put")

    def held(self) -> list[tuple[Any, ...]]:
        return sorted(self.db.execute(f"SELECT {', '.join(_NAMES)} FROM {_TABLE}").fetchall())  # noqa: S608

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, _dict_rows)
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return rows


class _Log:
    """the table's generation and its change records, every read of them a round trip (:data:`_ROUND_TRIP`), counted
    by kind: a record read alone (``change``), a walk (``changes_after``, the registry's hearing), and a pass's records
    read together (``changes_of``) when the reader has it."""

    def __init__(self) -> None:
        self.count = 0
        self.records: dict[str, EpochChange] = {}
        self.reads: dict[str, int] = {"change": 0, "changes_after": 0, "changes_of": 0}
        self.round_trip = 0.0

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def commit(self, keys: Sequence[tuple[str, int]], delta_file: str | None = None) -> str:
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE, token=token, rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys], delta_file=delta_file
        )
        return token

    async def _trip(self, kind: str) -> None:
        self.reads[kind] += 1
        if self.round_trip:
            await asyncio.sleep(self.round_trip)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        await self._trip("change")
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        await self._trip("changes_of")
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        await self._trip("changes_after")
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        found = [self.records[f"inc:{n}"] for n in range(low + 1, high + 1) if f"inc:{n}" in self.records]
        return EpochWalk(changes=tuple(found), complete=len(found) == high - low)


class _Scopes:
    """the writer's record as ScopeEpochs answers it: each scope's epoch, nothing held."""

    def __init__(self, scopes: int) -> None:
        self.version = 1
        self.epochs: dict[str, int] = {f"state:{_scope(at)}": 1 for at in range(scopes)}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


def _night(scopes: int, rows: int) -> Any:
    count = scopes * rows
    geo = pa.array([at % rows for at in range(count)], pa.int64())
    return pa.table(
        {
            "state": pa.array([_scope(at // rows) for at in range(count)], pa.string()),
            "geo_id": geo,
            "votes": geo,
            "candidate": pa.array([f"candidate {at % 7}" for at in range(count)], pa.string()),
            "party": pa.array(["DEM" if at % 2 else "REP" for at in range(count)], pa.string()),
            "note": pa.array(["first"] * count, pa.string()),
            "date_created": pa.repeat(pa.scalar(_BORN, _TYPES["date_created"]), count),
        }
    )


def _load_of(at: int, rows: int, round_: int = 0) -> Any:
    """one scope's rows of the load: every column set, the votes those of load ``round_`` (each round changes them)."""
    geo = pa.array(range(rows), pa.int64())
    first = 1_000 * (round_ + 1)
    return pa.table(
        {
            "state": pa.array([_scope(at)] * rows, pa.string()),
            "geo_id": geo,
            "votes": pa.array(range(first, first + rows), pa.int64()),
            "candidate": pa.array([f"candidate {g % 9}" for g in range(rows)], pa.string()),
            "party": pa.array(["IND"] * rows, pa.string()),
            "note": pa.array(["second"] * rows, pa.string()),
            "date_created": pa.repeat(pa.scalar(_LATER, _TYPES["date_created"]), rows),
        }
    )


def _loaded(volume: Path, l3: _L3, log: _Log, lock: _Scopes, scopes: int, rows: int, round_: int = 0) -> None:
    """load ``round_`` as its writer commits it: a file and an epoch a scope, L3 holding its rows. Blocking (the test's
    own setup, on a thread)."""
    for at in range(scopes):
        put = _load_of(at, rows, round_)
        delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
        delta.arrow(put, list(_NAMES))
        name = write_delta_file(volume, delta, f"load-{round_}-{at}")
        l3.put(put)
        log.commit([(_scope(at), g) for g in range(rows)], delta_file=name)
        lock.commit(f"state:{_scope(at)}")


async def _world(scopes: int, rows: int) -> tuple[_L3, _Log, _Scopes, SharedCopy, CopyFollower]:
    """the follower over the shared copy, holding a night of ``scopes`` scopes of ``rows`` rows each."""
    l3, log, lock = _L3(), _Log(), _Scopes(scopes)
    # the night built on the thread as well: built on the loop, its 200,000 rows held one turn 0.3 s (the loop-stall
    # guard, 2026-11-30)
    await asyncio.to_thread(lambda: l3.put(_night(scopes, rows)))
    log.count += 1
    log.records[f"inc:{log.count}"] = EpochChange(table=_TABLE, token=f"inc:{log.count}", whole_table=True)
    shared = await SharedCopy([_FOLLOWED]).started()
    registry = CollectionRegistry()
    registry.follow_generation(_TABLE)
    follower = CopyFollower(
        registry,
        [_FOLLOWED],
        shared.copy,
        l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=50_000,
        stamp_table="scope_epochs",
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    follower.register()
    await follower.warm()
    assert await follower.catch_up()
    return l3, log, lock, shared, follower


class _PassLines(logging.Handler):
    """the follower's pass lines, each one's phase seconds."""

    def __init__(self) -> None:
        super().__init__()
        self.seconds: list[dict[str, float]] = []

    def emit(self, record: logging.LogRecord) -> None:
        extra = getattr(record, "extra_data", None)
        if record.getMessage() == "copy follower pass applied" and isinstance(extra, dict):
            self.seconds.append(dict(extra["seconds"]))


def _rows_as_copy(rows: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """L3's rows as the copy holds them: its instants as the rail answers them."""
    return [(*row[:-1], row[-1].astimezone(UTC) if row[-1] is not None else None) for row in rows]


async def test_a_pass_reads_its_epochs_change_records_in_one_read_of_the_log(_volume: Path) -> None:
    """Flips if a pass staging a load of many epochs from their files reads the change log once an epoch (40 reads of
    the log here, each a round trip; 560 at the replay's load) rather than its epochs' records together, once a table;
    or if the copy then differs from L3, or anything was read from L3."""
    l3, log, lock, shared, follower = await _world(60, 5)
    try:
        await asyncio.to_thread(_loaded, _volume, l3, log, lock, 40, 8)
        log.reads = dict.fromkeys(log.reads, 0)
        l3.statements = 0
        assert await follower.catch_up()
        # the registry's hearing walks the log once; the stage reads every epoch's record in one read
        assert log.reads == {"change": 0, "changes_after": 1, "changes_of": 1}, log.reads
        assert l3.statements == 0
        assert await asyncio.to_thread(lambda: shared.rows(_TABLE, _NAMES) == _rows_as_copy(l3.held()))
    finally:
        await shared.close()


def _load_rows(round_: int) -> Any:
    """load ``round_``'s rows, every scope's, as one table: what the bare wire work applies in one change."""
    return pa.concat_tables([_load_of(at, _LOAD_ROWS, round_) for at in range(_LOAD_SCOPES)])


async def _bare_copy() -> SharedCopy:
    """the wire's own copy: a shared copy of the followed table holding the same night, no follower over it."""
    shared = await SharedCopy([_FOLLOWED]).started()
    night = await asyncio.to_thread(_night, _NIGHT_SCOPES, _NIGHT_ROWS)
    await shared.copy.backend.apply([ChangePage(ROWS, _TABLE, night)], whole={_TABLE})
    return shared


async def _tree_cpu(work: Callable[[], Awaitable[Any]]) -> tuple[float, Any]:
    """the CPU this process and its workers spent on ``work`` (:func:`tree_cpu_seconds`), from a collected heap, and
    what it answered."""
    # a full collection walks the whole heap: 0.29 s here, past the loop-stall guard's turn, so off the loop
    await asyncio.to_thread(gc.collect)
    began = tree_cpu_seconds()
    answered = await work()
    return tree_cpu_seconds() - began, answered


# bounds a cost against its bare, measured beside it: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_pass_stages_and_applies_a_load_of_many_epochs_at_wire_speed(
    _volume: Path, record_property: Callable[[str, object], None]
) -> None:
    """Flips if one pass of a 174,720-row load over 560 scopes, an epoch and a file each, costs past
    :data:`_WIRE_MULTIPLE` times the bare wire work for the same rows -- the same rows applied as one change into a
    copy of the same night (:func:`_bare_copy`) -- in its processes' CPU and the log's round trips it waits on. Its
    change records read one an epoch, a round trip each, cost 22 s of waits alone at the 40 ms a read the replay ran
    under."""
    TimesApart.check("the pass's and the bare's tree CPU")
    l3, log, lock, shared, follower = await _world(_NIGHT_SCOPES, _NIGHT_ROWS)
    bare = await _bare_copy()
    passes: list[tuple[float, float, dict[str, int], list[dict[str, float]]]] = []
    bares: list[float] = []
    try:
        for round_ in range(_ROUNDS):
            # the round's load committed, untimed: a file and an epoch a scope, each scope's votes new
            await asyncio.to_thread(_loaded, _volume, l3, log, lock, _LOAD_SCOPES, _LOAD_ROWS, round_)
            log.round_trip = _ROUND_TRIP
            log.reads = dict.fromkeys(log.reads, 0)
            lines = _PassLines()
            logger = logging.getLogger("threetears.core.collections.copy_follower")
            logger.addHandler(lines)
            level = logger.level
            logger.setLevel(logging.INFO)
            try:
                spent, caught_up = await _tree_cpu(follower.catch_up)
            finally:
                logger.removeHandler(lines)
                logger.setLevel(level)
            assert caught_up
            reads = dict(log.reads)
            log.round_trip = 0.0
            passes.append((spent + sum(reads.values()) * _ROUND_TRIP, spent, reads, lines.seconds))
            rows = await asyncio.to_thread(_load_rows, round_)
            spent, _ = await _tree_cpu(functools.partial(bare.copy.backend.apply, [ChangePage(ROWS, _TABLE, rows)]))
            bares.append(spent)
        same = await asyncio.to_thread(lambda: shared.rows(_TABLE, _NAMES) == _rows_as_copy(l3.held()))
        bare_same = await asyncio.to_thread(lambda: bare.rows(_TABLE, _NAMES) == _rows_as_copy(l3.held()))
    finally:
        await bare.close()
        await shared.close()
    assert same, "the copy does not hold L3's rows after the passes"
    assert bare_same, "the bare copy does not hold L3's rows: it did not do the same work"
    cost, spent, reads, phases = min(passes, key=lambda taken: taken[0])
    baseline = min(bares)
    record_property("pass_seconds", round(cost, 3))
    record_property("bare_seconds", round(baseline, 3))
    record_property("pass_bare_ratio", round(cost / baseline, 3))
    print(
        f"pass {cost:.2f} s ({spent:.2f} s of CPU, {cost - spent:.2f} s of round trips), bare {baseline:.2f} s of CPU, "
        f"{cost / baseline:.1f}x; every round: passes {[round(taken[0], 2) for taken in passes]}, bares "
        f"{[round(each, 2) for each in bares]}; reads {reads}, phases {phases}"
    )
    assert cost <= _WIRE_MULTIPLE * baseline, (
        f"the pass cost {cost:.2f} s for {_LOADED} rows ({spent:.2f} s of its processes' CPU, {cost - spent:.2f} s of "
        f"round trips to the log), {cost / baseline:.1f}x the bare wire work's {baseline:.2f} s for the same rows "
        f"(over {_WIRE_MULTIPLE}x): reads {reads}, phases {phases}"
    )
