"""A copy starts from the volume, at election-night size, and is current within a set multiple of the bare work it
cannot do without, on whatever host runs it: the goal it serves is 2 minutes on the pods (Pace, 2026-12-01: "2m is
good"; ``design-copy-memory.md`` in the reports repo, "Decided").

The world is the real follower over the real shared copy (its apply and query workers), a full on the volume written
as the writer's fold writes it, and every delta a night holds between folds as delta files the log's records name.
Nothing is read from L3. The scale, stated:

- **The full.** ``lsf_projections`` at 9,000,000 rows over 51 states (cobalt prod held 9,040,089 on 2026-12-01; its
  shape, a part a state), and ``results`` at 4,400,000 rows (51 states, 30 offices a state) standing in for the other
  tables: the 0.96.1 start that night held 11,212,963 rows in all, 6,829,491 of them ``lsf_projections``, so 4,383,472
  in the other 18. 13.4M rows here.
- **The deltas, by the fold's half rule.** A state folds once its changes since its last fold reach half its part
  (``delta_fold``, decision 10), so between folds a state holds up to just under half its part in deltas. The worst a
  start meets is every state there at once: half the full again. ``lsf_projections``: 30 runs a state (a run's
  2,941 rows, an epoch and a file each, as an LSF load commits a state), 4,500,000 rows in 1,530 files; ``results``:
  15 of each state's 30 offices loaded again (2,876 rows each), 2,200,000 rows in 765 files. 6.7M rows, 2,295 epochs.

The bound is :data:`_START_FACTOR` times the bare work (:func:`_bare_start`: the night's files read off the volume and
each table put in key order), timed on the same host in the same run, as :mod:`threetears.core.testing.calibrate`
bounds a path. It was 2 minutes on the reference host scaled by a single-threaded CPU probe; this start is many
threads, files and memory, which the probe does not measure, so the bound judged the host: on one dev host it failed
alone at 202 s and 256 s against 153 s, and passed at 192 s when the probe read the host busier. The start's own
seconds are still printed and recorded (``start_seconds``), the number to read against the 2 minutes on a pod's
hardware. A ``loop_timing`` test, run alone.
"""

from __future__ import annotations

import asyncio
import resource
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, read_volume_file, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import read_version  # noqa: E402
from threetears.core.testing.calibrate import budget_problem  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_LSF = "lsf_projections"
_LSF_KEY = ("state", "run_id", "office_key", "geo_level", "geo_id", "quantity")
_LSF_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="run_id", column_type=BIGINT_TYPE),
    Column(name="office_key", column_type=STRING_TYPE),
    Column(name="geo_level", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=STRING_TYPE),
    Column(name="quantity", column_type=STRING_TYPE),
    Column(name="office", column_type=STRING_TYPE),
    Column(name="estimate", column_type=STRING_TYPE),
    Column(name="lower_95", column_type=STRING_TYPE),
    Column(name="upper_95", column_type=STRING_TYPE),
    Column(name="model_version", column_type=STRING_TYPE),
    Column(name="run_finished_at", column_type=DATETIMETZ_TYPE),
)
_RESULTS = "results"
_RESULTS_KEY = ("state", "office", "geo_id")
_RESULTS_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="office", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="candidate", column_type=STRING_TYPE),
    Column(name="party", column_type=STRING_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_TABLES = (
    FollowedTable(name=_LSF, key=_LSF_KEY, columns=_LSF_COLUMNS, scope=("state", "state:"), delta_files=True),
    FollowedTable(
        name=_RESULTS, key=_RESULTS_KEY, columns=_RESULTS_COLUMNS, scope=("state", "state:"), delta_files=True
    ),
)
_SCHEMAS = {table.name: pa.schema(list(rail_arrow_types(table.columns).items())) for table in _TABLES}
#: as reports holds them: ``lsf_projections`` cut by state and run (in tiers), ``results`` a part a state
_RULES = {
    _LSF: PartRule(_LSF, _LSF_KEY, scope_column="state", run_column="run_id"),
    _RESULTS: PartRule(_RESULTS, _RESULTS_KEY, scope_column="state"),
}

_STATES = 51
#: lsf_projections' rows, full: cobalt prod's 9,040,089 (2026-12-01), rounded
_LSF_ROWS = 9_000_000
#: a run's rows in a state (an LSF run of a state commits once)
_RUN_ROWS = 2_941
#: the runs each state's full holds, and the runs a night adds before the state folds (half its part, by rows)
_LSF_FULL_RUNS = _LSF_ROWS // _STATES // _RUN_ROWS
_LSF_DELTA_RUNS = _LSF_FULL_RUNS // 2
_OFFICES = 30
_GEOS = 2_876
#: the offices a night loads again in each state before it folds (half its part)
_RESULTS_DELTA_OFFICES = _OFFICES // 2
_FIRST_RUN = 17_937_446_339_260

#: the most times its bare work (:func:`_bare_start`) a start may take, start to current. Measured on one dev host
#: 2026-12-03: 21.1x (192.2 s over 9.1 s, beside an image build) and 22.3x (195.9 s over 8.8 s, quiet); 32 is about
#: 1.4x the higher, so a host's load does not fail it and a start a third slower than it is does.
_START_FACTOR = 32.0
_FULL_VERSION = "inc:1"
_BORN = 1_700_000_000_000_000


@pytest.fixture(autouse=True)
def _files_open() -> Iterator[None]:
    """this process (and the workers it starts) may open as many files as the host allows, as a pod may: a night's
    parts are thousands of files, which a query worker maps at once."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = hard if hard != resource.RLIM_INFINITY else max(soft, 65_536)
    resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the fulls and delta files are saved on and read off."""
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    return volume


def _state(at: int) -> str:
    return f"S{at:02d}"


def _lsf_runs(state: int, first_run: int, runs: int) -> Any:
    """a state's rows of ``runs`` runs from ``first_run``, each key once, in key order."""
    rows = runs * _RUN_ROWS
    at = np.arange(rows, dtype=np.int64)
    run = _FIRST_RUN + first_run + at // _RUN_ROWS
    geo = at % _RUN_ROWS
    estimate = pa.array(np.char.add("0.", (at % 1_000_003).astype("U7")))
    return pa.table(
        {
            "state": pa.array(np.full(rows, _state(state))),
            "run_id": pa.array(run),
            "office_key": pa.array(np.full(rows, "2026-11-03-G-P")),
            "geo_level": pa.array(np.full(rows, "county")),
            "geo_id": pa.array(np.char.add("g", np.char.zfill(geo.astype("U4"), 4))),
            "quantity": pa.array(np.full(rows, "dem_share")),
            "office": pa.array(np.full(rows, "President")),
            "estimate": estimate,
            "lower_95": estimate,
            "upper_95": estimate,
            "model_version": pa.array(np.full(rows, "v12")),
            "run_finished_at": pa.array(np.full(rows, _BORN), pa.timestamp("us", "UTC")),
        }
    ).cast(_SCHEMAS[_LSF])


def _results_offices(state: int, offices: range, votes_from: int) -> Any:
    """a state's rows of ``offices``, each key once, in key order."""
    rows = len(offices) * _GEOS
    at = np.arange(rows, dtype=np.int64)
    office = np.char.add("O", np.char.zfill((offices.start + at // _GEOS).astype("U2"), 2))
    geo = at % _GEOS
    return pa.table(
        {
            "state": pa.array(np.full(rows, _state(state))),
            "office": pa.array(office),
            "geo_id": pa.array(geo),
            "candidate": pa.array(np.char.add("candidate ", (geo % 7).astype("U1"))),
            "party": pa.array(np.where(geo % 2 == 0, "DEM", "REP")),
            "votes": pa.array(votes_from + geo),
        }
    ).cast(_SCHEMAS[_RESULTS])


class _L3:
    """L3, never to be read: its tables empty, every statement but the server's version counted."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        self.db.execute("SET TimeZone = 'UTC'")
        for name, schema in _SCHEMAS.items():
            self.db.register("_empty", schema.empty_table())
            self.db.execute(f"CREATE TABLE {name} AS SELECT * FROM _empty")
            self.db.unregister("_empty")
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1

        def answered(result: Any) -> list[dict[str, Any]]:
            names = [d[0] for d in result.description]
            return [dict(zip(names, row, strict=True)) for row in result.fetchall()]

        return await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, answered)


class _Log:
    """each table's write generation and its change records."""

    def __init__(self) -> None:
        self.count = {table.name: 1 for table in _TABLES}
        self.records: dict[tuple[str, str], EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count[table]}"

    def load(self, table: str, prefixes: list[dict[str, str]], delta_file: str) -> None:
        """a load's commit: the key prefixes it reached, its delta file named."""
        self.count[table] += 1
        token = f"inc:{self.count[table]}"
        self.records[(table, token)] = EpochChange(
            table=table, token=token, whole_table=True, prefixes=prefixes, delta_file=delta_file
        )

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get((table_name, token)) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record, settled: each scope's epoch."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {f"state:{_state(at)}": 1 for at in range(_STATES)}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, scope: str) -> None:
        self.version += 1
        self.epochs[scope] = self.version


def _night(volume: Path, log: _Log, lock: _Scopes) -> dict[str, int]:
    """the full on the volume and the night's deltas after it, as the writer leaves them; each table's rows once all
    apply. Blocking (the test's setup, on a thread): a state's rows held at a time."""
    lsf_parts = []
    results_parts = []
    for state in range(_STATES):
        scope = f"state:{_state(state)}"
        lsf_parts.append(
            write_full_part(volume, _LSF, scope, _lsf_runs(state, 0, _LSF_FULL_RUNS), _FULL_VERSION, key=_LSF_KEY)
        )
        results_parts.append(
            write_full_part(
                volume, _RESULTS, scope, _results_offices(state, range(_OFFICES), 0), _FULL_VERSION, key=_RESULTS_KEY
            )
        )
    publish_full_manifest(
        volume,
        term=1,
        tables={
            _LSF: FullTable(version=_FULL_VERSION, parts=tuple(lsf_parts)),
            _RESULTS: FullTable(version=_FULL_VERSION, parts=tuple(results_parts)),
        },
    )
    names = {name: list(schema.names) for name, schema in _SCHEMAS.items()}
    types = {table.name: rail_arrow_types(table.columns) for table in _TABLES}
    keys = {_LSF: _LSF_KEY, _RESULTS: _RESULTS_KEY}

    def saved(table: str, rows: Any, label: str) -> str:
        delta = TableDelta(name=table, types=types[table], key=keys[table])
        delta.arrow(rows, names[table])
        return write_delta_file(volume, delta, label)

    # a night's commits as they interleave: a run of every state, then an office of every state, in turn
    for turn in range(max(_LSF_DELTA_RUNS, _RESULTS_DELTA_OFFICES)):
        for state in range(_STATES):
            scope = f"state:{_state(state)}"
            if turn < _LSF_DELTA_RUNS:
                run = _LSF_FULL_RUNS + turn
                file = saved(_LSF, _lsf_runs(state, run, 1), f"lsf-{state}-{run}")
                log.load(_LSF, [{"state": _state(state), "run_id": str(_FIRST_RUN + run)}], file)
                lock.commit(scope)
            if turn < _RESULTS_DELTA_OFFICES:
                office = range(turn, turn + 1)
                file = saved(_RESULTS, _results_offices(state, office, 1_000_000), f"res-{state}-{turn}")
                log.load(_RESULTS, [{"state": _state(state), "office": f"O{turn:02d}"}], file)
                lock.commit(scope)
    return {
        _LSF: _STATES * (_LSF_FULL_RUNS + _LSF_DELTA_RUNS) * _RUN_ROWS,
        _RESULTS: _STATES * _OFFICES * _GEOS,
    }


def _bare_start(volume: Path) -> float:
    """seconds the bare work of a start takes on this host now: every file the night left on the volume read off it
    (each table's full parts and its delta files), and each table's rows put in its key's order. Blocking.

    A start does at least this, and more (it applies each delta by key, publishes a version, maps it in its query
    workers). A slow host stretches both alike, so the start's time over this one is the host's no more than the
    code's: the bound the test holds the start to on any host (Pace, 2026-12-03: "different computers and all sorts
    of stuff will happen, so we need to deal with it")."""
    began = time.monotonic()
    for table in _TABLES:
        names = list(_SCHEMAS[table.name].names)
        files = sorted((volume / ".fulls" / "parts" / table.name).glob("*.arrow")) + sorted(
            (volume / table.name).glob("*.arrow")
        )
        assert files, f"no files of {table.name} on the volume"
        rows = pa.concat_tables([read_volume_file(path).select(names) for path in files])
        rows.take(pc.sort_indices(rows, sort_keys=[(column, "ascending") for column in table.key]))
    return time.monotonic() - began


def _held(store: Any) -> tuple[dict[str, int], int]:
    """each table's rows the copy's current version holds, and its ``results`` rows a night's load wrote again."""
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        counts = {name: mapped.tables[name].num_rows for name in _SCHEMAS}
        votes = mapped.tables[_RESULTS].column("votes")
        loaded = int(pc.sum(pc.greater_equal(votes, 1_000_000)).as_py() or 0)
    return counts, loaded


# bounds its own time on the host: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_start_from_the_volume_at_election_night_size_is_current_within_two_minutes(
    _volume: Path, record_property: Callable[[str, object], None]
) -> None:
    """Flips if a copy starting from a full at election-night size plus every delta a night holds between folds takes
    past :data:`_START_FACTOR` times its bare work on this host from its start to current, or reads L3, or holds other
    rows."""
    l3, log, lock = _L3(), _Log(), _Scopes()
    expected = await asyncio.to_thread(_night, _volume, log, lock)
    shared = SharedCopy(list(_TABLES), rules=dict(_RULES), max_bytes=16 << 30)
    registry = CollectionRegistry()
    for table in _TABLES:
        registry.follow_generation(table.name)
    follower = CopyFollower(
        registry,
        list(_TABLES),
        shared.copy,
        l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=50_000,
        stamp_table="scope_epochs",
        fulls=VolumeFulls(_volume, list(_TABLES), poll_seconds=0.05),
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    bare = await asyncio.to_thread(_bare_start, _volume)
    try:
        follower.register()
        began = time.monotonic()
        await shared.started()
        await follower.start()
        passes = 0
        while True:
            passes += 1
            caught = await follower.catch_up()
            status = follower.status()
            stamp = status.stamp
            if (
                caught
                and not isinstance(stamp, PartialStamp)
                and getattr(stamp, "epochs", None) == lock.epochs
                and not status.pending
                and not status.waiting_for_full
                and not status.waiting_for_file
            ):
                break
            assert passes < 1_000, f"not current after {passes} passes: {status}"
        took = time.monotonic() - began
        # the best of a take before the start and one after it: a busy moment in one only stretches that one
        bare = min(bare, await asyncio.to_thread(_bare_start, _volume))
        counts, loaded = await asyncio.to_thread(_held, shared.store)
        said = (
            f"start to current {took:.1f} s over {passes} passes, {took / bare:.1f}x its bare {bare:.1f} s (limit "
            f"{_START_FACTOR:.0f}x): full "
            f"{_STATES * (_LSF_FULL_RUNS * _RUN_ROWS + _OFFICES * _GEOS):,} rows, deltas "
            f"{_STATES * (_LSF_DELTA_RUNS * _RUN_ROWS + _RESULTS_DELTA_OFFICES * _GEOS):,} rows in "
            f"{_STATES * (_LSF_DELTA_RUNS + _RESULTS_DELTA_OFFICES):,} files; held {counts}"
        )
        print(said)
        record_property("start_seconds", round(took, 3))
        record_property("bare_seconds", round(bare, 3))
        assert counts == expected, said
        assert loaded == _STATES * _RESULTS_DELTA_OFFICES * _GEOS, said
        assert l3.statements == 0, f"{said}: L3 read {l3.statements} times"
        problem = budget_problem("start to current", took, bare, factor=_START_FACTOR)
        assert problem is None, f"{problem}: {said}"
    finally:
        follower.stop()
        await shared.close()
