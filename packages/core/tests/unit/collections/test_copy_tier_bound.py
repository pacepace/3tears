"""A tiered per-run table holds a bounded number of tiers a scope at election night's run count, whatever its merge
policy (``copy_parts.TIER_LIMIT``, ``TIER_MERGE_AT``, ``TIER_TARGET``, ``TIER_BYTES``; Pace, 2026-11-29).

The night here is the 11-03 capture's shape: 2,009 LSF runs over 51 states, each run an office's, holding a third
of the states (~670 runs a state, 17 states a run), 30 rows a (state, run): 1,024,590 rows, ~50 MiB, over the tier
floor. Before the bound, a scope held a part a run whenever the merge policy merged none (reports' merge by age keeps
every run inside its window a part of its own): 34,154 files a version at this size, a whole load 23 s against 0.6 s
held whole, and a change appending runs a part a (state, run) (measured 2026-11-29 on 34c258ddb).

The contracts pinned here:

- a start (a whole change) of the night holds at most ``TIER_TARGET`` tiers a state, under either policy, and no
  merge is due after it;
- a change appending a thousand runs adds one part a state, never one a run;
- a scope given new runs past ``TIER_LIMIT`` with no merge between holds ``TIER_LIMIT`` tiers, each new run landing
  in its newest tier (renamed to cover it) and nothing else rewritten; the copy's own merge brings it back to
  ``TIER_TARGET``, and every row is the one written;
- a one-run change rewrites its state's one tier holding the run, under ``TIER_BYTES`` and one run;
- a start costs at most 1.5x the start of the same rows held whole (one part), the layout before per-run tiers
  (2f060316b's whole part), in the CPU of this process and the copy's workers together
  (:func:`~threetears.core.testing.calibrate.best_tree_cpu_interleaved`).

Why CPU, not the wall clock: a start is the copy's apply worker's work and this process's, and the wall clock read a
host's moment as much as the code. The same tree read 1.28-2.0x held whole over 24 runs on markpace-mbp, and its
wall-clock bound failed there and on three other runners; on a host paging to disk no window was trusted at all ("the
process waited on the disk for 860 pages", CouldNotMeasure, 2026-12-01). CPU does not advance while a process waits
for a core or for a page read back from the disk: 1.10-1.31x over five runs a side on a 24-CPU Linux host at load ~12
(2026-12-02).
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_parts import (
    TIER_BYTES,
    TIER_LIMIT,
    TIER_MERGE_AT,
    TIER_TARGET,
    PartRule,
    tier_of,
    tier_part,
)
from threetears.core.collections.shared_copy import (
    KEYS,
    ROWS,
    ByCount,
    ChangePage,
    MergePolicy,
    SharedCopyBackend,
    held_parts,
)
from threetears.core.shared_arrow import SharedArrowStore, read_version, version_files
from threetears.core.testing.calibrate import best_tree_cpu_interleaved, budget_problem

SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
        pa.field("race", pa.string()),
    ]
)
_KEY = ("state", "run_id", "candidate_id")
TIERED = PartRule("lsf", _KEY, scope_column="state", run_column="run_id")
#: the table held whole: the start before per-run tiers (2f060316b held a table under its split floor as one part)
WHOLE = PartRule("lsf", _KEY)

_STATES = tuple(f"S{n:02d}" for n in range(51))
#: the 11-03 capture's LSF runs
_RUNS = 2_009
#: a real LSF run id's digits (14)
_FIRST_RUN = 17_937_446_339_260
_ROWS_A_RUN = 30

#: runs of each start the timed test takes, turn about (:func:`best_tree_cpu_interleaved`): a start's CPU varied by
#: up to 40% run to run on a busy host (0.82-1.19 s held whole), and each side is judged on its least
_START_RUNS = 5

#: a start's files: a tier a state at most ``TIER_TARGET``, and the version's mark
_START_FILES = len(_STATES) * TIER_TARGET + 1


def _night(runs: Sequence[int], votes: int = 0) -> pa.Table:
    """the rows of runs ``runs`` (indices from 0): run ``r`` holds the states ``s`` with ``(s + r) % 3 == 0``."""
    states, ran = np.meshgrid(np.arange(len(_STATES)), np.asarray(runs, dtype=np.int64))
    held = (states + ran) % 3 == 0
    pairs_state, pairs_run = states[held], ran[held]
    count = len(pairs_state) * _ROWS_A_RUN
    return pa.table(
        {
            "state": pa.array(_STATES, pa.string()).take(pa.array(np.repeat(pairs_state, _ROWS_A_RUN))),
            "run_id": pa.array(np.repeat(pairs_run + _FIRST_RUN, _ROWS_A_RUN), pa.int64()),
            "candidate_id": pa.array(np.tile(np.arange(_ROWS_A_RUN), len(pairs_state)), pa.int64()),
            "votes": pa.array(np.full(count, votes), pa.int64()),
            "race": pa.array(np.full(count, "2026-11-03-G-P-statewide"), pa.string()),
        },
        schema=SCHEMA,
    )


def _one(state: str, run: int, votes: int = 0) -> pa.Table:
    """one (state, run)'s rows."""
    return pa.table(
        {
            "state": pa.array([state] * _ROWS_A_RUN, pa.string()),
            "run_id": pa.array([_FIRST_RUN + run] * _ROWS_A_RUN, pa.int64()),
            "candidate_id": pa.array(np.arange(_ROWS_A_RUN), pa.int64()),
            "votes": pa.array(np.full(_ROWS_A_RUN, votes), pa.int64()),
            "race": pa.array(["2026-11-03-G-P-statewide"] * _ROWS_A_RUN, pa.string()),
        },
        schema=SCHEMA,
    )


def _state_runs(state: str) -> list[int]:
    """the night's runs (indices) holding ``state``."""
    at = _STATES.index(state)
    return [run for run in range(_RUNS) if (at + run) % 3 == 0]


def _parts(store: SharedArrowStore) -> dict[str, Path]:
    current = store.current
    assert current is not None
    return dict(held_parts(store.root, current.name, "lsf"))


def _part_rows(path: Path) -> pa.Table:
    """a part's file read whole: the async tests call it on a thread, never on the loop."""
    with pa.memory_map(str(path)) as mapped:
        return pa.ipc.open_file(mapped).read_all()


def _lsf_rows(store: SharedArrowStore, version: str) -> int:
    """the rows ``lsf`` holds in ``version``: a mapped read, so the async tests call it on a thread."""
    with read_version(store.root, version) as mapped:
        return int(mapped.tables["lsf"].num_rows)


def _by_state(store: SharedArrowStore) -> dict[str, list[str]]:
    """each state's tiers the current version holds."""
    found: dict[str, list[str]] = {}
    for part in _parts(store):
        tier = tier_of(part)
        assert tier is not None, f"{part} is no tier"
        found.setdefault(tier[0], []).append(part)
    return found


def _first_run(part: str) -> int:
    tier = tier_of(part)
    assert tier is not None, f"{part} is no tier"
    return tier[2]


def _files(store: SharedArrowStore) -> int:
    current = store.current
    assert current is not None
    return len(version_files(store.root, current.name))


def _held(store: SharedArrowStore) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables["lsf"]
        held = pa.table({name: rows[name].combine_chunks() for name in SCHEMA.names}, schema=SCHEMA)
    return held.sort_by([(column, "ascending") for column in _KEY]).combine_chunks()


def _sorted(rows: pa.Table) -> pa.Table:
    return rows.sort_by([(column, "ascending") for column in _KEY]).combine_chunks()


def _without(rows: pa.Table, keys: Sequence[pa.Table]) -> pa.Table:
    """``rows`` but those of ``keys`` (one-row key tables)."""
    for key in keys:
        named = pc.and_(
            pc.and_(pc.equal(rows["state"], key["state"][0]), pc.equal(rows["run_id"], key["run_id"][0])),
            pc.equal(rows["candidate_id"], key["candidate_id"][0]),
        )
        rows = rows.filter(pc.invert(named))
    return rows


async def _holds(store: SharedArrowStore, rows: pa.Table, gone: Sequence[pa.Table] = ()) -> bool:
    """whether the current version holds exactly ``rows`` but ``gone``'s keys: read and compared on a thread, never
    on the test's loop (a million rows sorted twice)."""

    def compare() -> bool:
        return bool(_held(store).equals(_sorted(_without(rows, gone))))

    return await asyncio.to_thread(compare)


async def _rows_of(runs: Sequence[int]) -> pa.Table:
    """:func:`_night`'s rows, made on a thread."""
    return await asyncio.to_thread(_night, runs)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)


def _backend(store: SharedArrowStore, rule: PartRule = TIERED, merges: MergePolicy | None = None) -> SharedCopyBackend:
    return SharedCopyBackend(
        store,
        {"lsf": SCHEMA},
        {"lsf": rule},
        merges=copy_hooks.MergesNone() if merges is None else merges,
        preload=(copy_hooks.__name__,),
    )


@pytest.mark.parametrize("merges", [copy_hooks.MergesNone(), ByCount()], ids=["merges-none", "by-count"])
async def test_a_start_of_the_nights_runs_holds_a_bounded_number_of_tiers_a_state(
    store: SharedArrowStore, merges: MergePolicy
) -> None:
    """Flips if a whole change lands a part a (state, run) where the policy merges none (34,154 files on 34c258ddb),
    or the tiers merges by count leave (~22 a state, 1,106 files): a start holds ``TIER_TARGET`` tiers a state at
    most, so a version holds 51 * 8 + 1 = 409 files at most; with ~1 MiB a state, under a part's cap
    (``run_pieces.YOUNG_PIECE_BYTES``, the shared planner's whole cut since order C6), it holds one, and no merge is
    due after it."""
    rows = await _rows_of(range(_RUNS))
    backend = _backend(store, merges=merges)
    try:
        await backend.apply([ChangePage(ROWS, "lsf", rows)], whole={"lsf"})
        tiers = await asyncio.to_thread(_by_state, store)
        assert sorted(tiers) == sorted(_STATES)
        assert max(len(held) for held in tiers.values()) <= TIER_TARGET
        assert await asyncio.to_thread(_files, store) <= _START_FILES, (
            f"{await asyncio.to_thread(_files, store)} files a version"
        )
        assert await asyncio.to_thread(_files, store) == len(_STATES) + 1
        assert await backend.merge() is None
        assert await _holds(store, rows)
    finally:
        await backend.close()


async def test_a_change_appending_a_thousand_runs_adds_a_part_a_state_not_a_run(store: SharedArrowStore) -> None:
    """Flips if a change's new runs land a part a (state, run): 1,005 runs appended as one change wrote ~17,000
    files on 34c258ddb (7,362 for 400 runs in reports' measure), and the merges after it ran one publish each. Now a
    state's new runs land together, one part a state."""
    backend = _backend(store)
    try:
        await backend.apply([ChangePage(ROWS, "lsf", await _rows_of(range(_RUNS // 2)))], whole={"lsf"})
        before = {state: len(held) for state, held in (await asyncio.to_thread(_by_state, store)).items()}
        later = await _rows_of(range(_RUNS // 2, _RUNS))
        await backend.apply([ChangePage(ROWS, "lsf", later)])
        after = await asyncio.to_thread(_by_state, store)
        assert all(len(after[state]) <= before[state] + 1 for state in _STATES), after
        assert await asyncio.to_thread(_files, store) <= len(_STATES) * (TIER_TARGET + 1) + 1
        assert await _holds(store, await _rows_of(range(_RUNS)))
    finally:
        await backend.close()


async def test_a_state_given_runs_past_the_tier_limit_holds_the_limit_and_the_copys_merge_brings_it_back(
    store: SharedArrowStore,
) -> None:
    """Flips if a scope's tiers grow a run a change with no merge between (34c258ddb: 2 + 40 parts): past
    ``TIER_LIMIT`` each new run lands in the state's newest tier, renamed to cover it, the change writing that tier
    alone (its held name dropped), a key the same change deletes from it gone too; the copy's own merge then leaves
    the state ``TIER_TARGET`` tiers, and every row is the one written."""
    state = "S07"
    backend = _backend(store)
    try:
        rows = await _rows_of(range(_RUNS))
        await backend.apply([ChangePage(ROWS, "lsf", rows)], whole={"lsf"})
        expected = [rows]
        gone: list[pa.Table] = []
        for extra in range(40):
            run = _RUNS + extra
            new = _one(state, run)
            pages = [ChangePage(ROWS, "lsf", new)]
            held = (await asyncio.to_thread(_by_state, store))[state]
            newest = max(held, key=_first_run)
            tier = tier_of(newest)
            assert tier is not None
            if len(held) == TIER_LIMIT:
                # a key of the newest tier deleted by the change that lands a run in it
                key = _one(state, tier[3] - _FIRST_RUN).slice(3, 1).select(list(_KEY))
                pages.append(ChangePage(KEYS, "lsf", key))
                gone.append(key)
            applied = await backend.apply(pages)
            expected.append(new)
            after = (await asyncio.to_thread(_by_state, store))[state]
            assert len(after) <= TIER_LIMIT, f"{len(after)} tiers of {state} after run {run}"
            if len(held) == TIER_LIMIT:
                # the newest tier rewritten under its new name, its held name dropped, nothing else written
                written = {part for part, kept in applied.parts["lsf"].items() if kept}
                dropped = {part for part, kept in applied.parts["lsf"].items() if not kept}
                assert dropped == {newest}
                assert len(written) == 1
                (into,) = written
                stretched = tier_of(into)
                assert stretched is not None and stretched[2] == tier[2] and stretched[3] == _FIRST_RUN + run
        assert len((await asyncio.to_thread(_by_state, store))[state]) == TIER_LIMIT
        merged = await backend.merge()
        assert merged is not None and merged.table == "lsf"
        assert len((await asyncio.to_thread(_by_state, store))[state]) == TIER_TARGET
        assert len((await asyncio.to_thread(_by_state, store))[state]) < TIER_MERGE_AT
        assert await backend.merge() is None
        assert await _holds(store, pa.concat_tables(expected), gone)
    finally:
        await backend.close()


async def test_a_one_run_change_rewrites_its_states_tier_holding_the_run_alone(store: SharedArrowStore) -> None:
    """Flips if a one-run change rewrites more than its state's one tier, or a tier over ``TIER_BYTES`` and one run:
    a new run writes its own rows alone; a held run's new votes rewrite the one tier holding it."""
    backend = _backend(store)
    try:
        await backend.apply([ChangePage(ROWS, "lsf", await _rows_of(range(_RUNS)))], whole={"lsf"})
        state = "S11"
        run_bytes = _one(state, 0).nbytes
        new = await backend.apply([ChangePage(ROWS, "lsf", _one(state, _RUNS + 5))])
        # a run the state never held lands in the change's arrival part, marked with its publish (c-1)
        arrival = tier_part(state, 0, _FIRST_RUN + _RUNS + 5, _FIRST_RUN + _RUNS + 5, origin="c", seq=1, ordinal=0)
        assert new.parts == {"lsf": {arrival: True}}
        old_run = _state_runs(state)[40]
        moved = await backend.apply([ChangePage(ROWS, "lsf", _one(state, old_run, votes=7))])
        (part,) = moved.parts["lsf"]
        tier = tier_of(part)
        assert tier is not None and tier[0] == state and tier[2] <= _FIRST_RUN + old_run <= tier[3]
        rewritten = await asyncio.to_thread(_part_rows, (await asyncio.to_thread(_parts, store))[part])
        assert rewritten.nbytes <= TIER_BYTES + run_bytes, f"{rewritten.nbytes} bytes rewritten for one run"
        votes = rewritten.filter(pc.equal(rewritten["run_id"], _FIRST_RUN + old_run))["votes"]
        assert pc.all(pc.equal(votes, 7)).as_py()
    finally:
        await backend.close()


# a CPU measurement of this process's tree (best_tree_cpu_interleaved): run apart, never beside other work, which a
# shared core's caches still add to (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_start_of_the_nights_runs_takes_at_most_half_again_the_table_held_whole(tmp_path: Path) -> None:
    """Flips if a start's tiers cost a file a (state, run) (34c258ddb, merges none: 23 s against 0.6 s held whole)
    or the ~22 tiers a state merges by count leave (1.26 s against 0.28 s, 4.5x): a start of the night's 2,009 runs
    (a fresh copy, its whole change applied and published, the version mapped) costs at most 1.5x the CPU of the same
    start of the rows held as one part, the layout before per-run tiers (2f060316b). Measured 2026-11-29 on macOS: 0.33 s
    against 0.26 s, 1.27x, 103 files against 2."""
    rows = await _rows_of(range(_RUNS))
    starts = 0

    def start(rule: PartRule) -> Callable[[], Awaitable[int]]:
        async def run() -> int:
            nonlocal starts
            starts += 1
            root = tmp_path / f"shm-{starts}"
            store = SharedArrowStore(root, max_bytes=4 << 30)
            backend = _backend(store, rule)
            try:
                await backend.apply([ChangePage(ROWS, "lsf", rows)], whole={"lsf"})
                current = store.current
                assert current is not None
                return await asyncio.to_thread(_lsf_rows, store, current.name)
            finally:
                await backend.close()
                # each start's 50 MiB let go before the next, so the host's memory holds one start's files, not six
                await asyncio.to_thread(shutil.rmtree, root)

        return run

    # the fork server started before either is timed: a replica's start pays it once, whatever the layout
    assert await start(WHOLE)() == rows.num_rows
    baseline, took = await best_tree_cpu_interleaved(start(WHOLE), start(TIERED), runs=_START_RUNS)
    print(f"a start of {_RUNS} runs, CPU: tiered {took:.3f} s, held whole {baseline:.3f} s ({took / baseline:.2f}x)")
    problem = budget_problem(f"a start of {_RUNS} runs over {len(_STATES)} states", took, baseline, factor=1.5)
    assert problem is None, problem
