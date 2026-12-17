"""The writer's reads from L3 obey the rule: a commit-gated fold's rebuild and lost-log recovery read each key's newest
version that counts (``DeltaFolds``' "The reads from L3 obey the rule too"; the owner's ruling of 2026-12-13, design A of
``design-dead-write-rows-stay-out``: "a row counts for a state only once that state has committed at the row's own
write, and every reader obeys it").

Why (reports' dev, 2026-12-13): L3 holds a dead write's rows as each key's newest version, so a rebuild or a recovery
reading each key's newest version put the dead LSF update's part-way rows back into a state's part, under the state's
last committed epoch.

The world: one versioned table keyed ``(state, geo_id)``, each row its write's ``source_version``, in an in-process
DuckDB behind a reader naming no dialect (so every keyed helper takes it for L3), every statement and the rows it
answered kept. The writer's record is a real ``ScopeEpochs`` over :mod:`scope_epochs_db`, on the LSF lane:

- write A commits IL and VA (IL's keys 1-3 and 10..; VA's 1-2);
- write D, begun withheld, rewrites IL's keys 1-2 and adds 7-9 (votes 999) and writes a run marker clearing IL; then
  it dies (abandoned: IL withheld at D);
- write C, a later commit on the same lane, touches VA alone: the scope epoch of IL stays, D's mark stays withheld.

The bound of IL is then A's commit (``committed_bounds``: the lane's last commit of IL and D - 1), so D's rows and
its marker never count, though C's commit is past D's version.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    TableSchema,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    current_full_manifest,
    publish_full_manifest,
    read_full_part,
)
from threetears.core.ddl.row_epoch import row_versions  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.interfaces.keyed.keys import CountCut  # noqa: E402

from packages.core.tests.unit.collections.committed_reads_world import (  # noqa: E402
    COLUMNS,
    D_KEYS,
    IL,
    IL_COMMITTED,
    KEY,
    SCOPE,
    TABLE,
    VA,
    CommittedReadsWorld,
    Generations,
    rows_of,
)

_SCHEMA = TableSchema(
    name=TABLE,
    primary_key=KEY,
    columns=list(COLUMNS),
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    yield tmp_path


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test l3 reads count committed")
    try:
        yield made
    finally:
        await made.close()


def _folds(root: Path, workers: ProcessWorkers) -> DeltaFolds:
    return DeltaFolds(
        root,
        [FoldedTable.of(_SCHEMA, scope=SCOPE)],
        retention="keep",
        copies=NO_COPIES,
        workers=workers,
        commit_gated=True,
    )


def _held(root: Path, scope: str) -> dict[int, int]:
    """the current full's part of ``scope``: geo_id -> votes."""
    manifest = current_full_manifest(root)
    assert manifest is not None
    part = next(part for part in manifest.tables[TABLE].parts if part.scope == scope)
    rows = read_full_part(root, part).to_pylist()
    return {int(row["geo_id"]): int(row["votes"]) for row in rows}


async def test_a_rebuild_from_l3_reads_only_committed_rows_and_is_published_gated(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a commit-gated writer that finds no full (a lost volume) rebuilds IL with a row of the dead write D (a
    rewrite of key 1 or 2, an added key 7-9), lets D's run marker hide A's committed rows, counts D because a later
    commit on the lane passed its version without touching IL, or publishes the table not ``commit_gated`` (its reads
    obey the rule, and no write was open)."""
    world = CommittedReadsWorld(tmp_path)
    await world.history(None)
    started = await world.begin()
    folds = _folds(tmp_path, workers)
    rebuilt = await folds.start(
        world.l3, Generations(f"inc:{world.count}"), changes=world.log, version=started, scopes=world.epochs
    )
    assert rebuilt == (TABLE,)
    assert _held(tmp_path, IL) == IL_COMMITTED, "IL as A committed it: none of D's rows, none hidden by D's marker"
    assert _held(tmp_path, VA) == {1: 3, 2: 1}, "VA as C committed it"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and manifest.tables[TABLE].commit_gated, "built under the rule: flagged gated"
    await folds.close()


async def test_a_lost_log_recovery_reads_only_committed_rows_of_the_keys_changed(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a commit-gated writer's recovery of a lost log (its parts kept, the leftover files' keys read from L3 by
    key) puts a dead write's row into IL's part, reads more than the keys the leftover files name (D's five changed
    keys and VA's one: never IL's part of 2,000 bystanders, never a state's read), or publishes the table not gated.

    The night-size change cost: IL holds 2,003 committed keys; the five D changed are read by one keyed statement
    answering at most those keys' versions that count, and no statement reads a key no leftover file names."""
    publish_full_manifest(tmp_path, term=1, tables={TABLE: FullTable(version="inc:0")})
    world = CommittedReadsWorld(tmp_path)
    started = await world.begin()
    folds = _folds(tmp_path, workers)
    assert (
        await folds.start(world.l3, Generations("inc:0"), changes=world.log, version=started, scopes=world.epochs) == ()
    )
    # the start's own write commits nothing; A, D and C run as later writes of the same writer
    await world.commit(started)
    await world.history(folds)
    assert _held(tmp_path, IL) == IL_COMMITTED, "the gate kept D's share out of IL's part"
    await folds.close()
    # the writer restarts with the epoch log lost: only the leftover files name what the full lacks
    world.log.records.clear()
    world.l3.statements.clear()
    restarted = await world.begin()
    folds = _folds(tmp_path, workers)
    assert await folds.start(
        world.l3, Generations(f"inc:{world.count}"), changes=world.log, version=restarted, scopes=world.epochs
    ) == (TABLE,)
    assert _held(tmp_path, IL) == IL_COMMITTED, "IL recovered with A's rows: D's rewrites and added keys left out"
    reads = world.l3.reads()
    assert reads, "the recovery read L3"
    assert all("source_version" in sql for sql, _, _ in reads), "every read judged the cut"
    assert sum(rows for _, _, rows in reads) <= len(D_KEYS) + 2, "the changed keys' rows alone, never IL's part"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and manifest.tables[TABLE].commit_gated
    await folds.close()


async def test_a_dead_share_whose_floor_aged_past_the_log_recovers_committed_rows_and_never_folds(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if, once a withheld state's floor ages past the log (the dead share keeps IL's part at its old version,
    and the recovery that follows reads L3), the recovery publishes a dead row, or the dead share folds afterwards: a
    later commit that moves another scope, and a round after it, leave IL as A committed it."""
    publish_full_manifest(tmp_path, term=1, tables={TABLE: FullTable(version="inc:0")})
    world = CommittedReadsWorld(tmp_path)
    started = await world.begin()
    folds = _folds(tmp_path, workers)
    await folds.start(world.l3, Generations("inc:0"), changes=world.log, version=started, scopes=world.epochs)
    await world.commit(started)
    await world.history(folds)
    await folds.close()
    # every record up to the full's floor aged out of the log's window
    world.log.records.clear()
    restarted = await world.begin()
    folds = _folds(tmp_path, workers)
    await folds.start(
        world.l3, Generations(f"inc:{world.count}"), changes=world.log, version=restarted, scopes=world.epochs
    )
    assert _held(tmp_path, IL) == IL_COMMITTED
    # a later write moves VA: a round runs, and D's share (IL still withheld) never folds
    await world.touch(restarted, (VA,))
    file, token = world.save(restarted, rows_of("VA", [2], 5))
    folds.committed({TABLE: file}, {TABLE: token}, version=restarted, in_flight_from=restarted)
    folds.settled(await world.commit(restarted))
    await folds.fold_open()
    await folds.wait()
    assert _held(tmp_path, IL) == IL_COMMITTED, "the dead share never folded after the recovery"
    assert _held(tmp_path, VA)[2] == 5
    await folds.close()


def test_the_bound_of_a_withheld_scope_is_its_lane_s_last_commit_not_its_epoch() -> None:
    """Flips if the cut's rule counts a dead write's version because a later commit's epoch is past it: the bound of IL
    is its committed bound (A's), whatever the floor."""
    cut = CountCut(column="state", version="source_version", floor=100, bounds=(("IL", 10),))
    assert not cut.counts("IL", 50) and cut.counts("IL", 10) and cut.counts("VA", 50)
