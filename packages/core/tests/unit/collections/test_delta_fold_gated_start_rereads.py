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

import asyncio
from collections.abc import AsyncIterator, Iterator, Sequence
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
from threetears.core.collections.copy_follower import (  # noqa: E402
    CopyFollower,
    FollowedTable,
    UngatedFullRefusedError,
)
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
from threetears.core.ddl.run_markers import run_marker_insert_sql, table_reset_marker_sql  # noqa: E402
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


def _parts_holding(root: Path, parts: Sequence[Any], votes: int) -> list[str]:
    """the scopes of the parts whose ``votes`` column holds ``votes``; reads every part's file, so run off the loop."""
    return [part.scope for part in parts if votes in read_full_part(root, part).column("votes").to_pylist()]


def _held(root: Path, scope: str) -> dict[int, int]:
    """the current full's part of ``scope``: geo_id -> votes; empty when the full holds no part of it."""
    part = next((part for part in _entry(root).parts if part.scope == scope), None)
    if part is None:
        return {}
    return {int(row["geo_id"]): int(row["votes"]) for row in read_full_part(root, part).to_pylist()}


def _part_file(root: Path, scope: str) -> tuple[str, ...]:
    """the files a state's part is held in: the same files mean the part was not rewritten."""
    return tuple(next(part for part in _entry(root).parts if part.scope == scope).own_files())


async def _ungated_night(
    world: CommittedReadsWorld, root: Path, workers: ProcessWorkers, *, unstamped_clear: str | None = None
) -> None:
    """an older writer's night: A commits IL and VA, D (begun withheld) lands part of IL and dies; its fold, not
    gated, folds every file told, so IL's part holds D's rows and the full is not flagged. ``unstamped_clear``: D's
    load first clears, in L3, IL's whole prefix (``"run"``: a run marker) or the whole table (``"reset"``: a table
    reset) naming no write version, as a writer before the expand step wrote its markers."""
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
        if unstamped_clear is not None:
            world.l3.epoch += 1
            if unstamped_clear == "run":
                world.l3.db.execute(run_marker_insert_sql(["text"], 0), [TABLE, world.l3.epoch, "IL"])
            else:
                world.l3.db.execute(table_reset_marker_sql(), [TABLE, world.l3.epoch])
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
        assert await asyncio.to_thread(copy.votes, "IL") == IL_COMMITTED, (
            "the copy serves a row of a write that never committed IL"
        )
        assert await asyncio.to_thread(copy.votes, "VA") == {1: 1, 2: 1}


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


@pytest.mark.parametrize("unstamped_clear", ["run", "reset"])
async def test_a_dead_write_s_unstamped_clear_never_empties_the_committed_rows_of_its_state(
    tmp_path: Path, workers: ProcessWorkers, unstamped_clear: str
) -> None:
    """reports' night of dev, 2026-12-13: the dead forecast update was an older writer's, whose run markers carry no
    write version (written before the expand step added the column: NULL, which the cut counts). Its load cleared IL's
    prefix before landing its rows. Flips if the gated start's re-read lets that unstamped clear hide A's committed rows
    and publishes IL's part short or empty as counted (the table flagged), or rewrites IL's part on that guess at all:
    no reader can tell the clear from a committed one, so IL is never read, its part stays exactly as it was, IL stays
    unvouched, and a copy refuses the table, loudly."""
    world = CommittedReadsWorld(tmp_path)
    await _ungated_night(world, tmp_path, workers, unstamped_clear=unstamped_clear)
    il_before, va_before = _part_file(tmp_path, IL), _part_file(tmp_path, VA)
    world.l3.statements.clear()

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert not _entry(tmp_path).commit_gated, "IL counted on a guess: the table was flagged"
        assert _part_file(tmp_path, IL) == il_before, "IL's part was rewritten from a read the dead clear emptied"
        assert _part_file(tmp_path, VA) == va_before, "VA, not withheld, was rewritten"
        assert not [sql for sql, _, _ in world.l3.reads() if '"votes"' in sql], (
            "IL's rows were read though no read of them can be counted (the doubt reads its stamps and versions alone)"
        )
    finally:
        await folds.close()

    with pytest.raises(UngatedFullRefusedError):
        async with _Copy(tmp_path, world):
            pass


async def test_an_older_writer_s_committed_clear_before_the_state_s_last_commit_still_counts(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if an unstamped clear that counted (an older writer's committed clear of IL's runs, before A rewrote IL) is
    doubted: every state with any history would then be refused for ever. A's rows, stamped after the clear, show it
    came before the state's last commit, so IL is re-read as A committed it, the cleared rows stay hidden, and the table
    is flagged."""
    world = CommittedReadsWorld(tmp_path)
    p = await world.begin()
    await world.touch(p, (IL,))
    world.l3.write([{"state": "IL", "geo_id": 50, "votes": 7, "source_version": p}], p)
    await world.commit(p)
    world.l3.epoch += 1
    world.l3.db.execute(run_marker_insert_sql(["text"], 0), [TABLE, world.l3.epoch, "IL"])
    await _ungated_night(world, tmp_path, workers)

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _held(tmp_path, IL) == IL_COMMITTED, "IL re-read as A committed it, the old cleared row hidden"
        assert _entry(tmp_path).commit_gated
    finally:
        await folds.close()

    async with _Copy(tmp_path, world) as copy:
        await copy.follower.catch_up()
        assert await asyncio.to_thread(copy.votes, "IL") == IL_COMMITTED


OH = "state:OH"
#: OH's rows A committed: a state the dead write touched with no unstamped clear
OH_COMMITTED = {1: 4, 2: 4, 3: 4}
#: every key of IL the rescue rewrites: every one A or D wrote
_RESCUED = sorted({1, 2, 3, *BYSTANDERS, *D_KEYS})


async def test_only_the_states_an_unstamped_clear_may_have_emptied_stay_unvouched(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if one state's unstamped clear keeps the clean withheld states from being re-read and counted: D touched
    IL (its load cleared IL with no write version first) and OH (no clear). OH is re-read as A committed it and counts;
    IL's part is left as it was and stays unvouched, so the table is unflagged; once the rescue commits IL, nothing
    else holds the table back and it is flagged, with every row of OH and IL served as committed."""
    world = CommittedReadsWorld(tmp_path)
    publish_full_manifest(tmp_path, term=1, tables={TABLE: FullTable(version="inc:0")})
    old = _folds(tmp_path, workers, gated=False)
    try:
        a = await world.begin()
        await world.touch(a, (IL, OH))
        file, token = world.save(a, rows_of("IL", [1, 2, 3, *BYSTANDERS], 1) + rows_of("OH", [1, 2, 3], 4))
        old.committed({TABLE: file}, {TABLE: token}, version=a, in_flight_from=a)
        await world.commit(a)
        await old.wait()
        dead = await world.begin(withheld=True)
        await world.touch(dead, (IL, OH))
        world.l3.epoch += 1
        world.l3.db.execute(run_marker_insert_sql(["text"], 0), [TABLE, world.l3.epoch, "IL"])
        file, token = world.save(dead, rows_of("IL", D_KEYS, DEAD) + rows_of("OH", [1, 9], DEAD))
        old.committed({TABLE: file}, {TABLE: token}, version=dead, in_flight_from=dead)
        await old.fold_open()
        await world.abandon(dead)
    finally:
        await old.close()
    il_before = _part_file(tmp_path, IL)

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _held(tmp_path, OH) == OH_COMMITTED, "OH, with no unstamped clear, was not re-read as A committed it"
        assert _part_file(tmp_path, IL) == il_before, "IL's part was rewritten on a guess"
        assert not _entry(tmp_path).commit_gated, "flagged with IL counted on a guess"

        rescue = await world.begin(withheld=True)
        await world.touch(rescue, (IL,))
        file, token = world.save(rescue, rows_of("IL", _RESCUED, 5))
        folds.committed({TABLE: file}, {TABLE: token}, version=rescue, in_flight_from=rescue)
        folds.settled(await world.commit(rescue))
        await folds.wait()
        assert _entry(tmp_path).commit_gated, "OH was never counted: the table stays unflagged after IL's rescue"
    finally:
        await folds.close()

    async with _Copy(tmp_path, world) as copy:
        await copy.follower.catch_up()
        assert await asyncio.to_thread(copy.votes, "OH") == OH_COMMITTED
        assert await asyncio.to_thread(copy.votes, "IL") == dict.fromkeys(_RESCUED, 5), (
            "IL served other than as the rescue committed it"
        )


@pytest.mark.parametrize("unstamped_clear", [False, True])
async def test_a_rebuild_leaves_a_state_an_unstamped_clear_may_have_emptied_unvouched(
    tmp_path: Path, workers: ProcessWorkers, unstamped_clear: bool
) -> None:
    """The rebuild from L3 reads under the same cut. Flips if a gated writer with no full on the volume rebuilds the
    table while IL is withheld by a dead write that cleared IL with no write version, and publishes it flagged (IL's
    part then empty, served as counted); or, with no such clear, does not publish IL as A committed it, flagged."""
    world = CommittedReadsWorld(tmp_path)
    a = await world.begin()
    await world.touch(a, (IL, VA))
    world.save(a, rows_of("IL", [1, 2, 3, *BYSTANDERS], 1) + rows_of("VA", [1, 2], 1))
    await world.commit(a)
    dead = await world.begin(withheld=True)
    await world.touch(dead, (IL,))
    if unstamped_clear:
        world.l3.epoch += 1
        world.l3.db.execute(run_marker_insert_sql(["text"], 0), [TABLE, world.l3.epoch, "IL"])
    world.save(dead, rows_of("IL", D_KEYS, DEAD))
    await world.abandon(dead)

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert DEAD not in _held(tmp_path, IL).values()
        if unstamped_clear:
            assert not _entry(tmp_path).commit_gated, "rebuilt and flagged with IL read under a dead write's clear"
        else:
            assert _held(tmp_path, IL) == IL_COMMITTED
            assert _entry(tmp_path).commit_gated
    finally:
        await folds.close()
    if unstamped_clear:
        with pytest.raises(UngatedFullRefusedError):
            async with _Copy(tmp_path, world):
                pass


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
        # the reads of a state's own markers (the reads of its rows name the markers too, joined)
        markers = [params for sql, params, _ in world.l3.statements if 'FROM "threetears_run_markers" AS t' in sql]
        assert sorted(params[1][0] for params in markers) == [f"S{index:05d}" for index in range(withheld)], (
            "the unstamped clears were looked for beyond the withheld states, or more than once a state"
        )
        manifest = current_full_manifest(root)
        assert manifest is not None and manifest.tables[TABLE].commit_gated
        # every part is read: a file read each, so off the loop, as the code under test reads them
        dead = (await asyncio.to_thread(_parts_holding, root, manifest.tables[TABLE].parts, DEAD))[:3]
        assert not dead, f"a part still holds the dead write's rows: {dead}"
    assert seen == [withheld * _ROWS_A_STATE] * 2, f"the rows read grew with the table: {seen}"


# -- an operator's reset is never a doubtful clear (the owner's ruling of 2026-12-14) --------------------------------
#
# reports' dev, 2026-12-14 (``diagnosis-reset-leaves-states-withheld``): a set reset emptied the tables through the hub,
# whose truncate wrote each table's reset marker with no write version. With the rows gone no committed row was newer
# than it, so every state withheld at that moment was doubted for ever, and the copy refused the tables. The reset
# counts for every state, so a read hides each version older than it: what a state holds after it is what was written
# after it, and an unstamped clear older than it hid nothing a read still reads.


@pytest.mark.parametrize("recreate", [False, True], ids=["truncate", "recreate"])
async def test_an_operator_reset_leaves_no_withheld_state_doubted(
    tmp_path: Path, workers: ProcessWorkers, recreate: bool
) -> None:
    """Flips if, with IL withheld by a dead write, an operator's truncate of the table (or a table-list upgrade that
    recreates it) leaves IL doubted: its part left unvouched, the table unflagged and a copy refused for ever. IL is
    re-read under the cut (nothing is left of it), the table is flagged, and a copy starts serving IL empty."""
    world = CommittedReadsWorld(tmp_path)
    await _ungated_night(world, tmp_path, workers)
    await world.l3.operator_reset(recreate=recreate)
    world.l3.statements.clear()

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _entry(tmp_path).commit_gated, "IL doubted after an operator's reset: the table was left unflagged"
        assert _held(tmp_path, IL) == {}, "IL's part holds rows the operator's reset removed"
        by_state = _state_reads(world.l3.reads())
        assert [states for states, _ in by_state] == [("IL",)] * len(by_state), "a state not withheld was read"
        assert len(by_state) == len(world.l3.reads()), "a read of the table not by state"
    finally:
        await folds.close()

    async with _Copy(tmp_path, world) as copy:
        await copy.follower.catch_up()
        assert await asyncio.to_thread(copy.votes, "IL") == {}


@pytest.mark.parametrize("recreate", [False, True], ids=["truncate", "recreate"])
async def test_a_rebuild_after_an_operator_reset_counts_the_withheld_states(
    tmp_path: Path, workers: ProcessWorkers, recreate: bool
) -> None:
    """The night itself: the reset emptied the tables and the volume, so the gated writer rebuilds from L3 with IL
    still withheld by a dead write. Flips if IL is doubted (the rebuild published unflagged, the copy refusing it), or
    if the rebuild serves a row the reset removed."""
    world = CommittedReadsWorld(tmp_path)
    a = await world.begin()
    await world.touch(a, (IL, VA))
    world.save(a, rows_of("IL", [1, 2, 3, *BYSTANDERS], 1) + rows_of("VA", [1, 2], 1))
    await world.commit(a)
    dead = await world.begin(withheld=True)
    await world.touch(dead, (IL,))
    world.save(dead, rows_of("IL", D_KEYS, DEAD))
    await world.abandon(dead)
    await world.l3.operator_reset(recreate=recreate)

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _entry(tmp_path).commit_gated, "IL doubted after an operator's reset: the rebuild published unflagged"
        assert _held(tmp_path, IL) == {} and _held(tmp_path, VA) == {}
    finally:
        await folds.close()
    async with _Copy(tmp_path, world) as copy:
        await copy.follower.catch_up()
        assert await asyncio.to_thread(copy.votes, "IL") == {}


async def test_rows_a_write_committed_after_an_operator_reset_count(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the rows a write committed after the reset are not what IL holds once a later dead write withholds it
    again: P's rows count, the dead write's never, the table is flagged."""
    world = CommittedReadsWorld(tmp_path)
    a = await world.begin()
    await world.touch(a, (IL,))
    world.save(a, rows_of("IL", [1, 2, 3], 1))
    await world.commit(a)
    await world.l3.operator_reset()
    p = await world.begin()
    await world.touch(p, (IL,))
    world.save(p, rows_of("IL", [1, 2], 6))
    await world.commit(p)
    dead = await world.begin(withheld=True)
    await world.touch(dead, (IL,))
    world.save(dead, rows_of("IL", D_KEYS, DEAD))
    await world.abandon(dead)

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _held(tmp_path, IL) == {1: 6, 2: 6}, "IL other than as P committed it after the reset"
        assert _entry(tmp_path).commit_gated
    finally:
        await folds.close()
    async with _Copy(tmp_path, world) as copy:
        await copy.follower.catch_up()
        assert await asyncio.to_thread(copy.votes, "IL") == {1: 6, 2: 6}


@pytest.mark.parametrize("unstamped_clear", ["run", "reset"])
async def test_an_unstamped_clear_older_than_an_operator_reset_is_no_doubt(
    tmp_path: Path, workers: ProcessWorkers, unstamped_clear: str
) -> None:
    """Flips if a dead write's clear with no write version (a run marker of IL, or a table reset), written before an
    operator's reset of the table, still doubts IL: the reset hides every row older than it, so the clear hid nothing
    a read still reads. IL is re-read (nothing is left of it), the table is flagged and a copy starts."""
    world = CommittedReadsWorld(tmp_path)
    await _ungated_night(world, tmp_path, workers, unstamped_clear=unstamped_clear)
    await world.l3.operator_reset()

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert _entry(tmp_path).commit_gated, "a clear older than the operator's reset still doubts IL"
        assert _held(tmp_path, IL) == {}
    finally:
        await folds.close()
    async with _Copy(tmp_path, world) as copy:
        await copy.follower.catch_up()
        assert await asyncio.to_thread(copy.votes, "IL") == {}


@pytest.mark.parametrize("unstamped_clear", ["run", "reset"])
async def test_an_unstamped_clear_newer_than_an_operator_reset_still_doubts(
    tmp_path: Path, workers: ProcessWorkers, unstamped_clear: str
) -> None:
    """Flips if a dead write's clear with no write version written AFTER an operator's reset stops doubting IL: P
    committed IL after the reset, then D, withheld, cleared IL with no write version and died. Nothing tells D's clear
    from a committed one, so IL stays unvouched, the table unflagged, and a copy refuses it, exactly as with no
    reset."""
    world = CommittedReadsWorld(tmp_path)
    a = await world.begin()
    await world.touch(a, (IL, VA))
    world.save(a, rows_of("IL", [1, 2, 3], 1) + rows_of("VA", [1, 2], 1))
    await world.commit(a)
    await world.l3.operator_reset()
    p = await world.begin()
    await world.touch(p, (IL,))
    world.save(p, rows_of("IL", [1, 2], 6))
    await world.commit(p)
    dead = await world.begin(withheld=True)
    await world.touch(dead, (IL,))
    world.l3.epoch += 1
    if unstamped_clear == "run":
        world.l3.db.execute(run_marker_insert_sql(["text"], 0), [TABLE, world.l3.epoch, "IL"])
    else:
        world.l3.db.execute(table_reset_marker_sql(), [TABLE, world.l3.epoch])
    world.save(dead, rows_of("IL", D_KEYS, DEAD))
    await world.abandon(dead)

    folds = await _gated_start(world, tmp_path, workers)
    try:
        assert DEAD not in _held(tmp_path, IL).values()
        assert not _entry(tmp_path).commit_gated, "flagged with IL read under a dead write's clear newer than the reset"
    finally:
        await folds.close()
    with pytest.raises(UngatedFullRefusedError):
        async with _Copy(tmp_path, world):
            pass


@pytest.mark.parametrize("states", [50, 150])
async def test_an_operator_reset_adds_no_read_and_every_read_stays_by_state(
    tmp_path: Path, workers: ProcessWorkers, states: int
) -> None:
    """Flips if judging an operator's reset reads anything beyond what a night with no clear at all reads: each withheld
    state's own markers once, its rows by state, the same statements at every table size (37 withheld, as on dev's
    night). Each withheld state has an unstamped clear older than the reset, which is no doubt. Sizes kept small: the
    statements counted do not depend on them (the night-size read above holds the rows at 1,000 and 3,000 states)."""
    withheld = 37
    counts: list[int] = []
    for reset in (False, True):
        root = tmp_path / f"{states}-{reset}"
        root.mkdir()
        world = CommittedReadsWorld(root)
        await _night_of(world, root, workers, states, withheld)
        names = [f"S{index:05d}" for index in range(withheld)]
        if reset:
            for name in names:
                world.l3.epoch += 1
                world.l3.db.execute(run_marker_insert_sql(["text"], 0), [TABLE, world.l3.epoch, name])
            await world.l3.operator_reset()
        world.l3.statements.clear()
        folds = await _gated_start(world, root, workers)
        await folds.close()
        reads = world.l3.reads()
        by_state = _state_reads(reads)
        assert all(len(read) == 1 for read, _ in by_state), "a statement read more than one state's part"
        assert len({read for read, _ in by_state}) == withheld, "a state not withheld was read"
        assert len(by_state) == len(reads), "a read of the table not by state"
        markers = [params for sql, params, _ in world.l3.statements if 'FROM "threetears_run_markers" AS t' in sql]
        assert sorted(params[1][0] for params in markers) == names, "markers read beyond the withheld states"
        assert _entry(root).commit_gated
        if reset:
            assert sum(rows for _, rows in by_state) == 0, "a row the reset removed was read"
        counts.append(len(world.l3.statements))
    assert counts[0] == counts[1], f"the reset changed the statements a start issues: {counts}"
