"""A commit-gated fold: a state's share of a write folds only once that write committed the state (``DeltaFolds``'
"A share folds only once its write committed the state"; the owner's ruling of 2026-12-13, design A of
``design-dead-write-rows-stay-out``).

Why (reports' dev, 2026-12-13): the writer tells its fold each landed data transaction's file while the write is still
open. An LSF update died part way, its state stayed withheld, and a fold round had already put its part-way rows into
the state's part; a copy started from the volume served them under the state's last committed epoch.

The world: one table keyed ``(state, run_id, geo_id)``, each write a run of one or more states, its file named by its
write's version as a writer names it (decision 53). The running fold is told commits and their settled scopes by hand;
the restarted fold reads a real writer's record (``ScopeEpochs`` over :mod:`scope_epochs_db`, every statement and row
counted) and re-learns its files from the epoch log. L3 is never read for rows.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.scope_epochs import ScopeEpochs, WriterLease  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    current_full_manifest,
    publish_full_manifest,
    read_full_part,
)
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb  # noqa: E402

_TABLE = "lsf"
_KEY = ("state", "run_id", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="run_id", column_type=BIGINT_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_TYPES = rail_arrow_types(_COLUMNS)
_SCHEMA = pa.schema(list(_TYPES.items()))
_NAMES = list(_SCHEMA.names)
_WRITER_SCHEMA = TableSchema(
    name=_TABLE, primary_key=_KEY, columns=list(_COLUMNS), l1_eviction=TEST_L1_TABLE, delta_files=True
)
_ROWS = 20
#: the votes of a write that never committed its state
_DEAD = 999
_LSF = "lsf"
_AP = "ap"
_VA, _IL = "state:VA", "state:IL"


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    yield tmp_path


def _run(state: str, run: int, votes: int) -> Any:
    """a run's rows of a state, each key once."""
    return pa.table(
        {
            "state": pa.array([state] * _ROWS, pa.string()),
            "run_id": pa.array([run] * _ROWS, pa.int64()),
            "geo_id": pa.array(range(_ROWS), pa.int64()),
            "votes": pa.array([votes] * _ROWS, pa.int64()),
        }
    ).cast(_SCHEMA)


def _saved(volume: Path, version: int, name: str, *runs: Any) -> str:
    """a data transaction's delta file of ``runs``, named by its write's version as a writer names it."""
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.arrow(pa.concat_tables(runs), _NAMES)
    return write_delta_file(volume, delta, versioned_write_id(version, name))


class _Log:
    """the table's write generation and its change records, one a data transaction."""

    def __init__(self) -> None:
        self.count = 1
        self.records: dict[str, EpochChange] = {}

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a fold advances no generation")

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def load(self, file: str) -> str:
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(table=_TABLE, token=token, whole_table=True, delta_file=file)
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _NoL3:
    """the writer's L3 for rows: never read (the full holds the table, the log is whole)."""

    def __init__(self) -> None:
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return []


class _Counted:
    """the epochs table's pool, every statement and row it answers counted."""

    def __init__(self, db: EpochsDb) -> None:
        self._pool = db.pool
        self.statements = 0
        self.rows = 0

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(sql, *params)
        self.statements += 1
        self.rows += len(rows)
        return rows

    def acquire(self) -> Any:
        return self._pool.acquire()


class _CountedCollection(EpochsCollection):
    def __init__(self, db: EpochsDb) -> None:
        super().__init__(db)
        self.counted = _Counted(db)
        self.required_l3_pool = self.counted  # type: ignore[assignment]


class _Lease:
    """the writers' lease: held while a test says."""

    def __init__(self) -> None:
        self.held_keys: set[str] = {"writer"}

    async def held(self, key: str) -> str | None:
        return "pod-a" if key in self.held_keys else None


def _epochs(db: EpochsDb, lease: _Lease) -> ScopeEpochs:
    """a writer's record, as reports' pod declares it: two lanes under one lease."""
    return ScopeEpochs(
        EpochsCollection(db),  # type: ignore[arg-type]
        lanes=(_AP, _LSF),
        writer=WriterLease(lease, "writer"),  # type: ignore[arg-type]
    )


def _counted_epochs(db: EpochsDb) -> tuple[ScopeEpochs, _Counted]:
    """a new process's record, never read before: what a restarted writer's fold reads."""
    collection = _CountedCollection(db)
    return ScopeEpochs(collection, lanes=(_AP, _LSF)), collection.counted  # type: ignore[arg-type]


async def _begin(db: EpochsDb, epochs: ScopeEpochs, lane: str, *, withheld: bool = False) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane, withheld=withheld)
    raise AssertionError("the caller's transaction swallowed what begin raised")


async def _touch(db: EpochsDb, epochs: ScopeEpochs, version: int, scopes: Sequence[str], lane: str) -> None:
    conn = db.connection()
    async with CallerTransaction(conn):
        await epochs.touch(version, scopes, conn=conn, lane=lane)


async def _commit(db: EpochsDb, epochs: ScopeEpochs, version: int, lane: str, *, withheld: Sequence[str] = ()) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.commit(version, (), conn=conn, lane=lane, withheld=withheld)
    raise AssertionError("the caller's transaction swallowed what commit raised")


def _gated(volume: Path, workers: ProcessWorkers) -> DeltaFolds:
    return DeltaFolds(
        volume,
        [FoldedTable.of(_WRITER_SCHEMA, scope=("state", "state:"))],
        retention="keep",
        workers=workers,
        commit_gated=True,
    )


def _entry(volume: Path) -> FullTable:
    manifest = current_full_manifest(volume)
    assert manifest is not None
    return manifest.tables[_TABLE]


def _votes(volume: Path, scope: str) -> list[int] | None:
    """the votes a state's part holds, sorted; None when the full holds no part of it."""
    part = next((p for p in _entry(volume).parts if p.scope == scope), None)
    if part is None:
        return None
    return sorted(read_full_part(volume, part).column("votes").to_pylist())


def _empty_full(volume: Path, log: _Log) -> None:
    publish_full_manifest(volume, term=1, tables={_TABLE: FullTable(version=f"inc:{log.count}")})


@pytest.fixture
async def workers() -> Any:
    pool = ProcessWorkers(workers=1, name="test commit gate")
    try:
        yield pool
    finally:
        await pool.close()


async def test_a_share_of_an_open_write_is_not_folded_until_its_write_commits_the_state(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if a gated fold folds a state's share of a write before the writer says that write committed the state
    (``settled``), or never folds it once it has: a part would hold rows of a write still running, which may die."""
    log = _Log()
    await asyncio.to_thread(_empty_full, _volume, log)
    folds = _gated(_volume, workers)
    try:
        va = await asyncio.to_thread(_saved, _volume, 2, "va", _run("VA", 1, 10))
        folds.committed({_TABLE: va}, {_TABLE: log.load(va)}, version=2, in_flight_from=2)
        folds.settled({_VA: 2})
        await folds.wait()
        il = await asyncio.to_thread(_saved, _volume, 3, "il", _run("IL", 1, 30))
        folds.committed({_TABLE: il}, {_TABLE: log.load(il)}, version=3, in_flight_from=3)
        await folds.wait()
        # another lane's write commits while IL's write runs: a full is published, IL's share still out
        va2 = await asyncio.to_thread(_saved, _volume, 4, "va2", _run("VA", 2, 11))
        folds.committed({_TABLE: va2}, {_TABLE: log.load(va2)}, version=4, in_flight_from=3)
        folds.settled({_VA: 4})
        await folds.wait()
        assert _votes(_volume, _VA) == [10] * _ROWS + [11] * _ROWS
        # IL's first write is still open: its part (an empty one, so a copy walks the log from before IL's record)
        # holds no row of it
        assert not _votes(_volume, _IL), "a share of a write still open was folded"
        assert not _entry(_volume).covers(il) and il in folds.unfolded

        folds.settled({_IL: 5})  # IL's write commits, at the epoch the lanes' counter gave it
        await folds.wait()
        assert _votes(_volume, _IL) == [30] * _ROWS, "the share did not fold once its write committed the state"
    finally:
        await folds.close()


async def test_a_dead_writes_share_is_listed_open_and_never_folded_after_an_abandon(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if an abandoned write's share is folded (an abandon tells the fold nothing), or a full claims its file
    folded: a copy started from that full would serve, or skip, rows of a write that never committed its state."""
    log = _Log()
    await asyncio.to_thread(_empty_full, _volume, log)
    folds = _gated(_volume, workers)
    try:
        va = await asyncio.to_thread(_saved, _volume, 2, "va", _run("VA", 1, 10))
        folds.committed({_TABLE: va}, {_TABLE: log.load(va)}, version=2, in_flight_from=2)
        folds.settled({_VA: 2})
        il = await asyncio.to_thread(_saved, _volume, 3, "il", _run("IL", 1, 20))
        folds.committed({_TABLE: il}, {_TABLE: log.load(il)}, version=3, in_flight_from=3)
        folds.settled({_IL: 3})
        await folds.wait()
        # the dead write: its IL rows landed, then it was abandoned withheld
        dead = await asyncio.to_thread(_saved, _volume, 4, "il2", _run("IL", 2, _DEAD))
        folds.committed({_TABLE: dead}, {_TABLE: log.load(dead)}, version=4, in_flight_from=4)
        await folds.wait()
        for version in (5, 6):
            va_next = await asyncio.to_thread(_saved, _volume, version, f"va{version}", _run("VA", version, version))
            folds.committed({_TABLE: va_next}, {_TABLE: log.load(va_next)}, version=version, in_flight_from=version)
            folds.settled({_VA: version})
            await folds.wait()
            entry = _entry(_volume)
            assert _DEAD not in (_votes(_volume, _IL) or []), "a dead write's rows were folded into its state's part"
            assert dead in entry.open and not entry.covers(dead), "the full claims the dead write's file folded"
            assert _va_runs_through(_volume, version), "the gate held back a state whose writes committed"
    finally:
        await folds.close()


def _va_runs_through(volume: Path, upto: int) -> bool:
    """whether VA's part holds run 1 and each later VA run through ``upto``: the gate held back IL alone."""
    held = _votes(volume, _VA) or []
    return held == sorted([10] * _ROWS + [v for v in range(5, upto + 1) for _ in range(_ROWS)])


async def _committed_va_il(db: EpochsDb, writer: ScopeEpochs, volume: Path, log: _Log, lane: str) -> None:
    """run 1 of VA and IL, one write committed whole: one file, one record."""
    version = await _begin(db, writer, lane)
    await _touch(db, writer, version, (_VA, _IL), lane)
    file = await asyncio.to_thread(_saved, volume, version, "run1", _run("VA", 1, 10), _run("IL", 1, 20))
    log.load(file)
    await _commit(db, writer, version, lane)


async def _restarted(
    volume: Path, workers: ProcessWorkers, db: EpochsDb, lease: _Lease, log: _Log
) -> tuple[DeltaFolds, _Counted, _NoL3, int]:
    """a new writer's holding: it begins its write (abandoning the write its predecessor left), then starts its fold,
    which re-learns every file since the full from the log and reads the writer's record of the held scopes."""
    version = await _begin(db, _epochs(db, lease), _LSF)
    scopes, counted = _counted_epochs(db)
    folds = _gated(volume, workers)
    l3 = _NoL3()
    await folds.start(l3, log, changes=log, version=version, scopes=scopes)
    await folds.wait()
    return folds, counted, l3, version


async def test_a_restarted_fold_leaves_out_a_dead_write_begun_withheld_and_reads_only_the_held_marks(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if a restarted fold folds a dead write's re-learned share of a state its writer's record withholds (an LSF
    update begun withheld that died part way: reports' dev, 2026-12-13), or learns which writes committed by reading
    more than the held scopes' rows (a whole read of the epochs table, the cold start ``snapshot`` makes)."""
    db, lease, log = EpochsDb(), _Lease(), _Log()
    await asyncio.to_thread(_empty_full, _volume, log)
    await _committed_va_il(db, _epochs(db, lease), _volume, log, _LSF)
    dying = _epochs(db, lease)
    dead = await _begin(db, dying, _LSF, withheld=True)
    await _touch(db, dying, dead, (_IL,), _LSF)
    dead_file = await asyncio.to_thread(_saved, _volume, dead, "il2", _run("IL", 2, _DEAD))
    log.load(dead_file)

    folds, counted, l3, _ = await _restarted(_volume, workers, db, lease, log)
    try:
        assert _votes(_volume, _VA) == [10] * _ROWS
        assert _votes(_volume, _IL) == [20] * _ROWS, "the restarted fold folded the dead write's rows of IL"
        entry = _entry(_volume)
        assert dead_file in entry.open and not entry.covers(dead_file)
        assert not entry.commit_gated, "a table with a withheld scope was called built under the rule"
        # the held rows alone: the IL mark the abandon withheld and the new write's lane record (the pending index),
        # then IL's own row and the writer's record by key. Two statements, four rows
        assert (counted.statements, counted.rows) == (2, 4)
        assert l3.statements == 0
    finally:
        await folds.close()


async def test_a_restarted_fold_leaves_out_the_state_a_results_commit_withheld(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if a restarted fold folds the rows a results load landed for a state its commit withheld (a failed page:
    ``commit(withheld=)``, the write not begun withheld), or holds back the states the same commit moved."""
    db, lease, log = EpochsDb(), _Lease(), _Log()
    await asyncio.to_thread(_empty_full, _volume, log)
    writer = _epochs(db, lease)
    await _committed_va_il(db, writer, _volume, log, _AP)
    version = await _begin(db, writer, _AP)
    await _touch(db, writer, version, (_VA, _IL), _AP)
    failed = await asyncio.to_thread(_saved, _volume, version, "run2", _run("VA", 2, 11), _run("IL", 2, _DEAD))
    log.load(failed)
    await _commit(db, writer, version, _AP, withheld=(_IL,))

    folds, counted, _, _ = await _restarted(_volume, workers, db, lease, log)
    try:
        assert _votes(_volume, _VA) == [10] * _ROWS + [11] * _ROWS, "the state the commit moved was held back"
        assert _votes(_volume, _IL) == [20] * _ROWS, "the state the commit withheld was folded"
        assert failed in _entry(_volume).open
        assert (counted.statements, counted.rows) == (2, 4)
    finally:
        await folds.close()


async def _old_writer_folds(volume: Path, workers: ProcessWorkers, log: _Log, files: Sequence[tuple[int, str]]) -> None:
    """an ungated writer (an older release's) folds each file told, in order: every share, whatever its write became."""
    folds = DeltaFolds(
        volume, [FoldedTable.of(_WRITER_SCHEMA, scope=("state", "state:"))], retention="keep", workers=workers
    )
    try:
        for version, file in files:
            folds.committed({_TABLE: file}, {_TABLE: log.load(file)}, version=version, in_flight_from=version)
            await folds.wait()
    finally:
        await folds.close()


async def _va_committed(
    db: EpochsDb, lease: _Lease, folds: DeltaFolds, volume: Path, log: _Log, version: int, run: int
) -> None:
    """the restarted writer's own write commits VA's next run: told to the fold, then settled."""
    file = await asyncio.to_thread(_saved, volume, version, f"va{run}", _run("VA", run, run))
    folds.committed({_TABLE: file}, {_TABLE: log.load(file)}, version=version, in_flight_from=version)
    writer = _epochs(db, lease)
    await _touch(db, writer, version, (_VA,), _LSF)
    folds.settled({_VA: await _commit(db, writer, version, _LSF)})
    await folds.wait()


async def test_an_ungated_writers_table_is_called_gated_once_a_gated_start_finds_none_of_its_scopes_held(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if a gated fold whose start found no scope held does not say, at its next publish, that the table an
    older writer built counts under the rule (the design's migrate step: no scope withheld, so no part holds a dead
    write's rows), or an ungated writer's publish says so."""
    db, lease, log = EpochsDb(), _Lease(), _Log()
    await asyncio.to_thread(_empty_full, _volume, log)
    writer = _epochs(db, lease)
    version = await _begin(db, writer, _LSF)
    await _touch(db, writer, version, (_VA, _IL), _LSF)
    file = await asyncio.to_thread(_saved, _volume, version, "run1", _run("VA", 1, 10), _run("IL", 1, 20))
    await _commit(db, writer, version, _LSF)
    await _old_writer_folds(_volume, workers, log, [(version, file)])
    assert not _entry(_volume).commit_gated, "an ungated writer's full was called gated"

    folds, _, _, version = await _restarted(_volume, workers, db, lease, log)
    try:
        await _va_committed(db, lease, folds, _volume, log, version, 2)
        assert _entry(_volume).commit_gated
    finally:
        await folds.close()


async def test_a_table_with_a_scope_withheld_at_the_gated_start_is_called_gated_only_once_a_commit_moves_it(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if a gated fold calls a table built under the rule while a scope its start found withheld is not moved yet:
    an older writer folded the dead write's rows into that scope's part (as prod's fold does), and a copy would trust
    them. Once a write rewrites and commits the scope, the dead write's rows count under the rule, and the table is."""
    db, lease, log = EpochsDb(), _Lease(), _Log()
    await asyncio.to_thread(_empty_full, _volume, log)
    writer = _epochs(db, lease)
    version = await _begin(db, writer, _LSF)
    await _touch(db, writer, version, (_VA, _IL), _LSF)
    file = await asyncio.to_thread(_saved, _volume, version, "run1", _run("VA", 1, 10), _run("IL", 1, 20))
    await _commit(db, writer, version, _LSF)
    dying = _epochs(db, lease)
    dead = await _begin(db, dying, _LSF, withheld=True)
    await _touch(db, dying, dead, (_IL,), _LSF)
    dead_file = await asyncio.to_thread(_saved, _volume, dead, "il2", _run("IL", 2, _DEAD))
    await _old_writer_folds(_volume, workers, log, [(version, file), (dead, dead_file)])
    assert _DEAD in (_votes(_volume, _IL) or []), "the case: the older writer folded the dead write's rows"

    folds, _, _, version = await _restarted(_volume, workers, db, lease, log)
    try:
        await _va_committed(db, lease, folds, _volume, log, version, 2)
        assert not _entry(_volume).commit_gated, "called gated while IL is still withheld"
        # the rescue: a write that rewrites IL commits it
        rescuer = _epochs(db, lease)
        rescue = await _begin(db, rescuer, _LSF)
        await _touch(db, rescuer, rescue, (_IL,), _LSF)
        il = await asyncio.to_thread(_saved, _volume, rescue, "il3", _run("IL", 2, 21))
        folds.committed({_TABLE: il}, {_TABLE: log.load(il)}, version=rescue, in_flight_from=rescue)
        folds.settled({_IL: await _commit(db, rescuer, rescue, _LSF)})
        await folds.wait()
        assert _entry(_volume).commit_gated
    finally:
        await folds.close()


async def _night(db: EpochsDb, lease: _Lease, states: int, withheld: int) -> None:
    """``states`` scopes committed, then a write begun withheld that touched ``withheld`` of them and died."""
    writer = _epochs(db, lease)
    scopes = [f"state:S{index:05d}" for index in range(states)]
    version = await _begin(db, writer, _LSF)
    await _touch(db, writer, version, scopes, _LSF)
    await _commit(db, writer, version, _LSF)
    dead = await _begin(db, writer, _LSF, withheld=True)
    await _touch(db, writer, dead, scopes[:withheld], _LSF)


@pytest.mark.parametrize("withheld", [372])
async def test_a_restarted_folds_reads_grow_with_the_withheld_marks_never_with_the_table(
    _volume: Path, workers: ProcessWorkers, withheld: int
) -> None:
    """Flips if what a restarted fold reads to learn which writes committed grows with the scopes the epochs table
    holds, not with the scopes held (night size: 372 withheld marks on dev, 2026-12-13, among every state's scopes):
    the change-cost rule, statements and rows read the same over a table four times the size."""
    seen: list[tuple[int, int]] = []
    for states in (1_000, 4_000):
        db, lease, log = EpochsDb(), _Lease(), _Log()
        await asyncio.to_thread(_empty_full, _volume, log)
        await _night(db, lease, states, withheld)
        folds, counted, l3, _ = await _restarted(_volume, workers, db, lease, log)
        await folds.close()
        assert l3.statements == 0
        seen.append((counted.statements, counted.rows))
    assert seen[0] == seen[1], f"the reads grew with the table: {seen}"
    # the withheld marks and the new write's lane record (pending), then each withheld scope's own row and the record
    assert seen[0][1] == 2 * withheld + 2, seen
    # one statement of the pending index's page, one of the held scopes' own rows by key
    assert seen[0][0] == 2, seen


async def test_a_gated_fold_refuses_a_start_without_the_writers_record(_volume: Path, workers: ProcessWorkers) -> None:
    """Flips if a gated fold starts without the writer's record of the held scopes: it would fold a dead write's
    re-learned shares as committed."""
    folds = _gated(_volume, workers)
    try:
        with pytest.raises(ValueError, match="scopes=ScopeEpochs"):
            await folds.start(_NoL3(), _Log(), changes=_Log(), version=5)
    finally:
        await folds.close()
