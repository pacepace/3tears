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
- the pass stages and applies the load within :data:`_SECONDS_PER_1K_ROWS` a 1,000 rows, every row of it as L3 holds
  it.

What the second bounds is the pass's cost, not the wall clock it took: the CPU its processes spent (this one and the
copy's workers, :func:`~threetears.core.testing.calibrate.tree_cpu_seconds`), plus the log's round trips it waited on,
counted (:data:`_ROUND_TRIP` each). The pass is CPU-bound in the copy's workers (2026-12-02, a 24-CPU Linux host at
load ~12: 23.7-27.8 s of CPU over 24.0-27.5 s of wall, under 1 s of it this process's), so on a quiet host the two read
alike; on a busy one the wall clock adds the time the workers waited for a core, the host's load and no cost of the
code. A CPU second, and a counted round trip, cost the same on a busy host as on a quiet one, so nothing here asks
whether the host was quiet (no idle-loop window to distrust, never "could not measure").
"""

from __future__ import annotations

import asyncio
import logging
import resource
from collections.abc import Callable, Iterator, Sequence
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
from threetears.core.testing.host_factor import HostFactor, limit_for  # noqa: E402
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

#: the wire's speed on the reference host: a pass may cost this a 1,000 rows of its change, staging and applying (about
#: 12 s at 175,000), in its processes' CPU and the log's round trips it waits on. On another host the bound is this times the host's measured factor
#: (``threetears.core.testing.host_factor``, the probe the loop-stall guard scales by, capped as it is): the same pass
#: took 8.0 s on markpace-mbp, 12.95 s on a GitHub-hosted runner and 19.26 s on brooks-nas (2026-11-30), so a bound in
#: bare seconds measured the runner, not the code (Pace, 2026-11-30)
_SECONDS_PER_1K_ROWS = 0.07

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


def _load_of(at: int, rows: int) -> Any:
    """one scope's rows of the load: every column set."""
    geo = pa.array(range(rows), pa.int64())
    return pa.table(
        {
            "state": pa.array([_scope(at)] * rows, pa.string()),
            "geo_id": geo,
            "votes": pa.array(range(1_000, 1_000 + rows), pa.int64()),
            "candidate": pa.array([f"candidate {g % 9}" for g in range(rows)], pa.string()),
            "party": pa.array(["IND"] * rows, pa.string()),
            "note": pa.array(["second"] * rows, pa.string()),
            "date_created": pa.repeat(pa.scalar(_LATER, _TYPES["date_created"]), rows),
        }
    )


def _loaded(volume: Path, l3: _L3, log: _Log, lock: _Scopes, scopes: int, rows: int) -> None:
    """the load as its writer commits it: a file and an epoch a scope, L3 holding its rows. Blocking (the test's own
    setup, on a thread)."""
    for at in range(scopes):
        put = _load_of(at, rows)
        delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
        delta.arrow(put, list(_NAMES))
        name = write_delta_file(volume, delta, f"load-{at}")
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


async def _pass(volume: Path) -> tuple[float, float, dict[str, int], list[dict[str, float]], bool]:
    """one pass over the load: the CPU its processes spent (:func:`tree_cpu_seconds`) and its wall seconds, the
    pass's reads of the log, its phases, and whether the copy then holds L3's rows."""
    l3, log, lock, shared, follower = await _world(_NIGHT_SCOPES, _NIGHT_ROWS)
    try:
        await asyncio.to_thread(_loaded, volume, l3, log, lock, _LOAD_SCOPES, _LOAD_ROWS)
        log.round_trip = _ROUND_TRIP
        log.reads = dict.fromkeys(log.reads, 0)
        lines = _PassLines()
        logger = logging.getLogger("threetears.core.collections.copy_follower")
        logger.addHandler(lines)
        level = logger.level
        logger.setLevel(logging.INFO)
        loop = asyncio.get_running_loop()
        try:
            began, spent = loop.time(), tree_cpu_seconds()
            assert await follower.catch_up()
            spent, wall = tree_cpu_seconds() - spent, loop.time() - began
        finally:
            logger.removeHandler(lines)
            logger.setLevel(level)
        reads = dict(log.reads)
        same = await asyncio.to_thread(lambda: shared.rows(_TABLE, _NAMES) == _rows_as_copy(l3.held()))
        return spent, wall, reads, lines.seconds, same
    finally:
        await shared.close()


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


# bounds its cost on the host's factor, sampled beside it: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_pass_stages_and_applies_a_load_of_many_epochs_at_wire_speed(
    _volume: Path, record_property: Callable[[str, object], None]
) -> None:
    """Flips if one pass of a 175,000-row load over 560 scopes, an epoch and a file each, costs past 0.07 s a 1,000
    rows staging and applying (12.3 s on the reference host, scaled by the host's factor), in its processes' CPU and
    the log's round trips it waits on: its change records read one an epoch, a round trip each, cost 22 s of waits
    alone at the 40 ms a read the replay ran under."""
    spent, wall, reads, lines, same = await _pass(_volume)
    waited = sum(reads.values()) * _ROUND_TRIP
    cost = spent + waited
    record_property("pass_seconds", round(cost, 3))
    print(
        f"pass {cost:.2f} s ({spent:.2f} s of CPU, {waited:.2f} s of round trips; {wall:.2f} s wall), reads {reads}, phases {lines}"
    )
    assert same, "the copy does not hold L3's rows after the pass"
    host = HostFactor()
    host.sample_if_due()
    limit = limit_for(_SECONDS_PER_1K_ROWS * _LOADED / 1_000, host.reading())
    record_property("pass_limit_seconds", round(limit.seconds, 3))
    assert cost <= limit.seconds, (
        f"the pass cost {cost:.2f} s for {_LOADED} rows, {spent:.2f} s of its processes' CPU and {waited:.2f} s of "
        f"round trips to the log ({wall:.2f} s wall; past {_SECONDS_PER_1K_ROWS} s a 1,000 on the reference host; "
        f"the limit is {limit.told()}): reads {reads}, phases {lines}"
    )
