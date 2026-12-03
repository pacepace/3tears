"""A copy's start from the volume at cobalt prod's shape (2026-12-03), timed phase by phase on this host: the start
learned on a laptop, not by a 13-minute prod roll.

The shape (the reports tool pod's full that night): 46 states; ``lsf_projections`` 80 runs a state (3,680 runs),
3,070 rows a run, 11,297,600 rows, six offices a state whose newest run each holds its geos' newest rows (846,720 rows
in runs holding a newest row; prod about 920,000); the other per-run tables at prod's rows, every run of them holding
newest rows (as prod's first whole step held each whole): ``lsf_feed_county`` 365,000, ``lsf_feed_why`` 165,000,
``lsf_feed_why_sources`` 260,000, ``lsf_county_projections`` 260,000, ``lsf_feed_county_targets`` 109,000,
``lsf_feed_race`` 598; and six tables with no run column (their prod sizes are not in the logs: one of 1,000,000 rows,
five of 20,000, a guess). Nothing is committed after the full, and nothing is read from L3.

**Derive cost is not included.** Reports' settle hooks live in reports; the copy here runs
``copy_hooks.CountedTableRows`` over ``lsf_feed_race`` alone (a file append and a group-by of 598 rows a run), so the
apply job's hook path is exercised and its own cost is near nothing. Prod's derive (about 4 s of hooks and about 60 s
of derived pages a whole step on 2026-12-03) is on top of these numbers wherever a step derives.

Printed: one line a phase (seconds, rows), then the time to ready as reports reads it (a stamp, and no whole settle
due: ``followed_copy.is_ready``) and the time until every older run is back filled. It asserts only that every row is
held at the end: a measure, not a bound. ``loop_timing``: never in the default unit run; run alone on a quiet host,
e.g. ``TESTAMENT=off TESTAMENT_OFF_REASON="prod-shape start, on this laptop" ./scripts/test.sh core
packages/core/tests/unit/collections/test_copy_start_prod_shape.py -m loop_timing -s``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import resource
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from packages.core.tests.copy_start_world_support import LSF_COLUMNS, LSF_KEY  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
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
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

#: ``tenth`` (the default: a tenth of prod's rows, the per-run tables' runs a tenth) or ``full`` (prod's rows)
_SCALE = os.environ.get("THREETEARS_PROD_SHAPE_SCALE", "tenth")
_TENTH = _SCALE != "full"
_STATES = 46
_SCOPE = ("state", "state:")
_VERSION = "inc:1"
#: a run's time after the one before it; the first run's time
_RUN_MICROS = 60_000_000
_BORN = 1_700_000_000_000_000

_LSF = "lsf_projections"
_LSF_RUNS = 8 if _TENTH else 80
_LSF_RUN_ROWS = 3_070
_LSF_OFFICES = 6

#: the other per-run tables: (name, runs a state, rows a run); every run's items its own, so every run holds newest rows
_FEED_RUNS = 8 if _TENTH else 80
_FEEDS = (
    ("lsf_feed_county", _FEED_RUNS, 99),
    ("lsf_feed_why", _FEED_RUNS, 45),
    ("lsf_feed_why_sources", _FEED_RUNS, 71),
    ("lsf_county_projections", _FEED_RUNS, 71),
    ("lsf_feed_county_targets", _FEED_RUNS, 30),
    ("lsf_feed_race", 1, 13),
)
#: the tables with no run column: (name, rows a state)
_PLAIN_SCALE = 10 if _TENTH else 1
_PLAIN = (
    ("result_snapshots_by_id", 21_740 // _PLAIN_SCALE),
    *((f"plain_{at}", 435 // _PLAIN_SCALE) for at in range(1, 6)),
)
#: the guard's bounds (the owner's, 2026-12-03, after a local prod-size run took down the laptop): the run aborts when
#: this process and every child together pass 8 GiB resident, and refuses to start with under 12 GiB free
_GUARD_BYTES = 8 << 30
_FREE_BYTES = 12 << 30
#: where free memory is read (:func:`_free_bytes`): macOS's tools by absolute path, else Linux's meminfo
_MEMORY_PRESSURE = Path("/usr/bin/memory_pressure")
_SYSCTL = Path("/usr/sbin/sysctl")
_MEMINFO = Path("/proc/meminfo")
#: the most rows one generated piece holds: a part a state of each table, never a whole table in memory
_PIECE_ROWS = 250_000

_FEED_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="run_id", column_type=BIGINT_TYPE),
    Column(name="item", column_type=BIGINT_TYPE),
    Column(name="data_time", column_type=DATETIMETZ_TYPE),
    Column(name="note", column_type=STRING_TYPE),
)
_PLAIN_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="id", column_type=BIGINT_TYPE),
    Column(name="value", column_type=STRING_TYPE),
)

_TABLES = (
    *(
        FollowedTable(name=name, key=("state", "id"), columns=_PLAIN_COLUMNS, scope=_SCOPE, delta_files=True)
        for name, _rows in _PLAIN
    ),
    FollowedTable(
        name=_LSF,
        key=LSF_KEY,
        columns=LSF_COLUMNS,
        scope=_SCOPE,
        delta_files=True,
        runs=("run_id", "run_finished_at"),
    ),
    *(
        FollowedTable(
            name=name,
            key=("state", "run_id", "item"),
            columns=_FEED_COLUMNS,
            scope=_SCOPE,
            delta_files=True,
            runs=("run_id", "data_time"),
        )
        for name, _runs, _rows in _FEEDS
    ),
)
_PER_RUN = frozenset(table.name for table in _TABLES if table.runs is not None)
_SCHEMAS = {table.name: pa.schema(list(rail_arrow_types(table.columns).items())) for table in _TABLES}
_RULES = {
    table.name: PartRule(table.name, table.key, scope_column="state", run_column="run_id")
    if table.runs is not None
    else PartRule(table.name, table.key, scope_column="state")
    for table in _TABLES
}


def _state(at: int) -> str:
    return f"S{at:02d}"


def _strings(values: Any, prefix: str, width: int) -> Any:
    """``prefix`` + each value zero-padded to ``width``: Arrow kernels, never a Python object a row."""
    padded = pc.utf8_lpad(pc.cast(pa.array(values), pa.string()), width=width, padding="0")
    return pc.binary_join_element_wise(prefix, padded, "")


def _lsf_rows(state: int) -> Any:
    """a state's ``lsf_projections``: run ``r`` is office ``r % 6``'s, over that office's geos, in key order."""
    rows = _LSF_RUNS * _LSF_RUN_ROWS
    at = np.arange(rows, dtype=np.int64)
    run = at // _LSF_RUN_ROWS
    office = run % _LSF_OFFICES
    geo = office * _LSF_RUN_ROWS + at % _LSF_RUN_ROWS
    estimate = pc.cast(pa.array(at % 1_000_003), pa.string())
    return pa.table(
        {
            "state": pa.array(np.full(rows, _state(state))),
            "run_id": pa.array(1_000_000 + run),
            "office_key": _strings(office, "2026-11-03-G-", 2),
            "geo_level": pa.array(np.full(rows, "county")),
            "geo_id": _strings(geo, "g", 6),
            "quantity": pa.array(np.full(rows, "dem_share")),
            "office": pa.array(np.full(rows, "President")),
            "estimate": estimate,
            "lower_95": estimate,
            "upper_95": estimate,
            "model_version": pa.array(np.full(rows, "v12")),
            "run_finished_at": pa.array(_BORN + run * _RUN_MICROS, pa.timestamp("us", "UTC")),
        }
    ).cast(_SCHEMAS[_LSF])


def _feed_rows(name: str, runs: int, per_run: int, state: int) -> Any:
    rows = runs * per_run
    at = np.arange(rows, dtype=np.int64)
    run = at // per_run
    return pa.table(
        {
            "state": pa.array(np.full(rows, _state(state))),
            "run_id": pa.array(1_000_000 + run),
            "item": pa.array(at),
            "data_time": pa.array(_BORN + run * _RUN_MICROS, pa.timestamp("us", "UTC")),
            "note": pc.cast(pa.array(at * 7), pa.string()),
        }
    ).cast(_SCHEMAS[name])


def _plain_rows(name: str, per_state: int, state: int) -> Any:
    at = np.arange(per_state, dtype=np.int64)
    return pa.table(
        {"state": pa.array(np.full(per_state, _state(state))), "id": pa.array(at), "value": _strings(at, "v", 8)}
    ).cast(_SCHEMAS[name])


def _full(volume: Path) -> dict[str, int]:
    """the full at prod's shape, a part a state of each table; blocking (the test's setup). Each table's rows."""
    makers: dict[str, Callable[[int], Any]] = {
        _LSF: _lsf_rows,
        **{name: partial(_feed_rows, name, runs, per) for name, runs, per in _FEEDS},
        **{name: partial(_plain_rows, name, per) for name, per in _PLAIN},
    }
    tables = {}
    counts = {}
    for table in _TABLES:
        parts = []
        count = 0
        for state in range(_STATES):
            rows = makers[table.name](state)
            assert rows.num_rows <= _PIECE_ROWS, f"{table.name}: a piece of {rows.num_rows} rows"
            count += rows.num_rows
            parts.append(write_full_part(volume, table.name, f"state:{_state(state)}", rows, _VERSION, key=table.key))
            del rows  # written: the next piece is made alone
        tables[table.name] = FullTable(version=_VERSION, parts=tuple(parts))
        counts[table.name] = count
    publish_full_manifest(volume, term=1, tables=tables)
    return counts


class _L3:
    """L3, never read: every statement counted."""

    def __init__(self) -> None:
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return []


class _Log:
    """the tables' write generation: nothing committed after the full."""

    async def current(self, table: str) -> str:
        return _VERSION

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(None for _ in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    def __init__(self) -> None:
        self.epochs = {f"state:{_state(state)}": 1 for state in range(_STATES)}

    async def settled(self) -> Any:
        return SimpleNamespace(version=1, epochs=dict(self.epochs), pending=frozenset())


class _Phases:
    """each phase's seconds and count, summed: one entry a phase name, test-local."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}
        self.count: dict[str, int] = {}
        #: the phase running now, for the memory guard's abort line (a str replaced whole)
        self.now = "setup"

    def add(self, phase: str, seconds: float) -> None:
        self.seconds[phase] = self.seconds.get(phase, 0.0) + seconds
        self.count[phase] = self.count.get(phase, 0) + 1

    def timed(self, phase: str, call: Any) -> Any:
        async def timed(*args: Any, **kwargs: Any) -> Any:
            began, was = time.monotonic(), self.now
            self.now = phase
            try:
                return await call(*args, **kwargs)
            finally:
                self.now = was
                self.add(phase, time.monotonic() - began)

        return timed


class _Rows(logging.Handler):
    """each step's rows (a ``segment_rows`` line): newest-first steps say ``whole``, back fill steps ``bound``."""

    def __init__(self) -> None:
        super().__init__()
        self.newest = 0
        self.back_fill = 0
        #: back fill steps said, and the rows the last one said were left (None before any)
        self.steps = 0
        self.left: int | None = None

    def emit(self, record: logging.LogRecord) -> None:
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict) and "segment_rows" in extra:
            if "whole" in extra:
                self.newest += int(extra["segment_rows"])
            else:
                self.back_fill += int(extra["segment_rows"])
                self.steps += 1
                self.left = int(extra["left"])


def _free_bytes() -> tuple[int, str]:
    """the machine's free memory and where it was read: on macOS ``memory_pressure``'s free percentage of
    ``hw.memsize``, on Linux ``MemAvailable`` of ``/proc/meminfo``. Each tool by its absolute path: a test runner's
    PATH need not hold ``/usr/bin`` or ``/usr/sbin`` (the pool's Mac worker's did not, 2026-12-03). A machine with
    neither fails the test, saying what to fix: the guard is never skipped."""
    if _MEMORY_PRESSURE.is_file() and _SYSCTL.is_file():
        said = subprocess.run([_MEMORY_PRESSURE], capture_output=True, text=True, check=True).stdout  # noqa: S603
        line = next(line for line in said.splitlines() if "free percentage" in line)
        percent = int(line.rsplit(":", 1)[1].strip().rstrip("%"))
        total = int(subprocess.run([_SYSCTL, "-n", "hw.memsize"], capture_output=True, text=True, check=True).stdout)  # noqa: S603
        return total * percent // 100, os.fspath(_MEMORY_PRESSURE)
    if _MEMINFO.is_file():
        for line in _MEMINFO.read_text().splitlines():
            name, _, value = line.partition(":")
            if name == "MemAvailable":
                kib, unit = value.split()
                assert unit == "kB", f"{_MEMINFO}'s MemAvailable is in {unit!r}, not kB"
                return int(kib) * 1024, f"{_MEMINFO} MemAvailable"
        pytest.fail(f"refused: {_MEMINFO} has no MemAvailable line (Linux 3.14+ has it); run on a newer kernel")
    pytest.fail(
        f"refused: free memory unreadable here: neither {_MEMORY_PRESSURE} with {_SYSCTL} (macOS) nor {_MEMINFO} "
        "(Linux) is on this machine; run it on a macOS or Linux host that has them"
    )


def _tree_rss() -> tuple[int, list[int]]:
    """this process's resident bytes and every descendant's (the copy's workers included), and the descendants."""
    listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss="], capture_output=True, text=True, check=True).stdout  # noqa: S607
    children: dict[int, list[int]] = {}  # function-local: a process a pid
    rss: dict[int, int] = {}
    for line in listed.splitlines():
        pid, ppid, kib = (int(field) for field in line.split())
        children.setdefault(ppid, []).append(pid)
        rss[pid] = kib * 1024
    mine = [os.getpid()]
    at = 0
    while at < len(mine):
        mine.extend(children.get(mine[at], ()))
        at += 1
    return sum(rss.get(pid, 0) for pid in mine), mine[1:]


class _MemoryGuard:
    """samples this process's and its descendants' resident memory every half second, on a thread; past
    :data:`_GUARD_BYTES` it kills every descendant, removes ``remove``, and ends the process (the run aborted)."""

    def __init__(self, phases: _Phases, remove: list[Path]) -> None:
        self.phases = phases
        self.remove = remove
        self.peak = 0
        self.peak_phase = "setup"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="memory guard", daemon=True)

    def __enter__(self) -> _MemoryGuard:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()

    def _watch(self) -> None:
        while not self._stop.wait(0.5):
            total, descendants = _tree_rss()
            if total > self.peak:
                self.peak, self.peak_phase = total, self.phases.now
            if total <= _GUARD_BYTES:
                continue
            for pid in reversed(descendants):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:  # NOSILENT: gone already
                    pass
            for path in self.remove:
                shutil.rmtree(path, ignore_errors=True)
            os.write(
                2,
                f"\nMEMORY GUARD: {total / (1 << 30):.2f} GiB resident (bound {_GUARD_BYTES >> 30} GiB) in phase "
                f"{self.phases.now!r}; children killed, temp removed, run aborted\n".encode(),
            )
            os._exit(3)


@pytest.fixture(autouse=True)
def _files_open() -> Iterator[None]:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = hard if hard != resource.RLIM_INFINITY else max(soft, 65_536)
    resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _held(store: Any) -> dict[str, int]:
    """each table's rows the copy's current version holds (its row counts; no column read)."""
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        return {table.name: mapped.tables[table.name].num_rows for table in _TABLES}


@pytest.mark.loop_timing
async def test_a_start_at_prods_shape_timed_phase_by_phase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Measures (never bounds) a start from the volume at cobalt prod's shape of 2026-12-03, phase by phase, through
    to ready and to every older run back filled; flips only if a row is missing at the end or L3 is read."""
    free, source = _free_bytes()
    if free < _FREE_BYTES:
        pytest.fail(f"refused: {free / (1 << 30):.1f} GiB free, under {_FREE_BYTES >> 30} GiB ({source})")
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    phases = _Phases()
    remove = [tmp_path]
    shared: SharedCopy | None = None
    follower: CopyFollower | None = None
    loggers = [logging.getLogger(copy_follower.__name__), logging.getLogger(VolumeFulls.__module__)]
    levels = [logger.level for logger in loggers]
    rows = _Rows()
    try:
        with _MemoryGuard(phases, remove) as guard:
            phases.now = "building the full"
            built = time.monotonic()
            expected = await asyncio.to_thread(_full, volume)
            built = time.monotonic() - built
            shared = SharedCopy(
                list(_TABLES),
                rules=dict(_RULES),
                max_bytes=16 << 30,
                derived={
                    copy_hooks.TABLE_ROWS: (
                        copy_hooks.TABLE_ROWS_SCHEMA,
                        PartRule(copy_hooks.TABLE_ROWS, ("state",)),
                    )
                },
                hooks=copy_hooks.CountedTableRows(path=str(tmp_path / "hooks-said"), sources=("lsf_feed_race",)),
                preload=(copy_hooks.__name__,),
            )
            # the store's files: what holds the copy's bytes
            remove.append(Path(shared.store.root))
            l3, log, lock = _L3(), _Log(), _Scopes()
            registry = CollectionRegistry()
            for table in _TABLES:
                registry.follow_generation(table.name)
            fulls = VolumeFulls(volume, list(_TABLES), poll_seconds=0.05)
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
                fulls=fulls,
                drift_workers=COPY_WORKERS,
                queries=shared.queries,
            )
            # each phase timed at the front doors the follower is handed: its backend (shared.copy) and its fulls.
            # A start applies the full a table at a time, each one change of one table (apply_staged); a pass during
            # the back fill is one back fill step (it says so in a ``segment_rows`` line, below); a whole settle is
            # the backend's settle_whole
            apply_staged = shared.copy.apply_staged
            starting = False

            async def applied(changes: Any, **kwargs: Any) -> Any:
                if not starting or len(changes) != 1:
                    return await apply_staged(changes, **kwargs)
                phase = "newest-first applies" if changes[0].table in _PER_RUN else "non-run tables"
                return await phases.timed(phase, apply_staged)(changes, **kwargs)

            monkeypatch.setattr(shared.copy, "apply_staged", applied)
            monkeypatch.setattr(fulls, "start_plan", phases.timed("start plans", fulls.start_plan))
            monkeypatch.setattr(shared.copy, "settle_whole", phases.timed("whole settles", shared.copy.settle_whole))
            backend = shared.copy.backend
            for logger in loggers:
                logger.addHandler(rows)
                logger.setLevel(logging.INFO)

            def is_ready() -> bool:
                # reports' followed_copy.is_ready: a stamp, and no whole settle due
                assert follower is not None
                return follower.stamp is not None and not backend.whole_settle_due

            follower.register()
            await shared.started()
            phases.now = "start: staging"
            began = time.monotonic()
            starting = True
            await follower.start()
            starting = False
            started = time.monotonic() - began
            ready = started if is_ready() else None
            passes = 0
            while True:
                passes += 1
                steps, pass_began = rows.steps, time.monotonic()
                caught_up = await phases.timed("passes", follower.catch_up)()
                if rows.steps > steps:
                    phases.add("back fill steps", time.monotonic() - pass_began)
                if ready is None and is_ready():
                    ready = time.monotonic() - began
                # back filled: its last step left no rows, or a pass caught up (a start with nothing to back fill)
                if ready is not None and (rows.left == 0 or caught_up):
                    break
                assert passes < 2_000, f"not ready and back filled after {passes} passes"
            done = time.monotonic() - began
            phases.now = "counting"
            counts = await asyncio.to_thread(_held, shared.store)
        seconds, count = phases.seconds, phases.count
        inside = sum(seconds.get(phase, 0.0) for phase in ("non-run tables", "start plans", "newest-first applies"))
        own = seconds.get("passes", 0.0) - seconds.get("back fill steps", 0.0) - seconds.get("whole settles", 0.0)
        load = os.getloadavg()
        said = [
            f"prod-shape start, scale {_SCALE} ({_STATES} states, {sum(expected.values()):,} rows; full built in "
            f"{built:.1f} s; {free / (1 << 30):.1f} GiB free before; load average {load[0]:.2f} {load[1]:.2f}; derive "
            "cost NOT included: CountedTableRows over lsf_feed_race)",
            f"  peak resident       {guard.peak / (1 << 30):7.2f} GiB, this process and every child (in "
            f"{guard.peak_phase!r})",
            f"  non-run tables      {seconds.get('non-run tables', 0.0):7.1f} s  {count.get('non-run tables', 0)} "
            f"applies, {sum(expected[name] for name, _ in _PLAIN):,} rows",
            f"  start plans         {seconds.get('start plans', 0.0):7.1f} s  {count.get('start plans', 0)} tables",
            f"  newest-first        {seconds.get('newest-first applies', 0.0):7.1f} s  "
            f"{count.get('newest-first applies', 0)} applies, {rows.newest:,} rows",
            f"  start's staging     {started - inside:7.1f} s  (the start's rest: staging, checks)",
            f"  start() returned at {started:7.1f} s",
            f"  passes' own work    {own:7.1f} s  {passes} passes (catch-up, labelling)",
            f"  whole settles       {seconds.get('whole settles', 0.0):7.1f} s  {count.get('whole settles', 0)}",
            f"  back fill           {seconds.get('back fill steps', 0.0):7.1f} s  "
            f"{count.get('back fill steps', 0)} steps, {rows.back_fill:,} rows",
            f"  READY at            {ready:7.1f} s  (a stamp, no whole settle due: reports' is_ready)",
            f"  back filled at      {done:7.1f} s",
        ]
        print("\n".join(said))
        assert counts == expected, said
        assert l3.statements == 0, f"L3 read {l3.statements} times"
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.removeHandler(rows)
            logger.setLevel(level)
        if follower is not None:
            follower.stop()
        if shared is not None:
            await shared.close()
        shutil.rmtree(tmp_path, ignore_errors=True)  # the full and the hooks' file: nothing left behind
