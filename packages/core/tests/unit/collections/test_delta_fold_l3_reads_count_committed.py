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

from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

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
from threetears.core.ddl.row_epoch import row_versions  # noqa: E402
from threetears.core.ddl.run_markers import run_marker_insert_sql  # noqa: E402
from threetears.core.exceptions import GenerationUnavailableError  # noqa: E402
from threetears.core.keyed import ThreadedDuckDB  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.interfaces.keyed.keys import CountCut  # noqa: E402

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb  # noqa: E402

_TABLE = "cv_votes"
_KEY = ("state", "geo_id")
_SCHEMA = TableSchema(
    name=_TABLE,
    primary_key=_KEY,
    columns=[
        Column("state", STRING_TYPE),
        Column("geo_id", BIGINT_TYPE),
        Column("votes", BIGINT_TYPE, nullable=True),
        Column("source_version", BIGINT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)
_TYPES = rail_arrow_types(_SCHEMA.columns)
_ARROW = pa.schema(list(_TYPES.items()))
_SCOPE = ("state", "state:")
_LSF = "lsf"
_IL, _VA = "state:IL", "state:VA"
#: the votes a dead write's rows carry
_DEAD = 999
#: IL's keys only write A wrote, untouched by D: a state's part the recovery must never read
_BYSTANDERS = range(10, 2010)
#: the five keys D changed: two it rewrote and three it added
_D_KEYS = (1, 2, 7, 8, 9)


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


class _Lease:
    async def held(self, key: str) -> str | None:
        return "pod-a"


class _L3:
    """L3 as a DuckDB, naming no dialect; keeps every statement, its parameters and the rows it answered."""

    def __init__(self) -> None:
        self.db = duckdb.connect()
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, source_version BIGINT, "
            "epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, geo_id, epoch))"
        )
        self.db.execute(
            "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT, "
            "source_version BIGINT)"
        )
        self._inner = ThreadedDuckDB(self.db)
        self.statements: list[tuple[str, tuple[Any, ...], int]] = []
        self.epoch = 0

    def write(self, rows: Sequence[Mapping[str, Any]], version: int) -> None:
        self.epoch += 1
        held = pa.table(
            {
                "state": [row["state"] for row in rows],
                "geo_id": pa.array([row["geo_id"] for row in rows], pa.int64()),
                "votes": pa.array([row["votes"] for row in rows], pa.int64()),
                "source_version": pa.array([version] * len(rows), pa.int64()),
                "epoch": pa.array([self.epoch] * len(rows), pa.int64()),
            }
        )
        self.db.register("held", held)
        self.db.execute(f"INSERT INTO {_TABLE} SELECT *, false FROM held")
        self.db.unregister("held")

    def clear(self, state: str, version: int) -> None:
        """a run marker of ``state``'s whole prefix, written by ``version``."""
        self.epoch += 1
        self.db.execute(run_marker_insert_sql(["text"], 0, stamped=True), [_TABLE, self.epoch, state, version])

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        rows = await self._inner.fetch(query, *params)
        self.statements.append((query, params, len(rows)))
        return rows

    async def fetch_arrow(
        self, query: str, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        rows = await self._inner.fetch_arrow(query, *params, types=types, size=size)
        self.statements.append((query, params, rows.num_rows))
        return rows

    def reads(self) -> list[tuple[str, tuple[Any, ...], int]]:
        return [statement for statement in self.statements if _TABLE in statement[0]]


class _Generations:
    def __init__(self, token: str | None) -> None:
        self.token = token

    async def current(self, table_name: str) -> str:
        if self.token is None:
            raise GenerationUnavailableError(table_name)
        return self.token

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a fold advances nothing")


class _Log:
    """the epoch log: the records told; ``lost`` empties it (a lost log)."""

    def __init__(self) -> None:
        self.records: dict[str, EpochChange] = {}

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


def _rows(state: str, geo_ids: Sequence[int] | range, votes: int) -> list[dict[str, Any]]:
    return [{"state": state, "geo_id": geo_id, "votes": votes} for geo_id in geo_ids]


class _World:
    """the writer's record, L3 and the delta files, written as the module's docstring says."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.db = EpochsDb()
        self.epochs = ScopeEpochs(
            EpochsCollection(self.db),  # type: ignore[arg-type]
            lanes=(_LSF,),
            writer=WriterLease(_Lease(), "writer"),  # type: ignore[arg-type]
        )
        self.l3 = _L3()
        self.log = _Log()
        self.count = 0

    async def begin(self, *, withheld: bool = False) -> int:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            return await self.epochs.begin(conn=conn, lane=_LSF, withheld=withheld)
        raise AssertionError("unreachable")

    async def touch(self, version: int, scopes: Sequence[str]) -> None:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            await self.epochs.touch(version, scopes, conn=conn, lane=_LSF)

    async def commit(self, version: int) -> Mapping[str, int]:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            answer = await self.epochs.commit(version, (), conn=conn, lane=_LSF)
        return answer.settled

    async def abandon(self, version: int) -> None:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            assert await self.epochs.abandon_own(version, conn=conn, lane=_LSF)

    def save(self, version: int, rows: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
        """a data transaction of ``version``: its rows in L3 and its delta file, and its record in the log."""
        rows = [{**row, "source_version": version} for row in rows]
        self.l3.write(rows, version)
        delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY, scope_column="state")
        delta.arrow(pa.Table.from_pylist(rows, schema=_ARROW), list(_ARROW.names))
        self.count += 1
        file = write_delta_file(self.root, delta, versioned_write_id(version, f"w{self.count:04d}"))
        token = f"inc:{self.count}"
        self.log.records[token] = EpochChange(table=_TABLE, token=token, whole_table=True, delta_file=file)
        return file, token

    async def history(self, folds: DeltaFolds | None) -> int:
        """writes A, D (dead) and C, each told to ``folds`` when one runs; answers A's commit epoch."""
        a = await self.begin()
        await self.touch(a, (_IL, _VA))
        told = [self.save(a, _rows("IL", [1, 2, 3, *_BYSTANDERS], 1) + _rows("VA", [1, 2], 1))]
        if folds is not None:
            folds.committed({_TABLE: told[-1][0]}, {_TABLE: told[-1][1]}, version=a, in_flight_from=a)
        settled = await self.commit(a)
        if folds is not None:
            folds.settled(settled)
            await folds.wait()
        dead = await self.begin(withheld=True)
        await self.touch(dead, (_IL,))
        told.append(self.save(dead, _rows("IL", _D_KEYS, _DEAD)))
        self.l3.clear("IL", dead)
        if folds is not None:
            folds.committed({_TABLE: told[-1][0]}, {_TABLE: told[-1][1]}, version=dead, in_flight_from=dead)
            await folds.wait()
        await self.abandon(dead)
        c = await self.begin()
        await self.touch(c, (_VA,))
        told.append(self.save(c, _rows("VA", [1], 3)))
        if folds is not None:
            folds.committed({_TABLE: told[-1][0]}, {_TABLE: told[-1][1]}, version=c, in_flight_from=c)
        settled = await self.commit(c)
        assert set(settled) == {_VA}, "the later commit on the lane moved VA alone"
        if folds is not None:
            folds.settled(settled)
            await folds.wait()
        return a


def _folds(root: Path, workers: ProcessWorkers) -> DeltaFolds:
    return DeltaFolds(
        root,
        [FoldedTable.of(_SCHEMA, scope=_SCOPE)],
        retention="keep",
        copies=NO_COPIES,
        workers=workers,
        commit_gated=True,
    )


def _held(root: Path, scope: str) -> dict[int, int]:
    """the current full's part of ``scope``: geo_id -> votes."""
    manifest = current_full_manifest(root)
    assert manifest is not None
    part = next(part for part in manifest.tables[_TABLE].parts if part.scope == scope)
    rows = read_full_part(root, part).to_pylist()
    return {int(row["geo_id"]): int(row["votes"]) for row in rows}


_IL_COMMITTED = {1: 1, 2: 1, 3: 1, **dict.fromkeys(_BYSTANDERS, 1)}


async def test_a_rebuild_from_l3_reads_only_committed_rows_and_is_published_gated(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a commit-gated writer that finds no full (a lost volume) rebuilds IL with a row of the dead write D (a
    rewrite of key 1 or 2, an added key 7-9), lets D's run marker hide A's committed rows, counts D because a later
    commit on the lane passed its version without touching IL, or publishes the table not ``commit_gated`` (its reads
    obey the rule, and no write was open)."""
    world = _World(tmp_path)
    await world.history(None)
    started = await world.begin()
    folds = _folds(tmp_path, workers)
    rebuilt = await folds.start(
        world.l3, _Generations(f"inc:{world.count}"), changes=world.log, version=started, scopes=world.epochs
    )
    assert rebuilt == (_TABLE,)
    assert _held(tmp_path, _IL) == _IL_COMMITTED, "IL as A committed it: none of D's rows, none hidden by D's marker"
    assert _held(tmp_path, _VA) == {1: 3, 2: 1}, "VA as C committed it"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and manifest.tables[_TABLE].commit_gated, "built under the rule: flagged gated"
    await folds.close()


async def test_a_lost_log_recovery_reads_only_committed_rows_of_the_keys_changed(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a commit-gated writer's recovery of a lost log (its parts kept, the leftover files' keys read from L3 by
    key) puts a dead write's row into IL's part, reads more than the keys the leftover files name (D's five changed
    keys and VA's one: never IL's part of 2,000 bystanders, never a state's read), or publishes the table not gated.

    The night-size change cost: IL holds 2,003 committed keys; the five D changed are read by one keyed statement
    answering at most those keys' versions that count, and no statement reads a key no leftover file names."""
    publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:0")})
    world = _World(tmp_path)
    started = await world.begin()
    folds = _folds(tmp_path, workers)
    assert (
        await folds.start(world.l3, _Generations("inc:0"), changes=world.log, version=started, scopes=world.epochs)
        == ()
    )
    # the start's own write commits nothing; A, D and C run as later writes of the same writer
    await world.commit(started)
    await world.history(folds)
    assert _held(tmp_path, _IL) == _IL_COMMITTED, "the gate kept D's share out of IL's part"
    await folds.close()
    # the writer restarts with the epoch log lost: only the leftover files name what the full lacks
    world.log.records.clear()
    world.l3.statements.clear()
    restarted = await world.begin()
    folds = _folds(tmp_path, workers)
    assert await folds.start(
        world.l3, _Generations(f"inc:{world.count}"), changes=world.log, version=restarted, scopes=world.epochs
    ) == (_TABLE,)
    assert _held(tmp_path, _IL) == _IL_COMMITTED, "IL recovered with A's rows: D's rewrites and added keys left out"
    reads = world.l3.reads()
    assert reads, "the recovery read L3"
    assert all("source_version" in sql for sql, _, _ in reads), "every read judged the cut"
    assert sum(rows for _, _, rows in reads) <= len(_D_KEYS) + 2, "the changed keys' rows alone, never IL's part"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and manifest.tables[_TABLE].commit_gated
    await folds.close()


async def test_a_dead_share_whose_floor_aged_past_the_log_recovers_committed_rows_and_never_folds(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if, once a withheld state's floor ages past the log (the dead share keeps IL's part at its old version,
    and the recovery that follows reads L3), the recovery publishes a dead row, or the dead share folds afterwards: a
    later commit that moves another scope, and a round after it, leave IL as A committed it."""
    publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:0")})
    world = _World(tmp_path)
    started = await world.begin()
    folds = _folds(tmp_path, workers)
    await folds.start(world.l3, _Generations("inc:0"), changes=world.log, version=started, scopes=world.epochs)
    await world.commit(started)
    await world.history(folds)
    await folds.close()
    # every record up to the full's floor aged out of the log's window
    world.log.records.clear()
    restarted = await world.begin()
    folds = _folds(tmp_path, workers)
    await folds.start(
        world.l3, _Generations(f"inc:{world.count}"), changes=world.log, version=restarted, scopes=world.epochs
    )
    assert _held(tmp_path, _IL) == _IL_COMMITTED
    # a later write moves VA: a round runs, and D's share (IL still withheld) never folds
    await world.touch(restarted, (_VA,))
    file, token = world.save(restarted, _rows("VA", [2], 5))
    folds.committed({_TABLE: file}, {_TABLE: token}, version=restarted, in_flight_from=restarted)
    folds.settled(await world.commit(restarted))
    await folds.fold_open()
    await folds.wait()
    assert _held(tmp_path, _IL) == _IL_COMMITTED, "the dead share never folded after the recovery"
    assert _held(tmp_path, _VA)[2] == 5
    await folds.close()


def test_the_bound_of_a_withheld_scope_is_its_lane_s_last_commit_not_its_epoch() -> None:
    """Flips if the cut's rule counts a dead write's version because a later commit's epoch is past it: the bound of IL
    is its committed bound (A's), whatever the floor."""
    cut = CountCut(column="state", version="source_version", floor=100, bounds=(("IL", 10),))
    assert not cut.counts("IL", 50) and cut.counts("IL", 10) and cut.counts("VA", 50)
