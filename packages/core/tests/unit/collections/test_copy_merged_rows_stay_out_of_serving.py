"""A copy follower's pass over a table that opts in to delta files, over the copy's worker backend
(``copy_stages.SharedCopyStages``): the merge's rows never land in the serving process. The copy's worker merges the
pass, cuts its pages (held scopes, filters) and writes the stage into the copy's store; the serving process stages
those tables by reference and holds none of their rows.

Why (cobalt prod 2026-12-06, ``diagnosis-serving-cold-start-memory-2026-12-06``): the merge's answer was every merged
row of the table as one pickled ``bytes``, then each page of 999 keys was scoped, filtered and staged on the event
loop and held until the apply. One pass staged 1.44M rows: the serving process rose 2.9 to 4.96 GiB for three minutes,
with 19 event-loop stalls.

Each test flips on the old code: its answer held the rows (and took no ``staging``), and its page work ran here.
"""

from __future__ import annotations

import asyncio
import gc
import pickle
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_key_work as copy_key_work  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.complete_copy import Unsettled  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.copy_key_work import (  # noqa: E402
    MERGED_PIECE_BYTES,
    epoch_plan_job,
    ipc_bytes,
    merged_job,
    merged_rows_files,
    merged_slot_of,
    merged_slot_plain,
)
from threetears.core.collections.copy_lane import ApplyLane  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.copy_stages import SharedCopyStages  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.shared_copy import PARTS  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.shared_arrow import SharedArrowStore  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

#: a table whose key names its scope, and one whose scope is in its rows alone (reports' AP tables)
_KEYED = "keyed_votes"
_ROWED = "rowed_votes"
_TABLES = (
    FollowedTable(
        name=_KEYED,
        key=("state", "geo_id"),
        columns=(
            Column(name="state", column_type=STRING_TYPE),
            Column(name="geo_id", column_type=BIGINT_TYPE),
            Column(name="votes", column_type=BIGINT_TYPE),
            Column(name="note", column_type=STRING_TYPE),
        ),
        scope=("state", "state:"),
        delta_files=True,
    ),
    FollowedTable(
        name=_ROWED,
        key=("race", "geo_id"),
        columns=(
            Column(name="race", column_type=STRING_TYPE),
            Column(name="geo_id", column_type=BIGINT_TYPE),
            Column(name="state", column_type=STRING_TYPE),
            Column(name="votes", column_type=BIGINT_TYPE),
            Column(name="note", column_type=STRING_TYPE),
        ),
        scope=("state", "state:"),
        delta_files=True,
    ),
)
_KEYS = {table.name: tuple(table.key) for table in _TABLES}
_TYPES = {table.name: rail_arrow_types(table.columns) for table in _TABLES}
_SCHEMAS = {name: pa.schema(list(types.items())) for name, types in _TYPES.items()}
#: the copy's parts: a part a state; the rowed table's race names its one state (its locator)
_RULES = {
    _KEYED: PartRule(_KEYED, _KEYS[_KEYED], scope_column="state"),
    _ROWED: PartRule(_ROWED, _KEYS[_ROWED], scope_column="state", locator="race"),
}

#: keys a state: past a page of 999, so a pass cuts several pages
_GEOS = 1_500
#: the rowed table's geos of a state start here (its key is the geo alone)
_FIRST = {"VA": 0, "IL": _GEOS}
#: the production page
_PAGE = 999


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    yield volume


class _L3:
    """L3 with both tables empty: read whole once by the warm, never again (every statement counted)."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        for name, schema in _SCHEMAS.items():
            self.db.register("_empty", schema.empty_table())
            self.db.execute(f"CREATE TABLE {name} AS SELECT * FROM _empty")
            self.db.unregister("_empty")
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1

        def answered(result: Any) -> list[dict[str, Any]]:
            names = [d[0] for d in result.description]
            return [dict(zip(names, row, strict=True)) for row in result.fetchall()]

        return await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, answered)


class _Log:
    """each table's write generation and its change records, each naming its commit's keys and delta file."""

    def __init__(self) -> None:
        self.count = {table.name: 1 for table in _TABLES}
        self.records: dict[tuple[str, str], EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count[table]}"

    def commit(self, table: str, ids: Sequence[Sequence[str]], delta_file: str) -> None:
        self.count[table] += 1
        token = f"inc:{self.count[table]}"
        rows = [ChangedRow(ids=list(each)) for each in ids]
        self.records[(table, token)] = EpochChange(table=table, token=token, rows=rows, delta_file=delta_file)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get((table_name, token)) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record: each state's epoch, and the states a write in progress holds."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {"state:VA": 1, "state:IL": 1}
        self.held: frozenset[str] | None = None

    async def settled(self) -> Any:
        if self.held is None:
            return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())
        return Unsettled("a long write", epochs=dict(self.epochs), pending=self.held, version=self.version)

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


def _geos(table: str, state: str, picked: range) -> list[int]:
    return [(_FIRST[state] if table == _ROWED else 0) + geo for geo in picked]


def _race(state: str) -> str:
    return f"{state}-governor"


def _ids(table: str, state: str, geos: Sequence[int]) -> list[list[str]]:
    return [[state, str(geo)] if table == _KEYED else [_race(state), str(geo)] for geo in geos]


def _rows(table: str, state: str, geos: Sequence[int], votes: int, note: str | None) -> Any:
    return pa.table(
        {
            "race": pa.array([_race(state)] * len(geos), pa.string()),
            "state": pa.array([state] * len(geos), pa.string()),
            "geo_id": pa.array(geos, pa.int64()),
            "votes": pa.array([votes + geo for geo in geos], pa.int64()),
            "note": pa.array([note] * len(geos), pa.string()),
        }
    ).select(_SCHEMAS[table].names)


def _delta(table: str) -> TableDelta:
    """a commit's delta of ``table``: the rowed table's delete markers carry their rows' state."""
    scope_column = "state" if table == _ROWED else None
    return TableDelta(name=table, types=_TYPES[table], key=_KEYS[table], scope_column=scope_column)


class _Night:
    """the writer's commits, each a delta file and a record naming its keys, labelled by the run that writes them."""

    def __init__(self, volume: Path, log: _Log, label: str) -> None:
        self.volume, self.log, self.label = volume, log, label
        self.files = 0

    def _committed(self, table: str, delta: TableDelta, ids: list[list[str]]) -> None:
        self.files += 1
        name = write_delta_file(self.volume, delta, f"{self.label}-{table}-{self.files}")
        self.log.commit(table, ids, name)

    def upserts(self, state: str, picked: range, votes: int, note: str | None, written: Sequence[str]) -> None:
        """each table's rows of ``picked`` geos of ``state``, the write setting ``written`` columns alone."""
        for table in (_KEYED, _ROWED):
            geos = _geos(table, state, picked)
            delta = _delta(table)
            delta.arrow(_rows(table, state, geos, votes, note), [*_KEYS[table], *written])
            self._committed(table, delta, _ids(table, state, geos))

    def deletes(self, state: str, picked: range) -> None:
        """each table's keys of ``picked`` geos of ``state`` deleted."""
        for table in (_KEYED, _ROWED):
            geos = _geos(table, state, picked)
            delta = _delta(table)
            if table == _KEYED:
                delta.deletes([(state, geo) for geo in geos])
            else:
                delta.deletes([(_race(state), geo) for geo in geos], scope=state)
            self._committed(table, delta, _ids(table, state, geos))


#: what one apply was handed: each joined page's kind, table and rows
_Applied = list[tuple[str, str, Any]]


async def _played(
    volume: Path,
    label: str,
    workers: ProcessWorkers,
    *,
    seen: Callable[[SharedCopy], None] | None = None,
) -> tuple[list[_Applied], dict[str, list[tuple[Any, ...]]]]:
    """a night played over a copy of its own: inserts of every column, updates of votes alone, deletes, a write
    holding IL meanwhile (its keys put back, then applied), and a change of deletes of keys never held. Each apply's
    pages (none kept when ``seen`` looks at the store: a page kept holds its files), and what the copy holds at the
    end."""
    applies: list[_Applied] = []
    real = ApplyLane.apply

    async def spied(self: ApplyLane, pages: Any, *, whole: Any = (), mark: int | None = None) -> Any:
        if seen is None:
            applies.append([(page.kind, page.table, page.rows) for page in pages])
        return await real(self, pages, whole=whole, mark=mark)

    l3, log, scopes = await asyncio.to_thread(_L3), _Log(), _Scopes()
    night = _Night(volume, log, label)
    shared = await asyncio.to_thread(SharedCopy, list(_TABLES), rules=dict(_RULES))
    registry = CollectionRegistry()
    for table in _TABLES:
        registry.follow_generation(table.name)
    follower = CopyFollower(
        registry,
        list(_TABLES),
        shared.copy,
        l3,
        settled=scopes.settled,
        generation=log.current,
        changes=log,
        page_size=_PAGE,
        stamp_table="scope_epochs",
        drift_workers=workers,
        queries=shared.queries,
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ApplyLane, "apply", spied)
        try:
            follower.register()
            await shared.started()
            await follower.warm()
            assert await follower.catch_up()
            # inserts, every column: several pages a table (1,500 keys a state)
            await asyncio.to_thread(night.upserts, "VA", range(_GEOS), 10, "first", ("state", "votes", "note"))
            await asyncio.to_thread(night.upserts, "IL", range(_GEOS), 20, "first", ("state", "votes", "note"))
            scopes.commit("state:VA", "state:IL")
            assert await follower.catch_up()
            # updates of votes alone (each held row keeps its note) and deletes
            await asyncio.to_thread(night.upserts, "VA", range(0, _GEOS, 3), 1_000, None, ("votes",))
            await asyncio.to_thread(night.deletes, "VA", range(1, 40, 2))
            scopes.commit("state:VA")
            assert await follower.catch_up()
            # a write holds IL: VA's change applies, IL's keys are put back until it commits
            scopes.held = frozenset({"state:IL"})
            await asyncio.to_thread(night.upserts, "VA", range(0, _GEOS, 7), 2_000, None, ("votes",))
            await asyncio.to_thread(night.upserts, "IL", range(0, _GEOS, 5), 3_000, None, ("votes",))
            await follower.catch_up()
            scopes.held = None
            scopes.commit("state:VA", "state:IL")
            assert await follower.catch_up()
            # a change of deletes of keys the copy never held: nothing to upsert
            await asyncio.to_thread(night.deletes, "IL", range(_GEOS, _GEOS + 20))
            scopes.commit("state:IL")
            assert await follower.catch_up()
            if seen is not None:
                seen(shared)
            held = {table.name: await asyncio.to_thread(shared.rows, table.name) for table in _TABLES}
        finally:
            follower.stop()
            await shared.close()
    return applies, held


def _segment_files(store: SharedArrowStore) -> list[Path]:
    """the result files the store holds (a claimed or written slot's), after a sweep."""
    gc.collect()
    store.sweep()
    return sorted((Path(store.root) / "segments").rglob("*.arrow"))


async def test_the_stage_the_apply_reads_is_the_old_paths_row_for_row(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the stage the worker writes into the store differs from the one the serving process cut a page at a
    time: other rows, another order, another schema or metadata, other keys, for inserts, updates, deletes, a scope
    held behind a write (its keys put back), a change with no row to upsert, over several pages a table."""
    claimed: list[str] = []
    real = SharedCopyStages.merged_rows

    def counted(self: SharedCopyStages, slot: Any) -> Any:
        claimed.append(slot[1])
        return real(self, slot)

    monkeypatch.setattr(SharedCopyStages, "merged_rows", counted)
    with monkeypatch.context() as patch:
        # the old path: a backend that cannot hold the store's tables in its stage
        patch.setattr(SharedCopyStages, "merged_rows_slot", None)
        old, old_held = await _played(_volume, "old", COPY_WORKERS)
    assert claimed == [], "the old path's run staged through the store"
    new, new_held = await _played(_volume, "new", COPY_WORKERS)
    assert claimed, "the new path's run staged nothing through the store"
    assert new_held == old_held
    assert {table: len(rows) for table, rows in new_held.items()} == {_KEYED: 2_983, _ROWED: 2_983}
    assert len(new) == len(old)
    for at, (was, now) in enumerate(zip(old, new, strict=True)):
        assert [(kind, table) for kind, table, _ in now] == [(kind, table) for kind, table, _ in was], at
        for (kind, table, before), (_, _, after) in zip(was, now, strict=True):
            if kind == PARTS:
                # a file applied as it is: named by each run's own volume file, the same rows
                assert after.column("rows").equals(before.column("rows")), (at, table)
                continue
            assert after.equals(before, check_metadata=True), (at, kind, table)


async def test_the_page_work_runs_in_the_copys_worker_and_leaves_no_file(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a page's held scopes, new rows' scopes or cut run in the serving process (on its loop or a thread),
    or if a store file of a pass's stage is left once its stages are applied."""
    here: list[str] = []
    # the page work's kernels, wherever this process reaches them: the follower's own names and the work module's
    for module, name in (
        (copy_follower, "held_scopes_of"),
        (copy_follower, "page_scopes_of"),
        (copy_key_work, "held_scopes_of"),
        (copy_key_work, "page_scopes_of"),
    ):
        real = getattr(module, name)

        def spy(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
            here.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(module, name, spy)
    left: list[Path] = []
    before = len(COPY_WORKERS.jobs)
    await _played(_volume, "worker", COPY_WORKERS, seen=lambda shared: left.extend(_segment_files(shared.store)))
    assert here == [], f"a page's work ran in the serving process: {sorted(set(here))}"
    assert "merged_job" in COPY_WORKERS.jobs[before:]
    assert left == [], f"store files of applied stages left: {left}"


class _DiesAfterWriting(ProcessWorkers):
    """the copy's worker, run here; a merge's worker dies once it has written its slot."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test copy follower, dies")
        self.died = 0

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        answer = await super().run(job, *args, inline=True)
        if job is merged_job:
            self.died += 1
            raise BrokenProcessPool("the merge's worker died")
        return answer


async def test_a_worker_dying_after_its_write_leaves_no_file(_volume: Path) -> None:
    """Flips if a merge whose worker died after writing its slot leaves the slot or its files in the store."""
    workers = _DiesAfterWriting()
    l3, log, scopes = await asyncio.to_thread(_L3), _Log(), _Scopes()
    night = _Night(_volume, log, "dies")
    shared = await asyncio.to_thread(SharedCopy, list(_TABLES), rules=dict(_RULES))
    registry = CollectionRegistry()
    for table in _TABLES:
        registry.follow_generation(table.name)
    follower = CopyFollower(
        registry,
        list(_TABLES),
        shared.copy,
        l3,
        settled=scopes.settled,
        generation=log.current,
        changes=log,
        page_size=_PAGE,
        stamp_table="scope_epochs",
        drift_workers=workers,
        queries=shared.queries,
    )
    try:
        follower.register()
        await shared.started()
        await follower.warm()
        assert await follower.catch_up()
        await asyncio.to_thread(night.upserts, "VA", range(50), 10, "first", ("state", "votes", "note"))
        scopes.commit("state:VA")
        with pytest.raises(BrokenProcessPool):
            await follower.catch_up()
        assert workers.died
        status = shared.store.status()
        assert (status["slots_open"], status["pieces_open"]) == (0, 0)
        assert await asyncio.to_thread(_segment_files, shared.store) == []
    finally:
        follower.stop()
        await shared.close()


async def test_an_abandoned_stage_lets_its_files_go(_volume: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a pass's stage, its apply failed and the stage then dropped, leaves its store files: the serving
    process's bookkeeping must hold none of them."""

    async def refused(self: ApplyLane, pages: Any, *, whole: Any = (), mark: int | None = None) -> Any:
        raise RuntimeError("the apply worker refused the change")

    l3, log, scopes = await asyncio.to_thread(_L3), _Log(), _Scopes()
    night = _Night(_volume, log, "abandoned")
    shared = await asyncio.to_thread(SharedCopy, list(_TABLES), rules=dict(_RULES))
    registry = CollectionRegistry()
    for table in _TABLES:
        registry.follow_generation(table.name)
    follower = CopyFollower(
        registry,
        list(_TABLES),
        shared.copy,
        l3,
        settled=scopes.settled,
        generation=log.current,
        changes=log,
        page_size=_PAGE,
        stamp_table="scope_epochs",
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    try:
        follower.register()
        await shared.started()
        await follower.warm()
        assert await follower.catch_up()
        await asyncio.to_thread(night.upserts, "VA", range(_GEOS), 10, "first", ("state", "votes", "note"))
        scopes.commit("state:VA")
        with monkeypatch.context() as patch:
            patch.setattr(ApplyLane, "apply", refused)
            with pytest.raises(RuntimeError, match="refused the change"):
                await follower.catch_up()
        staged = shared.copy.staged_stages()
        assert staged, "the failed apply kept its stages"
        assert await asyncio.to_thread(_segment_files, shared.store), "the stages hold the store's files"
        shared.copy.drop_stage(*staged)
        assert await asyncio.to_thread(_segment_files, shared.store) == []
    finally:
        follower.stop()
        await shared.close()


def _answer_bytes(volume: Path, store: SharedArrowStore, count: int) -> int:
    """the pickled answer's bytes of a merge of ``count`` keys' votes written into a store slot, its rows checked."""
    key = _KEYS[_KEYED]
    geos = list(range(count))
    delta = TableDelta(name=_KEYED, types=_TYPES[_KEYED], key=key)
    delta.arrow(_rows(_KEYED, "VA", geos, 10, None), [*key, "votes"])
    name = write_delta_file(volume, delta, f"size-{count}")
    keys = pa.table({"state": pa.array(["VA"] * count, pa.string()), "geo_id": pa.array([str(g) for g in geos])})
    pairs = pa.table({"__epoch": pa.array(["inc:2"] * count, pa.string()), "__at": pa.array(geos, pa.int64())})
    plan = epoch_plan_job(ipc_bytes(pairs), count)
    slot = merged_slot_plain(store.reserve_pieces(MERGED_PIECE_BYTES))
    answer = merged_job(
        _KEYED,
        key,
        frozenset(),
        ipc_bytes(keys),
        ipc_bytes(_SCHEMAS[_KEYED].empty_table()),
        plan,
        (("inc:2", name),),
        (),
        str(volume),
        b"",
        (slot, _PAGE, None, b"", None),
    )
    segment = store.claim(merged_slot_of(slot))
    assert segment is not None
    try:
        assert sum(rows.num_rows for rows in merged_rows_files(segment.tables)) == count
    finally:
        segment.close()
    return len(pickle.dumps(answer))


def test_the_merges_answer_holds_no_row(_volume: Path, tmp_path: Path) -> None:
    """Flips if the merge's answer grows with the pass's rows (100,000 against 1,000): its rows belong in the store."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    small = _answer_bytes(_volume, store, 1_000)
    large = _answer_bytes(_volume, store, 100_000)
    assert large < 4_096, large
    assert abs(large - small) < 1_024, (small, large)
