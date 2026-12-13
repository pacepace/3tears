"""A gated start re-reads the parts it cannot trust (``DeltaFolds``' "A gated start re-reads the parts it cannot
trust"; the owner's rulings of 2026-12-13: "a row counts for a state only once that state committed at the row's own
write", and "a file that cannot be trusted is reloaded from its source by key, or the failure is loud").

Why (reports' dev, 2026-12-13, ``diagnosis-new-writer-copy-standoff``): a gated writer started on a full an older,
ungated writer had published while 37 LSF states were withheld by a dead update. It could not count those states' parts
(the ungated fold had folded the dead update's part-way rows into them), so it never flagged the 11 tables
``commit_gated``; the copy refused that full; and the forecast rescue, the only commit that would have moved the
states, waited for the copy. Nothing moved.

The world (:mod:`committed_reads_world`): one versioned table keyed ``(state, geo_id)``, each row
its write's ``source_version``, in an in-process DuckDB behind a reader naming no dialect, every statement and the rows
it answered kept; the writer's record a real ``ScopeEpochs`` over :mod:`scope_epochs_db`, on the LSF lane. Both are
DuckDB: PostgreSQL's and YugabyteDB's spelling of the same keyed reads is held by the integration suite.

- write A commits IL and VA;
- write D, begun withheld, rewrites IL's keys 1-2 and adds 7-9 (votes 999), and dies (IL withheld at D);
- an ungated fold (an older writer's) folded both, so IL's part holds D's rows, and the full is not flagged.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.unit.collections.committed_reads_world import (  # noqa: E402
    COLUMNS,
    D_KEYS,
    DEAD,
    IL,
    IL_COMMITTED,
    KEY,
    SCOPE,
    TABLE,
    VA,
    BYSTANDERS,
    CommittedReadsWorld,
    Generations,
    rows_of,
)
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.schema_backed import TableSchema  # noqa: E402
from threetears.core.collections.scope_epochs import EpochSnapshot  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    current_full_manifest,
    publish_full_manifest,
    read_full_part,
)
from threetears.core.ddl.row_epoch import row_versions  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.shared_arrow import read_version  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

#: the world's table, declared here: a test module's declarations reach its own tests alone
#: (``threetears.core.testing.declaration_isolation``), so a versioned read of it needs this module's own
_SCHEMA = TableSchema(
    name=TABLE,
    primary_key=KEY,
    columns=list(COLUMNS),
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)
#: the count cut as a read spells it (``CountCut.condition``): a row's write version against its state's bound
_CUT = '"source_version" <= CASE'
_FOLLOWED = FollowedTable(name=TABLE, key=KEY, columns=tuple(_SCHEMA.columns), scope=SCOPE, delta_files=True)


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    yield tmp_path


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test gated start rereads")
    try:
        yield made
    finally:
        await made.close()


def _folds(root: Path, workers: ProcessWorkers, *, gated: bool) -> DeltaFolds:
    return DeltaFolds(
        root,
        [FoldedTable.of(_SCHEMA, scope=SCOPE)],
        retention="keep",
        copies=NO_COPIES,
        workers=workers,
        commit_gated=gated,
    )


def _entry(root: Path) -> FullTable:
    manifest = current_full_manifest(root)
    assert manifest is not None
    return manifest.tables[TABLE]


def _held(root: Path, scope: str) -> dict[int, int]:
    """the current full's part of ``scope``: geo_id -> votes."""
    part = next(part for part in _entry(root).parts if part.scope == scope)
    return {int(row["geo_id"]): int(row["votes"]) for row in read_full_part(root, part).to_pylist()}


def _part_file(root: Path, scope: str) -> tuple[str, ...]:
    """the files a state's part is held in: the same files mean the part was not rewritten."""
    return tuple(next(part for part in _entry(root).parts if part.scope == scope).own_files())


async def _ungated_night(world: CommittedReadsWorld, root: Path, workers: ProcessWorkers) -> None:
    """an older writer's night: A commits IL and VA, D (begun withheld) lands part of IL and dies; its fold, not
    gated, folds every file told, so IL's part holds D's rows and the full is not flagged."""
    publish_full_manifest(root, term=1, tables={TABLE: FullTable(version="inc:0")})
    old = _folds(root, workers, gated=False)
    try:
        a = await world.begin()
        await world.touch(a, (IL, VA))
        file, token = world.save(a, rows_of("IL", [1, 2, 3, *BYSTANDERS], 1) + rows_of("VA", [1, 2], 1))
        old.committed({TABLE: file}, {TABLE: token}, version=a, in_flight_from=a)
        await world.commit(a)
        await old.wait()
        dead = await world.begin(withheld=True)
        await world.touch(dead, (IL,))
        file, token = world.save(dead, rows_of("IL", D_KEYS, DEAD))
        old.committed({TABLE: file}, {TABLE: token}, version=dead, in_flight_from=dead)
        await old.fold_open()  # its last commit before it lets go: every open share folded, the dead one too
        await world.abandon(dead)
    finally:
        await old.close()
    assert DEAD in _held(root, IL).values(), "the case: the older writer folded the dead write's rows into IL"
    assert not _entry(root).commit_gated


async def _gated_start(
    world: CommittedReadsWorld, root: Path, workers: ProcessWorkers, scopes: Any = None
) -> DeltaFolds:
    """the new writer's holding: it begins its write, then starts its gated fold with its record of the held scopes."""
    version = await world.begin()
    folds = _folds(root, workers, gated=True)
    await folds.start(
        world.l3,
        Generations(f"inc:{world.count}"),
        changes=world.log,
        version=version,
        scopes=scopes if scopes is not None else world.epochs,
    )
    await folds.wait()
    return folds


class _Copy:
    """a pod's copy, started from the volume: what it serves of each state."""

    def __init__(self, root: Path, world: CommittedReadsWorld) -> None:
        self.shared = SharedCopy([_FOLLOWED])
        registry = CollectionRegistry()
        registry.follow_generation(TABLE)
        self.follower = CopyFollower(
            registry,
            [_FOLLOWED],
            self.shared.copy,
            world.l3,
            settled=world.epochs.settled,
            generation=Generations(f"inc:{world.count}").current,
            changes=world.log,
            page_size=50_000,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(root, [_FOLLOWED], poll_seconds=0.01),
            drift_workers=COPY_WORKERS,
            queries=self.shared.queries,
        )

    async def __aenter__(self) -> _Copy:
        self.follower.register()
        await self.shared.started()
        await self.follower.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.follower.stop()
        await self.shared.close()

    def votes(self, state: str) -> dict[int, int]:
        current = self.shared.store.current
        assert current is not None
        with read_version(self.shared.store.root, current.name) as mapped:
            rows = mapped.tables[TABLE].to_pylist()
        return {int(row["geo_id"]): int(row["votes"]) for row in rows if row["state"] == state}


async def test_a_gated_start_rereads_the_withheld_states_parts_flags_the_table_and_a_copy_starts(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """The standoff itself. Flips if a gated writer that starts on an ungated full with IL withheld by a dead write
    leaves IL's part holding a row of D (a rewrite of key 1 or 2, an added key 7-9), rewrites or reads VA (not
    withheld), leaves the table unflagged (the copy then refuses it, and the rescue waits for the copy for ever), or a
    copy started from the volume after it serves any row of D."""
    world = CommittedReadsWorld(tmp_path)
    await _ungated_night(world, tmp_path, workers)
    va_before = _part_file(tmp_path, VA)
    world.l3.statements.clear()

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _held(tmp_path, IL) == IL_COMMITTED, "IL's part re-read as A committed it: none of D's rows"
        assert _part_file(tmp_path, VA) == va_before, "VA, not withheld, was rewritten"
        assert _entry(tmp_path).commit_gated, "IL counts under the rule now: the table is flagged"
        reads = world.l3.reads()
        assert reads and all(_CUT in sql for sql, _, _ in reads), "every read judged the cut"
        by_state = _state_reads(reads)
        assert [states for states, _ in by_state] == [("IL",)] * len(by_state), "a state not withheld was read"
        # IL's committed rows, each once, but the row a keyset page reads again to start the next (one a page)
        pages = len(by_state)
        assert len(IL_COMMITTED) <= sum(rows for _, rows in by_state) <= len(IL_COMMITTED) + pages
        assert len(by_state) == len(reads), "a read beside IL's by state: a leftover file listed and read"
    finally:
        await folds.close()

    async with _Copy(tmp_path, world) as copy:
        await copy.follower.catch_up()
        assert copy.votes("IL") == IL_COMMITTED, "the copy serves a row of a write that never committed IL"
        assert copy.votes("VA") == {1: 1, 2: 1}


async def test_a_second_gated_start_reads_nothing(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a gated writer's start reads L3 again once every table is flagged (IL still withheld: no rescue ran):
    the re-read runs once, never at every start."""
    world = CommittedReadsWorld(tmp_path)
    await _ungated_night(world, tmp_path, workers)
    await (await _gated_start(world, tmp_path, workers)).close()
    assert _entry(tmp_path).commit_gated
    parts = _entry(tmp_path).parts
    world.l3.statements.clear()

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert world.l3.reads() == [], "a start on a flagged full read L3"
        assert _entry(tmp_path).parts == parts and _entry(tmp_path).commit_gated
    finally:
        await folds.close()


async def test_a_gated_start_rereads_with_the_epoch_log_lost_and_no_copy(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the re-read needs the epoch log's records (dev's log was lost, 2026-12-13) or a copy: with no record
    of any write left, the start still re-reads IL by state, keeps D's rows out and flags the table."""
    world = CommittedReadsWorld(tmp_path)
    await _ungated_night(world, tmp_path, workers)
    world.log.records.clear()
    world.count += 3  # the log's head moved past records no longer held: the walk from the full finds none
    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _held(tmp_path, IL) == IL_COMMITTED
        assert _entry(tmp_path).commit_gated
    finally:
        await folds.close()


class _TouchedDuringTheReread:
    """the writer's record; once the start has read it, a write of this writer touches IL (its rows may be in the
    re-read) before the record is read again."""

    def __init__(self, world: CommittedReadsWorld) -> None:
        self.world = world
        self.reads = 0

    async def held(self) -> EpochSnapshot:
        self.reads += 1
        if self.reads == 2:
            version = await self.world.begin()
            await self.world.touch(version, (IL,))
        return await self.world.epochs.held()


async def test_a_state_a_write_touched_during_the_reread_stays_unvouched(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the table is flagged though a write touched IL while its part was re-read: the cut counts an open
    write's rows (it may still die), so the part may hold them; IL must stay unvouched, and a copy refused, until a
    commit moves it."""
    world = CommittedReadsWorld(tmp_path)
    await _ungated_night(world, tmp_path, workers)
    scopes = _TouchedDuringTheReread(world)
    folds = await _gated_start(world, tmp_path, workers, scopes=scopes)
    try:
        assert scopes.reads == 2, "the record was read again after the re-read"
        assert DEAD not in _held(tmp_path, IL).values()
        assert not _entry(tmp_path).commit_gated, "flagged though a write touched IL during its re-read"
    finally:
        await folds.close()


_ROWS_A_STATE = 3


def _state_reads(reads: list[tuple[str, tuple[Any, ...], int]]) -> list[tuple[tuple[str, ...], int]]:
    """the reads led by the state (``_state_rows``'s keyset pages): the states each names, and the rows it answered."""
    return [(tuple(params[0]), rows) for sql, params, rows in reads if '"state" = ANY($1::text[])' in sql]


async def _night_of(
    world: CommittedReadsWorld, root: Path, workers: ProcessWorkers, states: int, withheld: int
) -> None:
    """night size: ``states`` states committed by one write, then a dead write begun withheld rewriting ``withheld`` of
    them, both folded by an ungated writer."""
    publish_full_manifest(root, term=1, tables={TABLE: FullTable(version="inc:0")})
    names = [f"S{index:05d}" for index in range(states)]
    old = _folds(root, workers, gated=False)
    try:
        a = await world.begin()
        await world.touch(a, [f"state:{name}" for name in names])
        rows = [row for name in names for row in rows_of(name, range(_ROWS_A_STATE), 1)]
        file, token = world.save(a, rows)
        old.committed({TABLE: file}, {TABLE: token}, version=a, in_flight_from=a)
        await world.commit(a)
        await old.wait()
        dead = await world.begin(withheld=True)
        await world.touch(dead, [f"state:{name}" for name in names[:withheld]])
        rows = [row for name in names[:withheld] for row in rows_of(name, range(_ROWS_A_STATE), DEAD)]
        file, token = world.save(dead, rows)
        old.committed({TABLE: file}, {TABLE: token}, version=dead, in_flight_from=dead)
        await old.fold_open()  # its last commit before it lets go: every open share folded, the dead one too
        await world.abandon(dead)
    finally:
        await old.close()


@pytest.mark.parametrize("withheld", [37])
async def test_the_reread_reads_the_withheld_states_rows_alone_one_state_at_a_time(
    tmp_path: Path, workers: ProcessWorkers, withheld: int
) -> None:
    """Flips if the re-read's rows grow with the table rather than the states withheld (night size: 37 states of a
    table withheld on dev, 2026-12-13, among thousands of states), or reads more than one state's rows in a statement
    (one state's part held at a time). The rows read: each withheld state's committed rows, nothing more."""
    seen: list[int] = []
    for states in (1_000, 3_000):
        root = tmp_path / str(states)
        root.mkdir()
        world = CommittedReadsWorld(root)
        await _night_of(world, root, workers, states, withheld)
        world.l3.statements.clear()
        folds = _folds(root, workers, gated=True)
        version = await world.begin()
        await folds.start(
            world.l3,
            Generations(f"inc:{world.count}"),
            changes=world.log,
            version=version,
            scopes=world.epochs,
        )
        await folds.wait()
        await folds.close()
        reads = world.l3.reads()
        by_state = _state_reads(reads)
        assert all(len(states) == 1 for states, _ in by_state), "a statement read more than one state's part"
        assert len({states for states, _ in by_state}) == withheld, "a state not withheld was read"
        assert len(by_state) == len(reads), "a read beside the withheld states': a leftover file listed and read"
        seen.append(sum(rows for _, rows in by_state))
        manifest = current_full_manifest(root)
        assert manifest is not None and manifest.tables[TABLE].commit_gated
        dead = [
            part.scope
            for part in manifest.tables[TABLE].parts
            if DEAD in read_full_part(root, part).column("votes").to_pylist()
        ][:3]
        assert not dead, f"a part still holds the dead write's rows: {dead}"
    assert seen == [withheld * _ROWS_A_STATE] * 2, f"the rows read grew with the table: {seen}"
