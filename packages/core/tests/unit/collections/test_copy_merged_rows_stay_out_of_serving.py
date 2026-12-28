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
import logging
import math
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
import threetears.core.collections.copy_rail as copy_rail  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS, as_the_pool  # noqa: E402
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
from threetears.core.collections.copy_reads import lookup_casts  # noqa: E402
from threetears.core.collections.copy_queries import CopyQueries  # noqa: E402
from threetears.core.collections.copy_stages import SharedCopyStages  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.shared_copy import PARTS  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.shared_arrow import SharedArrowStore, SharedLease  # noqa: E402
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
    plan = as_the_pool(epoch_plan_job, ipc_bytes(pairs), count)
    slot = merged_slot_plain(store.reserve_pieces(MERGED_PIECE_BYTES))
    answer = as_the_pool(
        merged_job,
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
        None,
        b"",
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


# -- the copy's rows of a pass's keys: read by the worker, off the version leased for the pass --------------------------


def _built(shared: SharedCopy, workers: ProcessWorkers) -> tuple[CopyFollower, _L3, _Log, _Scopes]:
    """a follower of both tables over ``shared``, its key work in ``workers``."""
    l3, log, scopes = _L3(), _Log(), _Scopes()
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
    return follower, l3, log, scopes


async def test_the_held_rows_are_read_in_the_copys_worker(_volume: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the serving process reads the copy's rows of a pass's keys itself to hand them to the merge (a lookup
    of an opted-in table, or those rows typed as the rail answers them, here): the copy's worker reads them, by key,
    off the version leased for the pass. The stage it writes is the old path's row for row
    (``test_the_stage_the_apply_reads_is_the_old_paths_row_for_row``, over the same night)."""
    looked: list[str] = []
    real_lookup = CopyQueries.lookup

    async def lookup(self: CopyQueries, table: str, keys: Any, key: Sequence[str], **kwargs: Any) -> Any:
        looked.append(table)
        return await real_lookup(self, table, keys, key, **kwargs)

    typed: list[int] = []
    real_typed = copy_rail.rail_typed

    def rail_typed(rows: Any, types: Any, schema: Any) -> Any:
        typed.append(rows.num_rows)
        return real_typed(rows, types, schema)

    monkeypatch.setattr(CopyQueries, "lookup", lookup)
    monkeypatch.setattr(copy_follower, "rail_typed", rail_typed)
    before = len(COPY_WORKERS.jobs)
    _, held = await _played(_volume, "held", COPY_WORKERS)
    assert {table: len(rows) for table, rows in held.items()} == {_KEYED: 2_983, _ROWED: 2_983}
    assert "merged_job" in COPY_WORKERS.jobs[before:]
    assert [table for table in looked if table in _KEYS] == [], "the serving process looked up a pass's held rows"
    assert typed == [], "the serving process typed a pass's held rows"


async def _staged_notes(shared: SharedCopy, volume: Path, label: str, geos: Sequence[int], emptied: bool) -> list[Any]:
    """each merged row's note, in key order, of a staged merge (the worker reading the copy's rows of ``geos`` off the
    leased version) of a file that sets VA's ``geos``' votes alone, the table emptied for a reset or not."""
    key = _KEYS[_KEYED]
    table = next(each for each in _TABLES if each.name == _KEYED)
    delta = TableDelta(name=_KEYED, types=_TYPES[_KEYED], key=key)
    delta.arrow(_rows(_KEYED, "VA", geos, 500, None), [*key, "votes"])
    name = await asyncio.to_thread(write_delta_file, volume, delta, label)
    count = len(geos)
    keys = pa.table({"state": pa.array(["VA"] * count, pa.string()), "geo_id": pa.array([str(g) for g in geos])})
    pairs = pa.table(
        {"__epoch": pa.array(["inc:9"] * count, pa.string()), "__at": pa.array(list(range(count)), pa.int64())}
    )
    plan = as_the_pool(epoch_plan_job, ipc_bytes(pairs), count)
    lease = await asyncio.to_thread(shared.copy.merged_rows_version)
    slot = await asyncio.to_thread(shared.copy.merged_rows_slot)
    try:
        wait, *_ = await COPY_WORKERS.run(
            merged_job,
            _KEYED,
            key,
            frozenset(),
            ipc_bytes(keys),
            ipc_bytes(_SCHEMAS[_KEYED].empty_table()),
            plan,
            (("inc:9", name),),
            (),
            str(volume),
            b"",
            None,
            b"",
            b"",
            (slot, _PAGE, None, b"", None),
            (slot[0], lease.version.name, lookup_casts(table, key), (), emptied),
        )
    except BaseException:
        await asyncio.to_thread(shared.copy.discard_merged_rows, slot)
        raise
    finally:
        await asyncio.to_thread(lease.release)
    assert wait is None, wait
    segment = shared.store.claim(merged_slot_of(slot))
    assert segment is not None
    try:
        rows = pa.concat_tables(merged_rows_files(segment.tables)).sort_by([("geo_id", "ascending")])
        assert rows.column("geo_id").to_pylist() == list(geos)
        notes: list[Any] = rows.column("note").to_pylist()
        return notes
    finally:
        segment.close()


async def test_a_table_emptied_for_a_reset_merges_onto_none_of_its_old_rows(_volume: Path) -> None:
    """Flips if the worker's read of the copy's rows on the staged route (``merged_job``'s ``held_at``) merges a table
    the change empties for a reset onto the rows the leased version still holds: a reset's keys merge onto nothing,
    as ``CopyFollower._held_arrow`` rules for the other route (``copy_key_work.holds_no_row``). The file sets votes
    alone, so a key merged onto its old row keeps the old note; onto nothing, its note is null."""
    shared = await asyncio.to_thread(SharedCopy, list(_TABLES), rules=dict(_RULES))
    follower, _, log, scopes = await asyncio.to_thread(_built, shared, COPY_WORKERS)
    night = _Night(_volume, log, "emptied")
    geos = list(range(10))
    try:
        follower.register()
        await shared.started()
        await follower.warm()
        assert await follower.catch_up()
        await asyncio.to_thread(night.upserts, "VA", range(10), 10, "old", ("state", "votes", "note"))
        scopes.commit("state:VA")
        assert await follower.catch_up()
        # the same merge, the table not emptied: each key keeps its old row's note (the read does reach them)
        assert await _staged_notes(shared, _volume, "kept", geos, emptied=False) == ["old"] * len(geos)
        # emptied for a reset: none of the old rows is merged onto
        assert await _staged_notes(shared, _volume, "reset", geos, emptied=True) == [None] * len(geos)
    finally:
        follower.stop()
        await shared.close()


class _Measured(ProcessWorkers):
    """the copy's worker (the shared one), each merge's hand-off measured as it is pickled to the worker."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test copy follower, measured")
        self.handed: list[int] = []

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        if job is merged_job:
            self.handed.append(len(pickle.dumps(args)))
        return await COPY_WORKERS.run(job, *args, inline=inline)


#: a pass's keys a table in the hand-off test: every one of them updated, the copy holding some or all of them
_PASS = 100_000


def _row_count(shared: SharedCopy, table: str) -> int:
    """how many rows the copy's current version holds of ``table``, its rows read and freed on the calling thread."""
    return len(shared.rows(table))


async def _handed_bytes(volume: Path, label: str, held: int) -> int:
    """the bytes a pass of :data:`_PASS` keys a table hands its merges, over a copy holding ``held`` of them."""
    workers = _Measured()
    shared = await asyncio.to_thread(SharedCopy, list(_TABLES), rules=dict(_RULES))
    follower, _, log, scopes = await asyncio.to_thread(_built, shared, workers)
    night = _Night(volume, log, label)
    try:
        follower.register()
        await shared.started()
        await follower.warm()
        assert await follower.catch_up()
        await asyncio.to_thread(night.upserts, "VA", range(held), 10, "first", ("state", "votes", "note"))
        scopes.commit("state:VA")
        assert await follower.catch_up()
        workers.handed.clear()
        await asyncio.to_thread(night.upserts, "VA", range(_PASS), 20, "again", ("state", "votes", "note"))
        scopes.commit("state:VA")
        assert await follower.catch_up()
        assert workers.handed, "no merge was handed the pass"
        # counted where they are read: a table's 100,000 rows made on a thread and freed on the loop, when this frame
        # ends, held the loop 0.28 s of CPU on a slow runner
        counts = {table.name: await asyncio.to_thread(_row_count, shared, table.name) for table in _TABLES}
        assert counts == {_KEYED: _PASS, _ROWED: _PASS}
        return sum(workers.handed)
    finally:
        follower.stop()
        await shared.close()


async def test_the_merges_hand_off_holds_no_held_row(_volume: Path) -> None:
    """Flips if what the serving process hands a pass's merges grows with the copy's rows of its keys (1,000 against
    100,000 of the same 100,000 keys): the worker reads them off the copy's store, so only the keys cross."""
    few = await _handed_bytes(_volume, "held-a", 1_000)
    many = await _handed_bytes(_volume, "held-b", _PASS)
    assert abs(many - few) < 4_096, (few, many)


async def test_the_pass_line_says_what_the_workers_read_of_the_held_rows_probed(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the pass's line (``stage_sources.held_read``) does not say the parts the merge worker searched for a
    pass's held rows and the rows it probed, or if those rows grow with the copy's kept rows (both states' 1,500 a
    table) past the change's binary searches. Why (dev replay 8, 2026-12-11): the stage grew with the rows the copy
    keeps, its held read hashing the whole table, and the line could not say so."""
    shared = await asyncio.to_thread(SharedCopy, list(_TABLES), rules=dict(_RULES))
    follower, _, log, scopes = await asyncio.to_thread(_built, shared, COPY_WORKERS)
    night = _Night(_volume, log, "held-read")
    changed = 10
    try:
        follower.register()
        await shared.started()
        await follower.warm()
        assert await follower.catch_up()
        for state in ("VA", "IL"):
            await asyncio.to_thread(night.upserts, state, range(_GEOS), 10, "first", ("state", "votes", "note"))
            scopes.commit(f"state:{state}")
        assert await follower.catch_up()
        await asyncio.to_thread(night.upserts, "VA", range(changed), 20, "again", ("state", "votes"))
        scopes.commit("state:VA")
        with caplog.at_level(logging.INFO, logger=copy_follower.__name__):
            assert await follower.catch_up()
        lines = [record for record in caplog.records if record.getMessage() == "copy follower pass applied"]
        assert lines, "no pass line"
        read = lines[-1].extra_data["stage_sources"]["held_read"]  # type: ignore[attr-defined]
        # three reads, each of VA's part alone: the keyed table's held rows, the rowed table's held rows and its key
        # and scope columns. Each key a binary search of a 1,500-row part, plus the rowed table's locator values
        # searched over its two locator parts; never the 3,000 rows a table keeps
        searched = changed * (math.ceil(math.log2(_GEOS + 1)) + 1)
        bound = 3 * searched + 2 * changed * 2 * (math.ceil(math.log2(2)) + 1)
        assert read["parts"] == 3, read
        assert read["unordered_parts"] == 0, read
        assert 0 < read["rows_probed"] <= bound, (read, bound)
    finally:
        follower.stop()
        await shared.close()


class _Ends(ProcessWorkers):
    """the copy's worker (the shared one); once armed, a merge fails before it runs, its worker dies after it wrote its
    slot, or it never answers."""

    def __init__(self, how: str) -> None:
        super().__init__(workers=1, name=f"test copy follower, {how}")
        self.how = how
        self.armed = False
        self.started = asyncio.Event()

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        if job is not merged_job or not self.armed:
            return await COPY_WORKERS.run(job, *args, inline=inline)
        self.started.set()
        if self.how == "failed":
            raise RuntimeError("the merge failed")
        if self.how == "cancelled":
            await asyncio.Event().wait()
        answer = await COPY_WORKERS.run(job, *args, inline=inline)
        if self.how == "died":
            raise BrokenProcessPool("the merge's worker died")
        return answer


@pytest.mark.parametrize("how", ["answered", "failed", "died", "cancelled"])
async def test_the_passs_version_is_let_go_however_its_merge_ends(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Flips if the version a pass leases for its merge's held rows is kept once the merge answered, failed, its
    worker died or the pass was cancelled, or if a store file of the pass is left after a sweep."""
    taken: list[SharedLease] = []
    let_go: list[SharedLease] = []
    real_version = SharedCopyStages.merged_rows_version
    real_release = SharedLease.release

    def version(self: SharedCopyStages) -> SharedLease:
        lease = real_version(self)
        taken.append(lease)
        return lease

    def release(self: SharedLease) -> None:
        let_go.append(self)
        real_release(self)

    monkeypatch.setattr(SharedCopyStages, "merged_rows_version", version)
    monkeypatch.setattr(SharedLease, "release", release)
    workers = _Ends(how)
    shared = await asyncio.to_thread(SharedCopy, list(_TABLES), rules=dict(_RULES))
    follower, _, log, scopes = await asyncio.to_thread(_built, shared, workers)
    night = _Night(_volume, log, how)
    try:
        follower.register()
        await shared.started()
        await follower.warm()
        assert await follower.catch_up()
        await asyncio.to_thread(night.upserts, "VA", range(50), 10, "first", ("state", "votes", "note"))
        scopes.commit("state:VA")
        assert await follower.catch_up()
        # updates of keys the copy holds: their held rows read for the merge
        await asyncio.to_thread(night.upserts, "VA", range(0, 50, 2), 1_000, None, ("votes",))
        scopes.commit("state:VA")
        workers.armed = True
        before = len(taken)
        if how == "answered":
            assert await follower.catch_up()
        elif how == "failed":
            with pytest.raises(RuntimeError, match="the merge failed"):
                await follower.catch_up()
        elif how == "died":
            with pytest.raises(BrokenProcessPool):
                await follower.catch_up()
        else:
            passing = asyncio.ensure_future(follower.catch_up())
            await asyncio.wait_for(workers.started.wait(), 30)
            passing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await passing
        assert workers.started.is_set()
        assert len(taken) > before, "the pass leased no version for its merge"
        kept = [lease for lease in taken if not any(lease is gone for gone in let_go)]
        assert kept == [], f"{len(kept)} version lease(s) kept after the merge {how}"
        status = shared.store.status()
        assert (status["slots_open"], status["pieces_open"]) == (0, 0)
        assert await asyncio.to_thread(_segment_files, shared.store) == []
    finally:
        follower.stop()
        await shared.close()
