"""A copy starts from the volume, at election-night size, and is current within 2 minutes (Pace, 2026-12-01: "2m is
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

The bound is :data:`_START_FACTOR` times the bare work (:func:`bare_start`: the night's files read off the volume and
each table put in key order), timed on the same host in the same run, as :mod:`threetears.core.testing.calibrate`
bounds a path. It was 2 minutes on the reference host scaled by a single-threaded CPU probe; this start is many
threads, files and memory, which the probe does not measure, so the bound judged the host: on one dev host it failed
alone at 202 s and 256 s against 153 s, and passed at 192 s when the probe read the host busier. The start's own
seconds are still printed and recorded (``start_seconds``), the number to read against the 2 minutes on a
pod's hardware. A ``loop_timing`` test, run alone.
"""

from __future__ import annotations

import asyncio
import resource
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")


from packages.core.tests.copy_start_world_support import (  # noqa: E402
    FIRST_RUN,
    FULL_VERSION,
    GEOS,
    LSF,
    LSF_DELTA_RUNS,
    LSF_FULL_RUNS,
    LSF_KEY,
    OFFICES,
    RESULTS,
    RESULTS_DELTA_OFFICES,
    RESULTS_KEY,
    RULES,
    RUN_ROWS,
    SCHEMAS,
    STATES,
    TABLES,
    bare_start,
    NightLog,
    SettledScopes,
    UnreadL3,
    held_rows,
    lsf_runs,
    results_offices,
    state_name,
)
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.testing.calibrate import budget_problem  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

#: the most times its bare work (:func:`bare_start`) a start may take, start to current. Measured alone on one dev host
#: 2026-12-03: 11.2x (92.0 s over 8.2 s); the newest-first start 12.0x. 17 is about 1.4x the higher, so a host's load
#: does not fail it and a start a third slower than it is does.
_START_FACTOR = 17.0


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


def _night(volume: Path, log: NightLog, lock: SettledScopes) -> dict[str, int]:
    """the full on the volume and the night's deltas after it, as the writer leaves them; each table's rows once all
    apply. Blocking (the test's setup, on a thread): a state's rows held at a time."""
    lsf_parts = []
    results_parts = []
    for state in range(STATES):
        scope = f"state:{state_name(state)}"
        lsf_parts.append(
            write_full_part(volume, LSF, scope, lsf_runs(state, 0, LSF_FULL_RUNS), FULL_VERSION, key=LSF_KEY)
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
    types = {table.name: rail_arrow_types(table.columns) for table in TABLES}
    keys = {LSF: LSF_KEY, RESULTS: RESULTS_KEY}

    def saved(table: str, rows: Any, label: str) -> str:
        delta = TableDelta(name=table, types=types[table], key=keys[table])
        delta.arrow(rows, names[table])
        return write_delta_file(volume, delta, label)

    # a night's commits as they interleave: a run of every state, then an office of every state, in turn
    for turn in range(max(LSF_DELTA_RUNS, RESULTS_DELTA_OFFICES)):
        for state in range(STATES):
            scope = f"state:{state_name(state)}"
            if turn < LSF_DELTA_RUNS:
                run = LSF_FULL_RUNS + turn
                file = saved(LSF, lsf_runs(state, run, 1), f"lsf-{state}-{run}")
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


# bounds its own time on the host: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_start_from_the_volume_at_election_night_size_is_current_within_two_minutes(
    _volume: Path, record_property: Callable[[str, object], None]
) -> None:
    """Flips if a copy starting from a full at election-night size plus every delta a night holds between folds takes
    past :data:`_START_FACTOR` times its bare work on this host from its start to current, or reads L3, or holds other
    rows."""
    l3, log, lock = UnreadL3(), NightLog(), SettledScopes()
    expected = await asyncio.to_thread(_night, _volume, log, lock)
    shared = SharedCopy(list(TABLES), rules=dict(RULES), max_bytes=16 << 30)
    registry = CollectionRegistry()
    for table in TABLES:
        registry.follow_generation(table.name)
    follower = CopyFollower(
        registry,
        list(TABLES),
        shared.copy,
        l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=50_000,
        stamp_table="scope_epochs",
        fulls=VolumeFulls(_volume, list(TABLES), poll_seconds=0.05),
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    bare = await asyncio.to_thread(bare_start, _volume, TABLES)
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
        bare = min(bare, await asyncio.to_thread(bare_start, _volume, TABLES))
        counts, loaded = await asyncio.to_thread(held_rows, shared.store)
        said = (
            f"start to current {took:.1f} s over {passes} passes, {took / bare:.1f}x its bare {bare:.1f} s (limit "
            f"{_START_FACTOR:.0f}x): full "
            f"{STATES * (LSF_FULL_RUNS * RUN_ROWS + OFFICES * GEOS):,} rows, deltas "
            f"{STATES * (LSF_DELTA_RUNS * RUN_ROWS + RESULTS_DELTA_OFFICES * GEOS):,} rows in "
            f"{STATES * (LSF_DELTA_RUNS + RESULTS_DELTA_OFFICES):,} files; held {counts}"
        )
        print(said)
        record_property("start_seconds", round(took, 3))
        record_property("bare_seconds", round(bare, 3))
        assert counts == expected, said
        assert loaded == STATES * RESULTS_DELTA_OFFICES * GEOS, said
        assert l3.statements == 0, f"{said}: L3 read {l3.statements} times"
        problem = budget_problem("start to current", took, bare, factor=_START_FACTOR)
        assert problem is None, f"{problem}: {said}"
    finally:
        follower.stop()
        await shared.close()
