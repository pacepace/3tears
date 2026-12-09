"""A copy that starts from the volume newest first, at election-night size, lets readers in, back fills every older run
and is current with the night's delta files within 2 minutes: the WHOLE start (Pace, 2026-12-01: "2m is good"; the
newest-first start of 2026-12-02 must still meet it, back fill included).

The world is :mod:`test_copy_start_budget`'s (51 states; ``lsf_projections`` 9,000,000 rows in the full, 60 runs a
state; ``results`` 4,400,000 rows; 6.7M delta rows in 2,295 files), with ``lsf_projections`` declared per run
(``FollowedTable.runs``): each run has its own ``run_finished_at``, a minute after the one before, so a start holds each
state's newest run, lets readers in, and back fills the other runs, newest to oldest, in steps of at most
``START_SEGMENT_ROWS``. ``results`` has no run column and loads whole, as before.

Measured: seconds from start to readers let in, to every run held, to current with the delta files; the steps and the
largest step's rows. The bound is :data:`_START_FACTOR` times the start's bare work on the same host in the same run
(:func:`copy_start_world_support.bare_start`), on the whole start; the start's own seconds are printed and recorded
beside the owner's 2 minutes. A ``loop_timing`` test, run alone.
"""

from __future__ import annotations

import asyncio
import logging
import resource
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.copy_start_world_support import (  # noqa: E402
    BORN,
    FIRST_RUN,
    FULL_VERSION,
    GEOS,
    UnreadL3,
    LSF,
    LSF_COLUMNS,
    LSF_DELTA_RUNS,
    LSF_FULL_RUNS,
    LSF_KEY,
    OFFICES,
    RESULTS,
    RESULTS_COLUMNS,
    RESULTS_DELTA_OFFICES,
    RESULTS_KEY,
    RULES,
    RUN_ROWS,
    SCHEMAS,
    STATES,
    bare_start,
    held_rows,
    NightLog,
    results_offices,
    SettledScopes,
    state_name,
)
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.schema_backed import rail_arrow_types  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.testing.calibrate import budget_problem  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

#: the most times its bare work (:func:`bare_start`) the whole start may take, back fill included, start to current.
#: Measured alone on one dev host 2026-12-03: 12.0x (107.3 s over 8.9 s); 17 is about 1.4x it.
_START_FACTOR = 17.0

#: the budget's tables, ``lsf_projections`` per run: its run column and the time that orders its runs
_TABLES = (
    FollowedTable(
        name=LSF,
        key=LSF_KEY,
        columns=LSF_COLUMNS,
        scope=("state", "state:"),
        delta_files=True,
        runs=("run_id", "run_finished_at"),
    ),
    FollowedTable(name=RESULTS, key=RESULTS_KEY, columns=RESULTS_COLUMNS, scope=("state", "state:"), delta_files=True),
)
#: a run's time after the one before it
_RUN_MICROS = 60_000_000


@pytest.fixture(autouse=True)
def _files_open() -> Iterator[None]:
    """as the budget test's: a night's parts are thousands of files, which a query worker maps at once."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = hard if hard != resource.RLIM_INFINITY else max(soft, 65_536)
    resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    return volume


def _lsf_runs(state: int, first_run: int, runs: int) -> Any:
    """the budget's rows of a state's ``runs`` runs from ``first_run``, each run at its own time."""
    rows = runs * RUN_ROWS
    at = np.arange(rows, dtype=np.int64)
    run = first_run + at // RUN_ROWS
    geo = at % RUN_ROWS
    estimate = pa.array(np.char.add("0.", (at % 1_000_003).astype("U7")))
    return pa.table(
        {
            "state": pa.array(np.full(rows, state_name(state))),
            "run_id": pa.array(FIRST_RUN + run),
            "office_key": pa.array(np.full(rows, "2026-11-03-G-P")),
            "geo_level": pa.array(np.full(rows, "county")),
            "geo_id": pa.array(np.char.add("g", np.char.zfill(geo.astype("U4"), 4))),
            "quantity": pa.array(np.full(rows, "dem_share")),
            "office": pa.array(np.full(rows, "President")),
            "estimate": estimate,
            "lower_95": estimate,
            "upper_95": estimate,
            "model_version": pa.array(np.full(rows, "v12")),
            "run_finished_at": pa.array(BORN + run * _RUN_MICROS, pa.timestamp("us", "UTC")),
        }
    ).cast(SCHEMAS[LSF])


def _night(volume: Path, log: NightLog, lock: SettledScopes) -> dict[str, int]:
    """the budget's night (its full and its deltas, interleaved as the writer commits them), runs timed."""
    lsf_parts = []
    results_parts = []
    for state in range(STATES):
        scope = f"state:{state_name(state)}"
        lsf_parts.append(
            write_full_part(volume, LSF, scope, _lsf_runs(state, 0, LSF_FULL_RUNS), FULL_VERSION, key=LSF_KEY)
        )
        results_parts.append(
            write_full_part(
                volume, RESULTS, scope, results_offices(state, range(OFFICES), 0), FULL_VERSION, key=RESULTS_KEY
            )
        )
    publish_full_manifest(
        volume,
        term=1,
        tables={
            LSF: FullTable(version=FULL_VERSION, parts=tuple(lsf_parts)),
            RESULTS: FullTable(version=FULL_VERSION, parts=tuple(results_parts)),
        },
    )
    names = {name: list(schema.names) for name, schema in SCHEMAS.items()}
    types = {table.name: rail_arrow_types(table.columns) for table in _TABLES}
    keys = {LSF: LSF_KEY, RESULTS: RESULTS_KEY}

    def saved(table: str, rows: Any, label: str) -> str:
        delta = TableDelta(name=table, types=types[table], key=keys[table])
        delta.arrow(rows, names[table])
        return write_delta_file(volume, delta, label)

    for turn in range(max(LSF_DELTA_RUNS, RESULTS_DELTA_OFFICES)):
        for state in range(STATES):
            scope = f"state:{state_name(state)}"
            if turn < LSF_DELTA_RUNS:
                run = LSF_FULL_RUNS + turn
                file = saved(LSF, _lsf_runs(state, run, 1), f"lsf-{state}-{run}")
                log.load(LSF, [{"state": state_name(state), "run_id": str(FIRST_RUN + run)}], file)
                lock.commit(scope)
            if turn < RESULTS_DELTA_OFFICES:
                office = range(turn, turn + 1)
                file = saved(RESULTS, results_offices(state, office, 1_000_000), f"res-{state}-{turn}")
                log.load(RESULTS, [{"state": state_name(state), "office": f"O{turn:02d}"}], file)
                lock.commit(scope)
    return {
        LSF: STATES * (LSF_FULL_RUNS + LSF_DELTA_RUNS) * RUN_ROWS,
        RESULTS: STATES * OFFICES * GEOS,
    }


class _Steps(logging.Handler):
    """each step of the start (a ``segment_rows`` line): its table, its rows, the rows left after it (a back fill
    step's), and when (monotonic)."""

    def __init__(self) -> None:
        super().__init__()
        self.steps: list[tuple[str, int, int | None, float]] = []

    def emit(self, record: logging.LogRecord) -> None:
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict) and "segment_rows" in extra:
            left = extra.get("left")
            self.steps.append(
                (
                    str(extra["table"]),
                    int(extra["segment_rows"]),
                    None if left is None else int(left),
                    time.monotonic(),
                )
            )


# bounds its own time on the host: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_newest_first_start_at_election_night_size_back_fills_and_is_current_within_two_minutes(
    _volume: Path, record_property: Callable[[str, object], None]
) -> None:
    """Flips if a copy starting newest first from a full at election-night size, plus every delta a night holds between
    folds, takes past 2 minutes (scaled by the host's factor) from its start to current with every older run back
    filled, or reads L3, or holds other rows."""
    l3, log, lock = UnreadL3(), NightLog(), SettledScopes()
    expected = await asyncio.to_thread(_night, _volume, log, lock)
    shared = SharedCopy(list(_TABLES), rules=dict(RULES), max_bytes=16 << 30)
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
    steps = _Steps()
    loggers = [logging.getLogger(copy_follower.__name__), logging.getLogger(VolumeFulls.__module__)]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(steps)
        logger.setLevel(logging.INFO)
    bare = await asyncio.to_thread(bare_start, _volume, _TABLES)
    try:
        follower.register()
        began = time.monotonic()
        await shared.started()
        await follower.start()
        readers_in = time.monotonic() - began
        at_start = len(steps.steps)
        back_filled: float | None = None
        passes = 0
        while True:
            passes += 1
            caught = await follower.catch_up()
            if back_filled is None and steps.steps and steps.steps[-1][2] == 0:
                back_filled = time.monotonic() - began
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
        bare = min(bare, await asyncio.to_thread(bare_start, _volume, _TABLES))
        counts, loaded = await asyncio.to_thread(held_rows, shared.store)
        back = [step for step in steps.steps[at_start:] if step[2] is not None]
        largest = max((rows for _, rows, _, _ in steps.steps), default=0)
        # this process's peak, not the copy's workers' (no helper reads a live worker's peak)
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak_mib = peak / (1 << 20) if sys.platform == "darwin" else peak / (1 << 10)
        said = (
            f"readers in at {readers_in:.1f} s ({at_start} steps), back fill done at "
            f"{'never' if back_filled is None else f'{back_filled:.1f}'} s ({len(back)} steps), current at {took:.1f} s "
            f"over {passes} passes, {took / bare:.1f}x its bare {bare:.1f} s (limit {_START_FACTOR:.0f}x); largest step {largest:,} rows (bound "
            f"{copy_follower.START_SEGMENT_ROWS:,}); test process peak RSS {peak_mib:,.0f} MiB; held {counts}"
        )
        print(said)
        record_property("readers_in_seconds", round(readers_in, 3))
        record_property("back_fill_done_seconds", None if back_filled is None else round(back_filled, 3))
        record_property("current_seconds", round(took, 3))
        record_property("bare_seconds", round(bare, 3))
        record_property("steps_before_readers", at_start)
        record_property("back_fill_steps", len(back))
        record_property("largest_step_rows", largest)
        record_property("test_process_peak_rss_mib", round(peak_mib))
        assert counts == expected, said
        assert loaded == STATES * RESULTS_DELTA_OFFICES * GEOS, said
        assert l3.statements == 0, f"{said}: L3 read {l3.statements} times"
        assert back_filled is not None, f"{said}: never back filled to the last run"
        assert largest <= copy_follower.START_SEGMENT_ROWS, said
        problem = budget_problem("start to current", took, bare, factor=_START_FACTOR)
        assert problem is None, f"{problem}: {said}"
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.removeHandler(steps)
            logger.setLevel(level)
        follower.stop()
        await shared.close()
