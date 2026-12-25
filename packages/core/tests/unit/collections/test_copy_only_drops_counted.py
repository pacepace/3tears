"""A copy's rows let go count every row it let go: those its hooks let go and those a writer's copy-only drops removed
(the owner's ruling of 2026-12-03: "rows let go" means every row the copy let go, whichever mechanism did it).

The contract this pins (``shared_copy.DROPS``, ``SharedCopyBackend.let_go``, ``shared_copy_let_go_rows_total``):

- a delta file naming a unit as a copy-only drop (``TableDelta.copy_clears``, a writer's ``copy_only_prefixes``): once
  the copy applies it, the table's let-go count and its counter moved by exactly the rows the copy removed;
- a key under that drop that a later epoch of the same change writes again is neither removed nor counted;
- a row a hook lets go and a copy-only drop removes in the same apply is counted once;
- an ordinary clear (one that deleted from L3: a load's replace) adds nothing to the count;
- a caller staging a change directly (no follower) marks its drops through the same public surface
  (``SharedCopyStages.stage_drops``), counted the same.

The follower, the registry, the delta files and the shared copy are the real ones; L3 is never read.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

from prometheus_client import REGISTRY  # noqa: E402

from packages.core.tests.copy_start_world_support import (  # noqa: E402
    FIRST_RUN,
    FULL_VERSION,
    LSF,
    LSF_KEY,
    RULES,
    RUN_ROWS,
    SCHEMAS,
    TABLES,
    NightLog,
    SettledScopes,
    UnreadL3,
    lsf_runs,
)
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, PartialStamp  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.copy_queries import CopyQueries  # noqa: E402
from threetears.core.collections.copy_stages import SharedCopyStages  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.schema_backed import rail_arrow_types  # noqa: E402
from threetears.core.collections.shared_copy import DROPS, ROWS, ChangePage, SharedCopyBackend  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import Parts, SharedArrowStore, read_version  # noqa: E402

_LSF_TABLES = tuple(table for table in TABLES if table.name == LSF)
_TYPES = rail_arrow_types(_LSF_TABLES[0].columns)
_NAMES = list(SCHEMAS[LSF].names)
_STATE = "S00"
#: the older run the drops name, and the run the full holds beside it
_OLDER = FIRST_RUN
_KEPT = FIRST_RUN + 1
#: the run each load writes beside its drop
_NEWER = FIRST_RUN + 2


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    yield volume


def _let_go_rows(table: str) -> float:
    return REGISTRY.get_sample_value("shared_copy_let_go_rows_total", {"table": table}) or 0.0


class _World:
    """a full of one state's two runs on the volume, and the writer's log and record after it."""

    def __init__(self, volume: Path) -> None:
        self.volume = volume
        self.log = NightLog()
        self.lock = SettledScopes()
        part = write_full_part(volume, LSF, f"state:{_STATE}", lsf_runs(0, 0, 2), FULL_VERSION, key=LSF_KEY)
        publish_full_manifest(volume, term=1, tables={LSF: FullTable(version=FULL_VERSION, parts=(part,))})

    def delta(self) -> TableDelta:
        return TableDelta(name=LSF, types=_TYPES, key=LSF_KEY)

    def commit(self, delta: TableDelta, label: str, reach: int) -> None:
        file = write_delta_file(self.volume, delta, label)
        self.log.load(LSF, [{"state": _STATE, "run_id": str(reach)}], file)
        self.lock.commit(f"state:{_STATE}")


@asynccontextmanager
async def _copy(world: _World, tmp_path: Path) -> AsyncIterator[tuple[SharedCopyBackend, SharedArrowStore, Any]]:
    """a copy of the world's table over the shared copy, started from the volume's full; yields its backend, its store
    and a call that catches it up with the log."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    store.publish("c-0", {LSF: Parts(schema=SCHEMAS[LSF], parts={})})
    backend = SharedCopyBackend(store, {LSF: SCHEMAS[LSF]}, {LSF: RULES[LSF]})
    stages = SharedCopyStages(backend)
    queries = CopyQueries(store, workers=1)
    registry = CollectionRegistry()
    registry.follow_generation(LSF)
    follower = CopyFollower(
        registry,
        list(_LSF_TABLES),
        stages,
        UnreadL3(),
        settled=world.lock.settled,
        generation=world.log.current,
        changes=world.log,
        page_size=50_000,
        stamp_table="scope_epochs",
        fulls=VolumeFulls(world.volume, list(_LSF_TABLES), poll_seconds=0.05),
        drift_workers=COPY_WORKERS,
        queries=queries,
    )

    async def caught_up() -> None:
        for _ in range(200):
            caught = await follower.catch_up()
            status = follower.status()
            if (
                caught
                and not isinstance(status.stamp, PartialStamp)
                and getattr(status.stamp, "epochs", None) == world.lock.epochs
                and not status.pending
                and not status.waiting_for_full
                and not status.waiting_for_file
            ):
                return
        raise AssertionError(f"not current: {follower.status()}")

    try:
        follower.register()
        await stages.start()
        await follower.start()
        await caught_up()
        yield backend, store, caught_up
    finally:
        follower.stop()
        await stages.close()
        await queries.close()


def _runs(store: SharedArrowStore) -> dict[int, int]:
    """each run's rows the copy's current version holds."""
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        runs = mapped.tables[LSF].column("run_id")
        counts = pc.value_counts(runs).to_pylist()
    return {int(each["values"]): int(each["counts"]) for each in counts}


async def test_a_copy_only_drop_adds_exactly_the_rows_it_removed_to_the_let_go_count(
    _volume: Path, tmp_path: Path
) -> None:
    """Flips if the rows a writer's copy-only drop removed from a copy are left out of its let-go count
    (``SharedCopyBackend.let_go``, ``shared_copy_let_go_rows_total``), or counted otherwise than one a row removed: a
    dashboard reading the count would not see the writer's drops (the owner's ruling of 2026-12-03)."""
    world = await asyncio.to_thread(_World, _volume)
    async with _copy(world, tmp_path) as (backend, store, caught_up):
        assert await asyncio.to_thread(_runs, store) == {_OLDER: RUN_ROWS, _KEPT: RUN_ROWS}
        before = _let_go_rows(LSF)
        delta = world.delta()
        delta.arrow(lsf_runs(0, 2, 1), _NAMES)
        delta.copy_clears([{"state": _STATE, "run_id": _OLDER}])
        world.commit(delta, "drop-older", _NEWER)
        await caught_up()
        assert await asyncio.to_thread(_runs, store) == {_KEPT: RUN_ROWS, _NEWER: RUN_ROWS}, (
            "the older run dropped from the copy"
        )
        assert backend.let_go == {LSF: RUN_ROWS}
        assert _let_go_rows(LSF) == before + RUN_ROWS


async def test_a_key_a_later_epoch_writes_again_is_neither_removed_nor_counted(_volume: Path, tmp_path: Path) -> None:
    """Flips if a key under a copy-only drop that a later commit of the same change writes again is removed from the
    copy, or counted as let go: the drop's mark must not survive the rewrite. The later commit also deletes a key of
    another run (an L3 delete), which is removed and never counted."""
    world = await asyncio.to_thread(_World, _volume)
    async with _copy(world, tmp_path) as (backend, store, caught_up):
        before = _let_go_rows(LSF)
        dropping = world.delta()
        dropping.arrow(lsf_runs(0, 2, 1), _NAMES)
        dropping.copy_clears([{"state": _STATE, "run_id": _OLDER}])
        world.commit(dropping, "drop-older", _NEWER)
        again = 1_000
        rewriting = world.delta()
        rewriting.arrow(lsf_runs(0, 0, 1).slice(0, again), _NAMES)
        kept = lsf_runs(0, 1, 1).slice(0, 1)
        rewriting.deletes([tuple(kept.column(column)[0].as_py() for column in LSF_KEY)])
        world.commit(rewriting, "write-older-again", _OLDER)
        await caught_up()
        assert await asyncio.to_thread(_runs, store) == {_OLDER: again, _KEPT: RUN_ROWS - 1, _NEWER: RUN_ROWS}
        assert backend.let_go == {LSF: RUN_ROWS - again}
        assert _let_go_rows(LSF) == before + RUN_ROWS - again


async def test_an_ordinary_clear_adds_nothing_to_the_let_go_count(_volume: Path, tmp_path: Path) -> None:
    """Flips if a clear that deleted from L3 (a load's replace of a run) is counted as let go: L3 lost those rows too,
    so the copy let nothing go."""
    world = await asyncio.to_thread(_World, _volume)
    async with _copy(world, tmp_path) as (backend, store, caught_up):
        before = _let_go_rows(LSF)
        delta = world.delta()
        delta.clears([{"state": _STATE, "run_id": _OLDER}])
        delta.arrow(lsf_runs(0, 2, 1), _NAMES)
        world.commit(delta, "replace-older", _NEWER)
        await caught_up()
        assert await asyncio.to_thread(_runs, store) == {_KEPT: RUN_ROWS, _NEWER: RUN_ROWS}
        assert backend.let_go == {}
        assert _let_go_rows(LSF) == before


#: the hook test's tables: ``results`` let go of by the hook and dropped by the change, ``other`` the change's trigger
_RESULTS_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("office_key", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_RESULTS_KEY = ("state", "office_key", "candidate_id")
_OTHER = "other"
_OTHER_SCHEMA = pa.schema([pa.field("id", pa.int64())])


def _candidates(store: SharedArrowStore, version: str) -> list[int]:
    """the candidates ``results`` holds in ``version``, sorted: a mapped read, so the async tests call it on a thread."""
    with read_version(store.root, version) as mapped:
        return sorted(mapped.tables["results"].column("candidate_id").to_pylist())


def _results(candidates: range) -> Any:
    count = len(candidates)
    return pa.table(
        {
            "state": pa.array(["VA"] * count, pa.string()),
            "office_key": pa.array(["G"] * count, pa.string()),
            "candidate_id": pa.array(list(candidates), pa.int64()),
            "votes": pa.array([1] * count, pa.int64()),
        },
        schema=_RESULTS_SCHEMA,
    )


async def test_a_row_a_hook_lets_go_and_a_drop_removes_in_the_same_apply_is_counted_once(tmp_path: Path) -> None:
    """Flips if a row a copy-only drop removes and the change's hook lets go in the same apply is counted twice (or
    not at all): the count is of rows the copy lost, each once."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    hooks = copy_hooks.LetsGoWith("results", _RESULTS_KEY, (("VA", "G", 3), ("VA", "G", 4)), _OTHER)
    backend = SharedCopyBackend(
        store,
        {"results": _RESULTS_SCHEMA, _OTHER: _OTHER_SCHEMA},
        {"results": PartRule("results", _RESULTS_KEY, scope_column="state"), _OTHER: PartRule(_OTHER, ("id",))},
        hooks=hooks,
        preload=(copy_hooks.__name__,),
    )
    try:
        await backend.apply([ChangePage(ROWS, "results", _results(range(10)))])
        assert backend.let_go == {}
        before = _let_go_rows("results")
        dropped = _results(range(3, 6)).select(list(_RESULTS_KEY))
        applied = await backend.apply(
            [ChangePage(DROPS, "results", dropped), ChangePage(ROWS, _OTHER, pa.table({"id": [1]}, _OTHER_SCHEMA))]
        )
        # dropped: 3, 4 and 5; the hook's 3 is gone already, its 4 too: three rows lost, each counted once
        assert applied.let_go is not None and applied.let_go.rows == {"results": 3}
        assert backend.let_go == {"results": 3}
        assert _let_go_rows("results") == before + 3
        current = store.current
        assert current is not None
        held = await asyncio.to_thread(_candidates, store, current.name)
        assert held == [0, 1, 2, 6, 7, 8, 9]
    finally:
        await backend.close()


async def test_a_caller_staging_directly_marks_its_copy_only_drops_and_they_count_as_the_followers_do(
    tmp_path: Path,
) -> None:
    """Flips if a caller staging a change directly on the copy's stages (no follower: rows staged, then the keys under
    each dropped unit staged after them, as a consumer's backend-level test applies a file's copy-only clears) has no
    public way to say those keys are copy-only drops, or if they are counted otherwise than the follower's are: the
    same drops page (``SharedCopyStages.stage_drops``), the held rows removed counted once each."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    store.publish("c-0", {"results": Parts(schema=_RESULTS_SCHEMA, parts={})})
    backend = SharedCopyBackend(
        store,
        {"results": _RESULTS_SCHEMA},
        {"results": PartRule("results", _RESULTS_KEY, scope_column="state")},
    )
    copy = SharedCopyStages(backend)
    keys_stage, rows_stage = f"{STAGE_PREFIX}k", f"{STAGE_PREFIX}r"
    try:
        await copy.start()
        await asyncio.to_thread(copy.stage_rows, rows_stage, "results", _results(range(10)), _RESULTS_KEY)
        await copy.apply_staged([StagedChange(table="results", key=_RESULTS_KEY, rows=rows_stage)], mark=1)
        before = _let_go_rows("results")
        # the file's rows, then the keys under its dropped unit, then those same keys marked as its drops
        await asyncio.to_thread(copy.stage_rows, rows_stage, "results", _results(range(10, 12)), _RESULTS_KEY)
        dropped = _results(range(0, 4)).select(list(_RESULTS_KEY))
        await asyncio.to_thread(copy.stage_keys, keys_stage, "results", _RESULTS_KEY, dropped, rows_stage=rows_stage)
        await asyncio.to_thread(copy.stage_drops, rows_stage, "results", _RESULTS_KEY, dropped)
        change = StagedChange(table="results", key=_RESULTS_KEY, keys=keys_stage, rows=rows_stage)
        await copy.apply_staged([change], mark=2)
        assert backend.let_go == {"results": 4}
        assert _let_go_rows("results") == before + 4
        current = store.current
        assert current is not None
        held = await asyncio.to_thread(_candidates, store, current.name)
        assert held == list(range(4, 12))
    finally:
        await copy.close()
