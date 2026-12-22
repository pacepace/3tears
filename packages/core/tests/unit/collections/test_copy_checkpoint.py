"""a copy's checkpoint loads each table on its own and writes only what changed.

The contract this pins (:mod:`threetears.core.collections.copy_checkpoint`):

- a table whose parts do not read back loads from the previous checkpoint, with that one's mark; with no previous it
  is left out as ``cold_start`` and every other table loads;
- a table whose schema digest differs is left out as ``schema_change``; the rest load;
- a write rewrites only the (table, scope) parts changed since this replica's last checkpoint and names the others'
  objects again; a table with no scope has its one part patched by the touched keys alone; a change of unknown tables
  writes every part;
- a table is read whole from the copy only at its cold start, a schema change or a whole read of it, each counted by
  why; a replica whose parts the newest no longer names writes nothing, never rereading whole what the newest holds;
- a derived table is rewritten only in the scopes the followed tables' changes touched;
- a failed or beaten write keeps what it was to write, for the next;
- no retire takes an object the newest or the previous checkpoint names;
- two code versions keep each other's tables in the one pointer, and each loads what it reads the same way.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import ExitStack, asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")
ipc = pytest.importorskip("pyarrow.ipc")

from prometheus_client import REGISTRY  # noqa: E402

from threetears.core.cache.duckdb import STAGE_PREFIX, DuckDBBackend, StagedChange  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import copy_checkpoint  # noqa: E402
from threetears.core.collections.copy_checkpoint import (  # noqa: E402
    COLD_START,
    SCHEMA_CHANGE,
    CopyCheckpoints,
    StagedCheckpoint,
)
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_reads import PinnedCopy  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.sql_fragments import quote_identifier, unnest_key_join  # noqa: E402
from threetears.nats import ObjectStoreFullError  # noqa: E402

_VOTES = "votes"
_RACES = "races"
_NEEDLES = "needles"
_TOTALS = "totals"
_VOTES_KEY = ("state", "geo_id")
_RACES_KEY = ("race_id",)
#: a whole read because the follower read the table whole (copy_checkpoint_whole_writes_total's why)
_WHOLE_TOUCH = "whole_touch"
_KEYS = {_VOTES: _VOTES_KEY, _RACES: _RACES_KEY, _NEEDLES: _VOTES_KEY, _TOTALS: _RACES_KEY}


def _slow(site: str) -> int:
    """the times ``site`` took its slow path in this process (``threetears_slow_path_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_total", {"site": site}) or 0)


def _metadata(*, share: bool = False) -> MetaData:
    metadata = MetaData()
    columns: list[SaColumn[Any]] = [
        SaColumn("state", String(8), primary_key=True),
        SaColumn("geo_id", BigInteger, primary_key=True),
        SaColumn("votes", BigInteger),
    ]
    if share:
        columns.append(SaColumn("share", BigInteger))
    Table(_VOTES, metadata, *columns, info={L1_EVICTION_INFO: TEST_L1_TABLE})
    Table(
        _RACES,
        metadata,
        SaColumn("race_id", BigInteger, primary_key=True),
        SaColumn("name", String(32)),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    # two tables an owner derives from the followed ones: one by state, one with no scope
    Table(
        _NEEDLES,
        metadata,
        SaColumn("state", String(8), primary_key=True),
        SaColumn("geo_id", BigInteger, primary_key=True),
        SaColumn("votes", BigInteger),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    Table(
        _TOTALS,
        metadata,
        SaColumn("race_id", BigInteger, primary_key=True),
        SaColumn("name", String(32)),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    return metadata


def _tables(*, share: bool = False) -> list[FollowedTable]:
    votes = [
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ]
    if share:
        votes.append(Column(name="share", column_type=BIGINT_TYPE))
    return [
        FollowedTable(name=_VOTES, key=_VOTES_KEY, columns=tuple(votes), scope=("state", "state:")),
        FollowedTable(
            name=_RACES,
            key=_RACES_KEY,
            columns=(Column(name="race_id", column_type=BIGINT_TYPE), Column(name="name", column_type=STRING_TYPE)),
        ),
    ]


def _needles(*, scoped: bool = True) -> FollowedTable:
    votes = _tables()[0]
    return FollowedTable(name=_NEEDLES, key=_VOTES_KEY, columns=votes.columns, scope=votes.scope if scoped else None)


def _totals() -> FollowedTable:
    return FollowedTable(name=_TOTALS, key=_RACES_KEY, columns=_tables()[1].columns)


class _Store:
    """an Object Store in memory; a put can be made to fail, and its room bounded."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_put_at: int | None = None
        self.puts = 0
        self.retired: list[str] = []
        #: the most bytes the objects may hold together; None for no bound
        self.room: int | None = None
        #: each room asked for (``require_room``), the objects named in it
        self.asked: list[list[tuple[str, int]]] = []

    async def require_room(self, objects: Sequence[tuple[str, int]]) -> int:
        self.asked.append(list(objects))
        needed = sum(size for _, size in objects)
        held = sum(len(data) for data in self.objects.values())
        if objects and self.room is not None and held + needed > self.room:
            raise ObjectStoreFullError("no room", bucket="objects", name=objects[0][0])
        return needed

    async def put(self, name: str, data: bytes) -> None:
        self.puts += 1
        if self.fail_put_at is not None and self.puts == self.fail_put_at:
            raise ConnectionError("the store went away mid-write")
        self.objects[name] = data

    async def get(self, name: str) -> bytes:
        return self.objects[name]

    async def list_names(self, *, prefix: str = "") -> list[str]:
        return [n for n in self.objects if n.startswith(prefix)]

    async def retire(self, names: list[str]) -> None:
        self.retired.extend(names)
        for name in names:
            self.objects.pop(name, None)


class _Pointers:
    """a pointer bucket in memory: create-if-absent and compare-and-set by revision."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[bytes, int]] = {}
        self.revision = 0

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        return self.entries.get(key)

    async def create(self, *, key: str, value: bytes, ttl: Any = None) -> int | None:
        if key in self.entries:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def update(self, *, key: str, value: bytes, revision: int, ttl: Any = None) -> int | None:
        held = self.entries.get(key)
        if held is None or held[1] != revision:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: Any = None) -> bool:
        return self.entries.pop(key, None) is not None

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        return [k for k in self.entries if k.startswith(prefix)]


def _votes(rows: Sequence[tuple[str, int, int]], *, share: bool = False) -> Any:
    columns: dict[str, Any] = {
        "state": pa.array([r[0] for r in rows], pa.string()),
        "geo_id": pa.array([r[1] for r in rows], pa.int64()),
        "votes": pa.array([r[2] for r in rows], pa.int64()),
    }
    if share:
        columns["share"] = pa.array([1] * len(rows), pa.int64())
    return pa.table(columns)


def _key_table(key: Sequence[str], keys: Iterable[Sequence[str]]) -> Any:
    """touched keys as the follower hands them to ``applied``: one Arrow table of the key columns as text."""
    held = list(keys)
    return pa.table({column: pa.array([k[at] for k in held], pa.string()) for at, column in enumerate(key)})


def _race_keys(*race_ids: int) -> Any:
    """``races``' touched keys, by race id."""
    return _key_table(_RACES_KEY, [(str(race_id),) for race_id in race_ids])


def _races(rows: Sequence[tuple[int, str]]) -> Any:
    return pa.table(
        {"race_id": pa.array([r[0] for r in rows], pa.int64()), "name": pa.array([r[1] for r in rows], pa.string())}
    )


class _Copy:
    """a follower's copy as a checkpoint sees it: a DuckDB, each change applied with a mark, and a read giving the
    stamp and the table marks of the change it holds."""

    def __init__(self, *, share: bool = False) -> None:
        self.share = share
        self.backend = DuckDBBackend()
        self.backend.initialize(_metadata(share=share))
        self.mark = 0
        self.marks: dict[str, str | None] = {}
        self.stamps: dict[int, tuple[Any, Mapping[str, str | None]]] = {}
        #: every statement a checkpoint write ran on the copy, and its parameters
        self.statements: list[tuple[str, Any]] = []

    def put(self, table: str, rows: Any, mark: str, stamp: int) -> None:
        key = _KEYS[table]
        stage = f"{STAGE_PREFIX}{table}__rows"
        self.backend.drop_stage(stage)
        self.backend.stage_rows(stage, table, rows, key)
        self.mark += 1
        self.backend.apply_staged(
            [StagedChange(table=table, key=key, rows=stage, whole=True, whole_kind="cold_start")], mark=self.mark
        )
        self.marks[table] = mark
        self.stamps[self.mark] = (stamp, dict(self.marks))

    def load(self, staged: StagedCheckpoint) -> None:
        self.mark += 1
        self.backend.apply_staged(staged.changes, mark=self.mark)
        self.marks.update(staged.marks)
        self.stamps[self.mark] = (staged.stamp, dict(staged.marks))

    @asynccontextmanager
    async def read(self) -> AsyncIterator[tuple[PinnedCopy, Any, Mapping[str, str | None]]]:
        """the state the copy holds, pinned as a follower pins it, its jobs run here on a snapshot cursor that records
        every statement a write runs on it (a follower's run in a query worker: the same jobs, unrecorded)."""
        state = await asyncio.to_thread(_RecordingPin.opened, self.backend, self.statements)
        try:
            mark = state.mark
            stamp, marks = self.stamps.get(mark, (None, {})) if mark is not None else (None, {})
            yield state, stamp, marks
        finally:
            await state.close()

    def held(self, table: str) -> list[tuple[Any, ...]]:
        columns = "state, geo_id, votes" if _KEYS[table] == _VOTES_KEY else "race_id, name"
        with self.backend.read_snapshot() as cursor:
            return sorted(cursor.execute(f"SELECT {columns} FROM {table}").fetchall())  # noqa: S608


class _RecordingPin:
    """one applied state of the copy, as a checkpoint write pins it (``copy_reads.PinnedCopy``): its jobs run on a
    snapshot cursor of the test's DuckDB, on a thread, each statement recorded; its mark read on the cursor itself,
    unrecorded. A test fixture: a follower's pin is a leased version whose jobs run in a query worker."""

    def __init__(self, stack: ExitStack, cursor: Any, mark: int | None, statements: list[tuple[str, Any]]) -> None:
        self._stack = stack
        self._cursor = cursor
        self._mark = mark
        self._statements = statements

    @classmethod
    def opened(cls, backend: DuckDBBackend, statements: list[tuple[str, Any]]) -> _RecordingPin:
        stack = ExitStack()
        cursor = stack.enter_context(backend.read_snapshot())
        return cls(stack, cursor, backend.staged_mark(cursor), statements)

    @property
    def mark(self) -> int | None:
        return self._mark

    def _run(self, job: Any, args: Sequence[Any], tables: Mapping[str, Any] | None) -> Any:
        named = tuple(() if tables is None else tables.items())
        for name, table in named:
            self._cursor.register(name, table)
        try:
            answer = job(_Recording(self._cursor, self._statements), args)
            if isinstance(answer, pa.Table):
                return answer
            return answer.read_all() if isinstance(answer, pa.RecordBatchReader) else answer.fetch_arrow_table()
        finally:
            for name, _ in named:
                self._cursor.unregister(name)

    async def run_job(self, job: Any, args: Sequence[Any] = (), *, tables: Mapping[str, Any] | None = None) -> Any:
        return await asyncio.to_thread(self._run, job, args, tables)

    async def fingerprint(
        self,
        job: Any,
        args: Sequence[Any],
        kinds: tuple[tuple[str, str], ...],
        *,
        tables: Mapping[str, Any] | None = None,
    ) -> str:
        raise AssertionError("a checkpoint write takes no fingerprint")

    async def close(self) -> None:
        await asyncio.to_thread(self._stack.close)


class _Recording:
    """a read's cursor that records each statement run on it."""

    def __init__(self, cursor: Any, statements: list[tuple[str, Any]]) -> None:
        self.cursor = cursor
        self._statements = statements

    def execute(self, sql: str, params: Any = None) -> Any:
        self._statements.append((sql, params))
        return self.cursor.execute(sql) if params is None else self.cursor.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.cursor, name)


def _whole_reads(copy: _Copy, table: str) -> list[str]:
    """the statements a write ran that read ``table`` of the copy whole."""
    return [sql for sql, _ in copy.statements if sql == f'SELECT * FROM "{table}"' or sql == f"SELECT * FROM {table}"]


def _whole_writes(table: str, why: str) -> float:
    return REGISTRY.get_sample_value("copy_checkpoint_whole_writes_total", {"table": table, "why": why}) or 0.0


def _checkpoints(copy: _Copy, store: _Store, pointers: _Pointers, owner: str, *, part_rows: int = 40) -> Any:
    return CopyCheckpoints(
        name="copy",
        tables=_tables(share=copy.share),
        backend=copy.backend,
        store=store,
        pointers=pointers,
        retire=store.retire,
        owner=owner,
        part_rows=part_rows,
    )


def _state(state: str, rows: int, votes: int = 1) -> list[tuple[str, int, int]]:
    return [(state, i, votes) for i in range(rows)]


async def _written_world() -> tuple[_Copy, Any, _Store, _Pointers]:
    """a copy of VA (50 rows: two parts), IL (10) and three races, and its first checkpoint (seq 1)."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10)), "v1", 1)
    copy.put(_RACES, _races([(1, "gov"), (2, "sen"), (3, "house")]), "r1", 1)
    checkpoints = _checkpoints(copy, store, pointers, "a")
    assert await checkpoints.write(copy.read) is not None
    return copy, checkpoints, store, pointers


async def _stage_fresh(store: _Store, pointers: _Pointers, owner: str = "b", *, share: bool = False) -> Any:
    copy = _Copy(share=share)
    checkpoints = _checkpoints(copy, store, pointers, owner)
    staged = await checkpoints.stage()
    copy.load(staged)
    return copy, checkpoints, staged


def _part_names(store: _Store, table: str) -> set[str]:
    return {name for name in store.objects if f"/{table}/" in name}


def _writes(kind: str, outcome: str) -> float:
    return REGISTRY.get_sample_value("copy_checkpoint_writes_total", {"kind": kind, "outcome": outcome}) or 0.0


async def test_a_cold_start_write_of_rows_whose_scopes_interleave_stores_each_scope_apart_and_loads_them_all() -> None:
    """Flips if a whole write's cut by scope puts two scopes' rows in one part, or loses or repeats a row, when the
    copy's rows of a scope do not run together."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    interleaved = [row for pair in zip(_state("VA", 30), _state("IL", 30), strict=True) for row in pair]
    copy.put(_VOTES, _votes(interleaved + _state("TX", 5)), "v1", 1)
    copy.put(_RACES, _races([(1, "gov")]), "r1", 1)
    assert await _checkpoints(copy, store, pointers, "a", part_rows=50).write(copy.read) is not None
    for name in _part_names(store, _VOTES):
        states = set(ipc.open_stream(store.objects[name]).read_all().column("state").to_pylist())
        assert len(states) == 1, (name, states)
    loaded, _, staged = await _stage_fresh(store, pointers)
    assert staged.missing == {}
    assert loaded.held(_VOTES) == copy.held(_VOTES)


# --- loading ---------------------------------------------------------------------------------------


async def test_a_table_whose_parts_do_not_read_back_is_left_out_and_every_other_table_loads() -> None:
    copy, _, store, pointers = await _written_world()
    for name in _part_names(store, _VOTES):
        store.objects[name] = b"broken"
    loaded, _, staged = await _stage_fresh(store, pointers)
    assert staged.missing == {_VOTES: COLD_START}
    assert dict(staged.marks) == {_RACES: "r1"}
    assert staged.stamp == 1
    assert loaded.held(_RACES) == copy.held(_RACES)
    assert loaded.held(_VOTES) == []
    assert loaded.backend.staged_stages() == []


async def test_a_table_whose_parts_do_not_read_back_is_counted_as_a_slow_path_and_a_clean_load_is_not() -> None:
    site = "copy_checkpoint.stage_failed"
    _, _, store, pointers = await _written_world()
    before = _slow(site)
    await _stage_fresh(store, pointers)
    assert _slow(site) == before
    for name in _part_names(store, _VOTES):
        store.objects[name] = b"broken"
    await _stage_fresh(store, pointers)
    assert _slow(site) == before + 1


async def test_a_part_holding_a_key_twice_is_refused_by_the_copys_key_when_it_is_applied() -> None:
    """Flips if a checkpoint part's rows (staged as holding each key once: they were written from the copy's keyed
    table, so no last row of each key is looked for) load a key twice, or drop a row silently, when a part was
    corrupted to hold one key twice: the copy's primary key refuses the apply."""
    copy, _, store, pointers = await _written_world()
    [name, *_] = _part_names(store, _VOTES)
    part = ipc.open_stream(store.objects[name]).read_all()
    doubled = pa.concat_tables([part, part.slice(0, 1)])
    sink = pa.BufferOutputStream()
    with ipc.new_stream(sink, doubled.schema) as writer:
        writer.write_table(doubled)
    store.objects[name] = sink.getvalue().to_pybytes()
    fresh = _Copy()
    staged = await _checkpoints(fresh, store, pointers, "b").stage()
    # the manifest's row count no longer matches the part: the table is left out, read whole from L3
    assert staged.missing == {_VOTES: COLD_START}
    stage = f"{STAGE_PREFIX}{_VOTES}__rows"
    # the copy's DuckDB work off the loop, as a copy makes it: an apply on the loop held it past its stall limit
    await asyncio.to_thread(fresh.backend.drop_stage, stage)
    await asyncio.to_thread(fresh.backend.stage_rows, stage, _VOTES, doubled, _VOTES_KEY, unique_keys=True)
    with pytest.raises(duckdb.ConstraintException):
        await asyncio.to_thread(
            fresh.backend.apply_staged,
            [StagedChange(table=_VOTES, key=_VOTES_KEY, rows=stage, whole=True, whole_kind="cold_start")],
            mark=1,
        )
    assert fresh.held(_VOTES) == []


async def test_a_table_the_newest_cannot_give_loads_from_the_previous_checkpoint_with_its_mark() -> None:
    copy, checkpoints, store, pointers = await _written_world()
    first_votes = copy.held(_VOTES)
    copy.put(_VOTES, _votes(_state("VA", 50, votes=2) + _state("IL", 10)), "v2", 2)
    copy.put(_RACES, _races([(1, "gov"), (2, "sen")]), "r2", 2)
    checkpoints.applied(53, {_VOTES: frozenset({"state:VA"}), _RACES: frozenset()}, {_RACES: _race_keys(3)})
    assert await checkpoints.write(copy.read) is not None
    newest = (await checkpoints.newest())[0]
    for name, _, _ in newest.tables[_VOTES].parts:
        if name not in newest.previous.names():
            store.objects[name] = b"broken"
    loaded, _, staged = await _stage_fresh(store, pointers)
    assert staged.missing == {}
    assert dict(staged.marks) == {_VOTES: "v1", _RACES: "r2"}
    assert staged.stamp == 1  # the oldest checkpoint a table came from
    assert loaded.held(_VOTES) == first_votes
    assert loaded.held(_RACES) == copy.held(_RACES)


async def test_a_table_whose_schema_digest_differs_is_a_schema_change_and_the_rest_load() -> None:
    copy, _, store, pointers = await _written_world()
    loaded, _, staged = await _stage_fresh(store, pointers, share=True)
    assert staged.missing == {_VOTES: SCHEMA_CHANGE}
    assert dict(staged.marks) == {_RACES: "r1"}
    assert loaded.held(_RACES) == copy.held(_RACES)


async def test_no_checkpoint_is_a_cold_start_of_every_table() -> None:
    copy, store, pointers = _Copy(), _Store(), _Pointers()
    staged = await _checkpoints(copy, store, pointers, "a").stage()
    assert not staged.loaded
    assert staged.missing == {_VOTES: COLD_START, _RACES: COLD_START}


# --- writing ---------------------------------------------------------------------------------------


async def test_a_write_rewrites_only_the_touched_scopes_and_names_every_other_part_again() -> None:
    copy, checkpoints, store, pointers = await _written_world()
    first = (await checkpoints.newest())[0]
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=9) + _state("OH", 3)), "v2", 2)
    checkpoints.applied(13, {_VOTES: frozenset({"state:IL", "state:OH"})})
    puts, before = store.puts, _writes("incremental", "written")
    second = await checkpoints.write(copy.read)
    assert second is not None
    assert store.puts - puts == 2  # IL and OH, one part each
    assert _writes("incremental", "written") == before + 1
    va = [part for part in second.tables[_VOTES].parts if part[1] == "state:VA"]
    assert va == [part for part in first.tables[_VOTES].parts if part[1] == "state:VA"]
    assert second.tables[_RACES].parts == first.tables[_RACES].parts
    assert second.tables[_VOTES].mark == "v2"
    loaded, _, staged = await _stage_fresh(store, pointers)
    assert staged.missing == {}
    assert loaded.held(_VOTES) == copy.held(_VOTES)
    assert loaded.held(_RACES) == copy.held(_RACES)


async def test_a_touched_table_with_no_scope_is_patched_by_its_keys_and_untouched_tables_are_not() -> None:
    copy, checkpoints, store, _ = await _written_world()
    first = (await checkpoints.newest())[0]
    copy.put(_RACES, _races([(1, "gov"), (4, "ag")]), "r2", 2)
    checkpoints.applied(2, {_RACES: frozenset()}, {_RACES: _race_keys(2, 3, 4)})
    second = await checkpoints.write(copy.read)
    assert second is not None
    assert second.tables[_VOTES].parts == first.tables[_VOTES].parts
    assert not set(n for n, _, _ in second.tables[_RACES].parts) & first.names()


async def test_a_scope_whose_rows_all_left_drops_out_of_the_checkpoint() -> None:
    copy, checkpoints, store, pointers = await _written_world()
    copy.put(_VOTES, _votes(_state("VA", 50)), "v2", 2)
    checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
    second = await checkpoints.write(copy.read)
    assert {part[1] for part in second.tables[_VOTES].parts} == {"state:VA"}
    loaded, _, _ = await _stage_fresh(store, pointers)
    assert loaded.held(_VOTES) == copy.held(_VOTES)


async def test_a_failed_write_keeps_what_it_was_to_write_for_the_next() -> None:
    copy, checkpoints, store, pointers = await _written_world()
    copy.put(_VOTES, _votes(_state("VA", 50, votes=3) + _state("IL", 10)), "v2", 2)
    checkpoints.applied(50, {_VOTES: frozenset({"state:VA"})})
    assert checkpoints.due()
    store.fail_put_at = store.puts + 2
    before = _writes("incremental", "failed")
    with pytest.raises(ConnectionError):
        await checkpoints.write(copy.read)
    assert _writes("incremental", "failed") == before + 1
    assert checkpoints.due()
    store.fail_put_at = None
    puts = store.puts
    assert await checkpoints.write(copy.read) is not None
    assert store.puts - puts == 2  # VA again, both its parts; nothing else
    assert not checkpoints.due()
    loaded, _, _ = await _stage_fresh(store, pointers)
    assert loaded.held(_VOTES) == copy.held(_VOTES)


async def test_a_checkpoint_the_store_has_no_room_for_is_refused_before_its_first_part() -> None:
    """Flips if a write puts any part of a checkpoint the Object Store cannot hold whole: the store's own refusal,
    met part way, left some parts written and then retired, and the next write met it again."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10)), "v1", 1)
    copy.put(_RACES, _races([(1, "gov"), (2, "sen")]), "r1", 1)
    checkpoints = _checkpoints(copy, store, pointers, "a")
    store.room = 1
    before = _writes("full", "failed")
    with pytest.raises(ObjectStoreFullError):
        await checkpoints.write(copy.read)
    assert (store.puts, store.retired, store.objects) == (0, [], {})
    assert _writes("full", "failed") == before + 1
    assert await checkpoints.newest() is None
    store.room = None
    assert await checkpoints.write(copy.read) is not None
    # the room asked for is every part the write then put, by name and bytes
    assert sorted(store.asked[-1]) == sorted((name, len(data)) for name, data in store.objects.items())


async def test_an_incremental_write_asks_room_for_its_new_parts_alone() -> None:
    copy, checkpoints, store, _ = await _written_world()
    copy.put(_VOTES, _votes(_state("VA", 50, votes=3) + _state("IL", 10)), "v2", 2)
    checkpoints.applied(50, {_VOTES: frozenset({"state:VA"})})
    held = set(store.objects)
    assert await checkpoints.write(copy.read) is not None
    new = {name: data for name, data in store.objects.items() if name not in held}
    assert len(new) == 2  # VA's two parts
    assert sorted(store.asked[-1]) == sorted((name, len(data)) for name, data in new.items())


async def test_a_write_beaten_to_the_pointer_keeps_what_it_was_to_write() -> None:
    copy, checkpoints, store, pointers = await _written_world()
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=4)), "v2", 2)
    checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
    real_update = pointers.update

    async def beaten(*, key: str, value: bytes, revision: int, ttl: Any = None) -> int | None:
        if key == checkpoints.base:  # another replica moves the pointer first, once
            pointers.update = real_update  # type: ignore[method-assign]
            held = pointers.entries[key]
            await real_update(key=key, value=held[0], revision=held[1])
        return await real_update(key=key, value=value, revision=revision, ttl=ttl)

    pointers.update = beaten  # type: ignore[method-assign]
    named = set(store.objects)
    assert await checkpoints.write(copy.read) is None
    assert set(store.objects) == named
    puts = store.puts
    assert await checkpoints.write(copy.read) is not None
    assert store.puts - puts == 1  # IL again, which the beaten write took; nothing else
    loaded, _, _ = await _stage_fresh(store, pointers)
    assert loaded.held(_VOTES) == copy.held(_VOTES)


async def test_no_retire_takes_an_object_the_newest_or_the_previous_checkpoint_names() -> None:
    copy, checkpoints, store, _ = await _written_world()
    seen: list[set[str]] = [(await checkpoints.newest())[0].names()]
    for version in range(2, 6):
        copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=version)), f"v{version}", version)
        checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
        written = await checkpoints.write(copy.read)
        assert written is not None
        seen.append(written.names())
        assert written.live() <= set(store.objects)
        # what only the checkpoint before the previous named is gone
        if len(seen) >= 3:
            assert not (seen[-3] - seen[-2] - seen[-1]) & set(store.objects)
    assert set(store.objects) == seen[-1] | seen[-2]


async def test_two_writers_of_one_sequence_never_write_the_same_object() -> None:
    copy, checkpoints, store, pointers = await _written_world()
    names = (await checkpoints.newest())[0].names()
    assert all(name.split("/")[2] == "a" for name in names)


async def test_a_table_left_out_of_the_load_makes_a_checkpoint_due() -> None:
    _, _, store, pointers = await _written_world()
    for name in _part_names(store, _VOTES):
        store.objects[name] = b"broken"
    _, checkpoints, staged = await _stage_fresh(store, pointers)
    assert staged.missing == {_VOTES: COLD_START}
    assert checkpoints.due()


# --- two code versions -----------------------------------------------------------------------------


async def test_two_code_versions_keep_each_others_tables_and_each_loads_what_it_reads_the_same_way() -> None:
    old, _, store, pointers = await _written_world()
    # a newer version, whose votes has another column, starts: votes is a schema change; races loads
    new, checkpoints, staged = await _stage_fresh(store, pointers, share=True)
    assert staged.missing == {_VOTES: SCHEMA_CHANGE}
    assert checkpoints.due()
    # a checkpoint before it has read votes again keeps the old version's votes as it was
    new.put(_RACES, _races([(1, "gov")]), "r2", 2)
    checkpoints.applied(1, {_RACES: frozenset()}, {_RACES: _race_keys(2, 3)})
    kept = await checkpoints.write(new.read)
    assert kept is not None
    assert kept.tables[_VOTES] == kept.previous.tables[_VOTES]
    # once it has read votes whole, its checkpoint holds its own
    new.put(_VOTES, _votes(_state("VA", 5), share=True), "v2", 2)
    checkpoints.applied(5, {_VOTES: None}, whys={_VOTES: "reset"})
    assert checkpoints.due()
    before = _whole_writes(_VOTES, SCHEMA_CHANGE)
    mine = await checkpoints.write(new.read)
    assert _whole_writes(_VOTES, SCHEMA_CHANGE) == before + 1
    assert mine is not None and mine.tables[_VOTES].digest != kept.tables[_VOTES].digest
    # an old-version replica starting now loads votes from the previous checkpoint, which it reads the same way
    loaded, _, again = await _stage_fresh(store, pointers, "c")
    assert again.missing == {}
    assert loaded.held(_VOTES) == old.held(_VOTES)
    assert dict(again.marks) == {_VOTES: "v1", _RACES: "r2"}


async def test_a_writer_keeps_the_entry_of_a_table_it_does_not_follow() -> None:
    _, _, store, pointers = await _written_world()
    copy = _Copy()
    only_races = CopyCheckpoints(
        name="copy",
        tables=[t for t in _tables() if t.name == _RACES],
        backend=copy.backend,
        store=store,
        pointers=pointers,
        retire=store.retire,
        owner="d",
        part_rows=40,
    )
    copy.load(await only_races.stage())
    copy.put(_RACES, _races([(9, "mayor")]), "r2", 2)
    only_races.applied(1, {_RACES: frozenset()}, {_RACES: _race_keys(1, 2, 3, 9)})
    written = await only_races.write(copy.read)
    assert written is not None and written.previous is not None
    assert written.tables[_VOTES] == written.previous.tables[_VOTES]


# --- reading no more than changed ------------------------------------------------------------------


async def test_a_one_key_change_to_a_table_with_no_scope_patches_its_part_by_that_key_reading_only_it() -> None:
    copy, checkpoints, store, pointers = await _written_world()
    first = (await checkpoints.newest())[0]
    copy.put(_RACES, _races([(1, "gov"), (2, "senate"), (3, "house")]), "r2", 2)
    checkpoints.applied(1, {_RACES: frozenset()}, {_RACES: _race_keys(2)})
    copy.statements.clear()
    second = await checkpoints.write(copy.read)
    assert second is not None
    (old_name, _, _), (new_name, _, _) = first.tables[_RACES].parts[0], second.tables[_RACES].parts[0]
    old = ipc.open_stream(store.objects[old_name]).read_all()
    new = ipc.open_stream(store.objects[new_name]).read_all()
    old_rows, new_rows = set(zip(*old.to_pydict().values())), set(zip(*new.to_pydict().values()))
    assert old_rows - new_rows == {(2, "sen")} and new_rows - old_rows == {(2, "senate")}
    # the copy was read by the touched keys alone, handed over as Arrow (a relation the read semi-joins, never a
    # Python list a key); nothing of it whole. That the read held key 2 alone is the part's change above
    copy_reads = [(sql, params) for sql, params in copy.statements if '"races"' in sql]
    assert len(copy_reads) == 1 and 'WHERE (t."race_id") IN (SELECT CAST(k1 AS bigint)' in copy_reads[0][0]
    assert not _whole_reads(copy, _RACES) and not _whole_reads(copy, _VOTES)
    loaded, _, _ = await _stage_fresh(store, pointers)
    assert loaded.held(_RACES) == copy.held(_RACES)


async def test_a_touched_scope_is_read_by_its_scope_column_alone() -> None:
    copy, checkpoints, _, _ = await _written_world()
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=2)), "v2", 2)
    checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
    copy.statements.clear()
    assert await checkpoints.write(copy.read) is not None
    assert [params for _, params in copy.statements if '"votes"' in _] == [[["IL"]]]
    assert not _whole_reads(copy, _VOTES) and not any("SELECT DISTINCT" in sql for sql, _ in copy.statements)


async def test_a_table_with_no_scope_touched_without_its_keys_is_refused() -> None:
    _, checkpoints, _, _ = await _written_world()
    with pytest.raises(ValueError, match="races"):
        checkpoints.applied(1, {_RACES: frozenset()})


async def test_a_whole_read_is_counted_by_why_and_only_cold_start_schema_change_or_a_whole_touch_reads_whole() -> None:
    before = {table: _whole_writes(table, COLD_START) for table in (_VOTES, _RACES)}
    copy, checkpoints, _, _ = await _written_world()
    assert {table: _whole_writes(table, COLD_START) for table in (_VOTES, _RACES)} == {
        table: count + 1 for table, count in before.items()
    }
    # the follower read votes whole (a reset, say): written whole, counted so
    copy.put(_VOTES, _votes(_state("VA", 3)), "v2", 2)
    checkpoints.applied(3, {_VOTES: None}, whys={_VOTES: "reset"})
    touched = _whole_writes(_VOTES, _WHOLE_TOUCH)
    copy.statements.clear()
    assert await checkpoints.write(copy.read) is not None
    assert _whole_writes(_VOTES, _WHOLE_TOUCH) == touched + 1
    assert _whole_reads(copy, _VOTES) and not _whole_reads(copy, _RACES)
    # a keyed change after it reads nothing whole
    copy.put(_VOTES, _votes(_state("VA", 3) + _state("OH", 1)), "v3", 3)
    checkpoints.applied(1, {_VOTES: frozenset({"state:OH"})})
    copy.statements.clear()
    assert await checkpoints.write(copy.read) is not None
    assert not _whole_reads(copy, _VOTES) and not _whole_reads(copy, _RACES)


async def _rewrite_everything(copy: _Copy, checkpoints: Any, version: int) -> None:
    copy.put(_VOTES, _votes(_state("VA", 50, votes=version) + _state("IL", 10, votes=version)), f"v{version}", version)
    copy.put(_RACES, _races([(1, f"gov{version}"), (2, "sen"), (3, "house")]), f"r{version}", version)
    checkpoints.applied(61, {_VOTES: frozenset({"state:VA", "state:IL"}), _RACES: frozenset()}, {_RACES: _race_keys(1)})
    assert await checkpoints.write(copy.read) is not None


async def test_a_replica_whose_parts_the_newest_no_longer_names_writes_nothing_and_reads_nothing_whole() -> None:
    copy, writer, store, pointers = await _written_world()
    other, late, _ = await _stage_fresh(store, pointers)
    # the first replica writes twice, every part anew: what the second loaded is retired
    await _rewrite_everything(copy, writer, 2)
    await _rewrite_everything(copy, writer, 3)
    other.put(_RACES, _races([(1, "gov"), (2, "sen")]), "r9", 9)
    late.applied(1, {_RACES: frozenset()}, {_RACES: _race_keys(3)})
    skipped = _writes("incremental", "skipped")
    other.statements.clear()
    newest = (await late.newest())[0]
    assert await late.write(other.read) is None
    assert _writes("incremental", "skipped") == skipped + 1
    assert not other.statements  # not a read of the copy, whole or keyed
    assert (await late.newest())[0].seq == newest.seq
    assert not late.due()  # it writes none until it loads again


async def test_a_replica_whose_parts_the_previous_still_names_writes_on_them() -> None:
    copy, writer, store, pointers = await _written_world()
    other, late, _ = await _stage_fresh(store, pointers)
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=5)), "v2", 2)
    writer.applied(10, {_VOTES: frozenset({"state:IL"})})
    assert await writer.write(copy.read) is not None
    # the second replica, on the first checkpoint's parts (the previous now), writes what it changed since
    other.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=5) + _state("OH", 2)), "v3", 3)
    other.put(_RACES, _races([(1, "gov"), (2, "sen"), (3, "house")]), "r1", 3)
    late.applied(12, {_VOTES: frozenset({"state:IL", "state:OH"})})
    other.statements.clear()
    written = await late.write(other.read)
    assert written is not None
    assert not _whole_reads(other, _VOTES) and not _whole_reads(other, _RACES)
    loaded, _, _ = await _stage_fresh(store, pointers, "c")
    assert loaded.held(_VOTES) == other.held(_VOTES)
    assert loaded.held(_RACES) == other.held(_RACES)


def _derived_checkpoints(copy: _Copy, store: _Store, pointers: _Pointers, owner: str, *derived: FollowedTable) -> Any:
    checkpoints = CopyCheckpoints(
        name="copy",
        tables=[_tables()[0], *derived],
        backend=copy.backend,
        store=store,
        pointers=pointers,
        retire=store.retire,
        owner=owner,
        part_rows=40,
    )
    checkpoints.follow([_VOTES])
    return checkpoints


async def _derived_world(*derived: FollowedTable) -> tuple[_Copy, Any, _Store, _Pointers]:
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10)), "v1", 1)
    copy.put(_RACES, _races([(1, "gov"), (2, "sen")]), "r1", 1)
    copy.put(_NEEDLES, _votes(_state("VA", 50) + _state("IL", 10)), "n", 1)
    copy.put(_TOTALS, _races([(1, "gov"), (2, "sen")]), "t", 1)
    checkpoints = _derived_checkpoints(copy, store, pointers, "a", *derived)
    assert await checkpoints.write(copy.read) is not None
    return copy, checkpoints, store, pointers


def _derive(copy: _Copy, needles: Iterable[tuple[str, int, int]]) -> None:
    copy.put(_NEEDLES, _votes(list(needles)), "n", copy.mark)


async def test_a_derived_table_is_rewritten_only_in_the_scopes_the_followed_tables_touched() -> None:
    copy, checkpoints, store, pointers = await _derived_world(_needles())
    first = (await checkpoints.newest())[0]
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=7)), "v2", 2)
    _derive(copy, _state("VA", 50) + _state("IL", 10, votes=7))
    checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
    copy.statements.clear()
    second = await checkpoints.write(copy.read)
    assert second is not None
    va = [p for p in second.tables[_NEEDLES].parts if p[1] == "state:VA"]
    assert va == [p for p in first.tables[_NEEDLES].parts if p[1] == "state:VA"]
    assert [params for sql, params in copy.statements if '"needles"' in sql] == [[["IL"]]]
    assert not _whole_reads(copy, _NEEDLES)
    # nothing followed changed: every derived part is named again
    copy.statements.clear()
    checkpoints.applied(1, {})
    third = await checkpoints.write(copy.read)
    assert third is not None and third.tables[_NEEDLES].parts == second.tables[_NEEDLES].parts
    assert not [sql for sql, _ in copy.statements if '"needles"' in sql]


async def test_a_derived_table_named_by_its_own_prefix_is_rewritten_in_the_followed_tables_scopes() -> None:
    # a followed table and a derived table may name the same scope value with different prefixes (an LSF table's
    # ``lsf:state:IL`` beside a panel's ``state:IL``): a touch of the followed table's scope rewrites the derived
    # table's part of that value, or a replica starting from the checkpoint serves the derived table stale
    votes = _tables()[0]
    panel = FollowedTable(name=_NEEDLES, key=_VOTES_KEY, columns=votes.columns, scope=("state", "panel:"))
    copy, checkpoints, _, _ = await _derived_world(panel)
    first = (await checkpoints.newest())[0]
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=7)), "v2", 2)
    _derive(copy, _state("VA", 50) + _state("IL", 10, votes=7))
    checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
    copy.statements.clear()
    second = await checkpoints.write(copy.read)
    assert second is not None
    assert [params for sql, params in copy.statements if '"needles"' in sql] == [[["IL"]]]
    assert [p for p in second.tables[_NEEDLES].parts if p[1] == "panel:VA"] == [
        p for p in first.tables[_NEEDLES].parts if p[1] == "panel:VA"
    ]
    il = [p for p in second.tables[_NEEDLES].parts if p[1] == "panel:IL"]
    assert il and il != [p for p in first.tables[_NEEDLES].parts if p[1] == "panel:IL"]
    assert not _whole_reads(copy, _NEEDLES)


async def test_a_derived_table_is_read_whole_when_a_followed_table_was() -> None:
    copy, checkpoints, _, _ = await _derived_world(_needles())
    copy.put(_VOTES, _votes(_state("VA", 5)), "v2", 2)
    _derive(copy, _state("VA", 5))
    checkpoints.applied(5, {_VOTES: None}, whys={_VOTES: "reset"})
    before = _whole_writes(_NEEDLES, _WHOLE_TOUCH)
    assert await checkpoints.write(copy.read) is not None
    assert _whole_writes(_NEEDLES, _WHOLE_TOUCH) == before + 1


async def test_a_followed_table_with_no_scope_beside_a_derived_table_is_refused_by_name() -> None:
    """Flips if a followed table with no scope is taken beside a derived one: a change of it may reach every scope
    derived from it, which a write could answer only by reading the derived tables whole (a steady-state whole read,
    no cold start). Followed tables with no scope and nothing derived are kept (each patched by key)."""
    checkpoints = CopyCheckpoints(
        name="copy",
        tables=[*_tables(), _needles()],
        backend=_Copy().backend,
        store=_Store(),
        pointers=_Pointers(),
        retire=_Store().retire,
        owner="a",
    )
    with pytest.raises(
        ValueError, match=r"followed tables \['races'\] declare no scope beside derived tables \['needles'\]"
    ):
        checkpoints.follow([_VOTES, _RACES])
    plain = _checkpoints(_Copy(), _Store(), _Pointers(), "b")
    plain.follow([_VOTES, _RACES])


async def test_a_derived_table_with_no_scope_is_refused_by_name() -> None:
    copy = _Copy()
    with pytest.raises(ValueError, match="totals"):
        _derived_checkpoints(copy, _Store(), _Pointers(), "a", _totals())


def _kept_needles(bound: int) -> FollowedTable:
    """``needles`` kept across scopes: no scope, at most ``bound`` rows (``FollowedTable.across_scopes``)."""
    return FollowedTable(name=_NEEDLES, key=_VOTES_KEY, columns=_tables()[0].columns, across_scopes=bound)


def _needle_keys(*keys: tuple[str, int]) -> Any:
    """``needles``' keys as the copy's publish names them (``Applied.derived_keys``): its key columns as text."""
    return _key_table(_VOTES_KEY, [(state, str(geo_id)) for state, geo_id in keys])


async def test_a_derived_table_kept_across_scopes_is_taken_and_its_bound_is_held_at_follow() -> None:
    """Flips if a derived table declaring across_scopes is refused for its missing scope, or if a bound past one part,
    or across_scopes on a followed table, is taken."""
    copy = _Copy()
    _derived_checkpoints(copy, _Store(), _Pointers(), "a", _kept_needles(40))
    with pytest.raises(ValueError, match=r"\['needles'\] are kept across scopes past the 40 rows"):
        _derived_checkpoints(copy, _Store(), _Pointers(), "a", _kept_needles(41))
    kept_votes = FollowedTable(name=_VOTES, key=_VOTES_KEY, columns=_tables()[0].columns, across_scopes=5)
    checkpoints = CopyCheckpoints(
        name="copy",
        tables=[kept_votes, _kept_needles(5)],
        backend=copy.backend,
        store=_Store(),
        pointers=_Pointers(),
        retire=_Store().retire,
        owner="a",
    )
    with pytest.raises(ValueError, match=r"followed tables \['votes'\] declare across_scopes"):
        checkpoints.follow([_VOTES])
    with pytest.raises(ValueError, match="declares a positive row bound, and a scope only by a key column"):
        FollowedTable(
            name=_NEEDLES, key=_VOTES_KEY, columns=_tables()[0].columns, scope=("votes", "s:"), across_scopes=5
        )


async def test_a_change_of_one_key_of_a_table_kept_across_scopes_patches_that_row_alone() -> None:
    """Flips if a change of one key of a table kept across scopes reads it whole, rewrites it by scope, loses or keeps
    stale any other row, or if a start from the checkpoint does not load the same rows."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 5) + _state("IL", 5)), "v1", 1)
    copy.put(_NEEDLES, _votes(_state("VA", 5) + _state("IL", 5)), "n", 1)
    checkpoints = _derived_checkpoints(copy, store, pointers, "a", _kept_needles(40))
    first = await checkpoints.write(copy.read)
    assert first is not None
    assert [part[1] for part in first.tables[_NEEDLES].parts] == [None]  # one part, no scope
    # one IL vote moves; its derived row (IL, 3) with it, and one VA row deleted: the copy names those two keys
    copy.put(_VOTES, _votes(_state("VA", 5) + [("IL", i, 9 if i == 3 else 1) for i in range(5)]), "v2", 2)
    derived = [row for row in _state("VA", 5) if row[1] != 4] + [("IL", i, 9 if i == 3 else 1) for i in range(5)]
    _derive(copy, derived)
    checkpoints.applied(1, {_VOTES: frozenset({"state:IL"})})
    checkpoints.applied(0, {_NEEDLES: frozenset()}, {_NEEDLES: _needle_keys(("IL", 3), ("VA", 4))})
    copy.statements.clear()
    second = await checkpoints.write(copy.read)
    assert second is not None
    assert not _whole_reads(copy, _NEEDLES)
    # the one statement on needles is the keyed read of the two keys (run_joined: the keys bound, no scope column)
    needles = [sql for sql, _ in copy.statements if '"needles"' in sql]
    assert len(needles) == 1 and "IN (SELECT" in needles[0], needles
    (name, scope, rows), *_ = second.tables[_NEEDLES].parts
    assert scope is None and rows == 9 and name != first.tables[_NEEDLES].parts[0][0]
    loaded = _Copy()
    late = _derived_checkpoints(loaded, store, pointers, "b", _kept_needles(40))
    staged = await late.stage()
    assert staged.missing == {}
    loaded.load(staged)
    assert loaded.held(_NEEDLES) == copy.held(_NEEDLES) == sorted(derived)
    # nothing derived since: its part is named again, nothing read
    copy.statements.clear()
    checkpoints.applied(1, {_VOTES: frozenset({"state:VA"})})
    third = await checkpoints.write(copy.read)
    assert third is not None and third.tables[_NEEDLES].parts == second.tables[_NEEDLES].parts
    assert not [sql for sql, _ in copy.statements if '"needles"' in sql]


async def test_a_table_kept_across_scopes_past_its_bound_is_refused_by_name() -> None:
    """Flips if a checkpoint writes a table kept across scopes holding more rows than it declares, or loads one written
    past this version's bound."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 5)), "v1", 1)
    copy.put(_NEEDLES, _votes(_state("VA", 5)), "n", 1)
    with pytest.raises(ValueError, match="needles holds 5 rows, over the 4 it is kept across scopes at"):
        await _derived_checkpoints(copy, store, pointers, "a", _kept_needles(4)).write(copy.read)
    assert not pointers.entries and not store.objects
    assert await _derived_checkpoints(copy, store, pointers, "a", _kept_needles(5)).write(copy.read) is not None
    staged = await _derived_checkpoints(_Copy(), store, pointers, "b", _kept_needles(4)).stage()
    assert staged.missing == {_NEEDLES: COLD_START}


def _per_state_needles(bound: int) -> FollowedTable:
    """``needles`` kept across scopes a part per state (the owner's ruling of 2026-12-11 19:45Z): its state scope, at
    most ``bound`` rows."""
    return FollowedTable(
        name=_NEEDLES, key=_VOTES_KEY, columns=_tables()[0].columns, scope=("state", "state:"), across_scopes=bound
    )


async def test_a_change_of_a_table_kept_across_scopes_a_part_per_state_rewrites_its_states_part_alone() -> None:
    """Flips if a checkpoint of a table kept across scopes in a part per state rewrites a state no derived key named,
    reads the table whole, or loses a row a start loads; or if its entry is recorded under the one-part shape's
    digest (an older code version would load it and fail every patch)."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 5) + _state("IL", 5)), "v1", 1)
    copy.put(_NEEDLES, _votes(_state("VA", 5) + _state("IL", 5)), "n", 1)
    checkpoints = _derived_checkpoints(copy, store, pointers, "a", _per_state_needles(40))
    first = await checkpoints.write(copy.read)
    assert first is not None
    assert sorted(part[1] for part in first.tables[_NEEDLES].parts) == ["state:IL", "state:VA"]
    assert first.tables[_NEEDLES].digest != copy.backend.schema_digest(_NEEDLES)
    derived = _state("VA", 5) + [("IL", i, 9 if i == 3 else 1) for i in range(5)]
    _derive(copy, derived)
    # the copy's publish named one IL key of it; the followed change touched no state of its own
    checkpoints.applied(0, {_NEEDLES: frozenset()}, {_NEEDLES: _needle_keys(("IL", 3))})
    copy.statements.clear()
    second = await checkpoints.write(copy.read)
    assert second is not None
    assert not _whole_reads(copy, _NEEDLES)
    assert [p for p in second.tables[_NEEDLES].parts if p[1] == "state:VA"] == [
        p for p in first.tables[_NEEDLES].parts if p[1] == "state:VA"
    ]
    il = [p for p in second.tables[_NEEDLES].parts if p[1] == "state:IL"]
    assert len(il) == 1 and il[0][2] == 5 and il != [p for p in first.tables[_NEEDLES].parts if p[1] == "state:IL"]
    assert [params for sql, params in copy.statements if '"needles"' in sql] == [[["IL"]]]
    loaded = _Copy()
    staged = await _derived_checkpoints(loaded, store, pointers, "b", _per_state_needles(40)).stage()
    assert staged.missing == {}
    loaded.load(staged)
    assert loaded.held(_NEEDLES) == copy.held(_NEEDLES) == sorted(derived)


async def test_a_one_part_entry_of_a_table_now_kept_a_part_per_state_loads_and_old_code_never_loads_the_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if the rolling upgrade to a part per state breaks either way: a start on the new code must load the one
    part an older code version wrote (no derive again), its first write must write it a part per state (once, from the
    copy, counted as ``reshaped``, read by the schema change's declared read: its declared shape changed, and the
    rolling_upgrade read is gone from 0.98.0), and a start on the older code must refuse the new entry by its digest,
    never load a shape whose every patch it would refuse."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 5) + _state("IL", 5)), "v1", 1)
    copy.put(_NEEDLES, _votes(_state("VA", 5) + _state("IL", 5)), "n", 1)
    old = await _derived_checkpoints(copy, store, pointers, "old", _kept_needles(40)).write(copy.read)
    assert old is not None and [part[1] for part in old.tables[_NEEDLES].parts] == [None]
    # a pod on the new code starts from it
    new_copy = _Copy()
    new = _derived_checkpoints(new_copy, store, pointers, "new", _per_state_needles(40))
    staged = await new.stage()
    assert staged.missing == {}
    new_copy.load(staged)
    assert new_copy.held(_NEEDLES) == copy.held(_NEEDLES)
    before = _whole_writes(_NEEDLES, "reshaped")
    reached: list[str] = []
    for kind, read in list(copy_checkpoint.WHOLE_WRITE_READS.items()):

        def recorded(cursor: Any, table: str, rows: int, *, kind: str = kind, read: Any = read) -> Any:
            reached.append(kind)
            return read(cursor, table, rows)

        monkeypatch.setitem(copy_checkpoint.WHOLE_WRITE_READS, kind, recorded)
    new.applied(1, {_VOTES: frozenset({"state:VA"})})
    written = await new.write(new_copy.read)
    assert written is not None
    assert reached == [copy_checkpoint.SCHEMA_CHANGE]
    assert sorted(part[1] for part in written.tables[_NEEDLES].parts) == ["state:IL", "state:VA"]
    assert _whole_writes(_NEEDLES, "reshaped") == before + 1
    # a pod on the older code starting now is not handed the new shape: its digest differs, the table is left out
    late = await _derived_checkpoints(_Copy(), store, pointers, "late", _kept_needles(40)).stage()
    assert late.missing == {_NEEDLES: copy_checkpoint.SCHEMA_CHANGE}


class _CountingStore(_Store):
    """an Object Store counting the objects read back and the bytes put."""

    def __init__(self) -> None:
        super().__init__()
        self.gets: list[str] = []
        self.put_bytes = 0

    async def get(self, name: str) -> bytes:
        self.gets.append(name)
        return await super().get(name)

    async def put(self, name: str, data: bytes) -> None:
        self.put_bytes += len(data)
        await super().put(name, data)


async def test_a_table_kept_across_scopes_costs_its_part_not_the_copy() -> None:
    """Flips if a change of one key of a table kept across scopes costs anything that grows with the copy beside it:
    a 1,000,000-row followed table in 51 scopes and a 357-row table kept across scopes (7 rows of each scope). The
    write reads one object back (the part), reads one row of the copy by key, puts one object of 357 rows, and runs no
    statement on the followed table; a start reads that one object for it."""
    states = [f"S{n:02d}" for n in range(51)]
    store, pointers = _CountingStore(), _Pointers()
    copy = _Copy()
    # the setup's own work (a 1,000,000-row table built and put) off the loop, as a follower's apply is
    await asyncio.to_thread(_put_big, copy, states)
    copy.put(_NEEDLES, _votes([(state, i, 1) for state in states for i in range(7)]), "n", 1)

    def made(owner: str, on: _Copy) -> Any:
        checkpoints = CopyCheckpoints(
            name="copy",
            tables=[_tables()[0], _kept_needles(500)],
            backend=on.backend,
            store=store,
            pointers=pointers,
            retire=store.retire,
            owner=owner,
        )
        checkpoints.follow([_VOTES])
        return checkpoints

    checkpoints = made("a", copy)
    assert await checkpoints.write(copy.read) is not None
    changed = [(state, i, 5 if (state, i) == ("S17", 3) else 1) for state in states for i in range(7)]
    copy.put(_NEEDLES, _votes(changed), "n", 2)
    checkpoints.applied(0, {_NEEDLES: frozenset()}, {_NEEDLES: _needle_keys(("S17", 3))})
    store.gets.clear()
    puts, put_bytes = store.puts, store.put_bytes
    copy.statements.clear()
    written = await checkpoints.write(copy.read)
    assert written is not None
    assert [name for name in store.gets if f"/{_NEEDLES}/" in name] == store.gets and len(store.gets) == 1
    assert store.puts - puts == 1  # the one part; every votes part named again
    assert store.put_bytes - put_bytes < 16_384  # 357 rows of three columns, compressed
    assert [part[2] for part in written.tables[_NEEDLES].parts] == [357]
    assert not [sql for sql, _ in copy.statements if '"votes"' in sql or " votes " in sql]
    assert not _whole_reads(copy, _NEEDLES)
    # a start: the needles part is one object of 357 rows, beside the followed table's own parts
    loaded = _Copy()
    store.gets.clear()
    staged = await made("b", loaded).stage()
    assert staged.missing == {}
    assert len([name for name in store.gets if f"/{_NEEDLES}/" in name]) == 1
    await asyncio.to_thread(loaded.load, staged)
    assert loaded.held(_NEEDLES) == copy.held(_NEEDLES)


def _put_big(copy: _Copy, states: Sequence[str]) -> None:
    """1,000,000 ``votes`` rows across ``states``, put in ``copy``."""
    per_state = 1_000_000 // len(states) + 1
    copy.put(
        _VOTES,
        pa.table(
            {
                "state": pa.array([state for state in states for _ in range(per_state)][:1_000_000], pa.string()),
                "geo_id": pa.array([i for _ in states for i in range(per_state)][:1_000_000], pa.int64()),
                "votes": pa.array([1] * 1_000_000, pa.int64()),
            }
        ),
        "v1",
        1,
    )


async def test_a_table_with_no_scope_over_one_part_is_refused_by_name() -> None:
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 5)), "v1", 1)
    copy.put(_RACES, _races([(i, "r") for i in range(90)]), "r1", 1)
    checkpoints = _checkpoints(copy, store, pointers, "a")
    with pytest.raises(ValueError, match="races holds 90 rows"):
        await checkpoints.write(copy.read)
    assert not pointers.entries and not store.objects


async def test_a_whole_write_is_reached_only_at_a_cold_start_a_schema_change_or_a_whole_read() -> None:
    """the proof of _batches_cold_start's and _batches_schema_change's declarations: a write reads a table whole from
    the copy only when no checkpoint holds it (the first write), its schema or declared shape changed, or the follower
    read it whole from L3; every steady-state write
    (scopes, a patch by key, a replica writing on the previous checkpoint's parts, a stale replica, a derived table's
    scopes) reads none. A whole read is a statement on the read's cursor reading a table with no filter, the one
    each of them runs."""
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10)), "v1", 1)
    copy.put(_NEEDLES, _votes(_state("VA", 50) + _state("IL", 10)), "n", 1)
    checkpoints = _derived_checkpoints(copy, store, pointers, "a", _needles())
    assert await checkpoints.write(copy.read) is not None

    def reached(read: _Copy = copy) -> list[str]:
        return sorted(table for table in (_VOTES, _RACES, _NEEDLES) if _whole_reads(read, table))

    assert reached() == sorted([_NEEDLES, _VOTES])  # the first checkpoint: every table's cold start
    copy.statements.clear()
    other = _Copy()
    late = _derived_checkpoints(other, store, pointers, "b", _needles())
    other.load(await late.stage())
    # scopes on the writer
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=3)), "v2", 2)
    _derive(copy, _state("VA", 50) + _state("IL", 10, votes=3))
    checkpoints.applied(11, {_VOTES: frozenset({"state:IL"})})
    assert await checkpoints.write(copy.read) is not None
    assert reached() == []
    # and again: the newest checkpoint no longer names the first one's parts
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=4)), "v2b", 2)
    _derive(copy, _state("VA", 50) + _state("IL", 10, votes=4))
    checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
    assert await checkpoints.write(copy.read) is not None
    assert reached() == []
    copy.statements.clear()
    # the second replica writes on the previous checkpoint's parts, then goes stale
    other.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10) + _state("OH", 1)), "v9", 9)
    late.applied(1, {_VOTES: frozenset({"state:OH"})})
    assert await late.write(other.read) is None  # the newest no longer names its parts of every table: stale
    assert not other.statements
    # the follower read votes whole (a reset): that table alone, and what derives from it
    copy.put(_VOTES, _votes(_state("VA", 4)), "v3", 3)
    _derive(copy, _state("VA", 4))
    checkpoints.applied(4, {_VOTES: None}, whys={_VOTES: "reset"})
    assert await checkpoints.write(copy.read) is not None
    assert reached() == [_NEEDLES, _VOTES]
    # a table with no scope (nothing derived beside it) patched by key reads none
    plain = _Copy()
    plain.put(_VOTES, _votes(_state("VA", 5)), "v1", 1)
    plain.put(_RACES, _races([(1, "gov"), (2, "sen")]), "r1", 1)
    patched = _checkpoints(plain, _Store(), _Pointers(), "c")
    assert await patched.write(plain.read) is not None
    plain.statements.clear()
    plain.put(_RACES, _races([(1, "gov"), (2, "senate")]), "r2", 2)
    patched.applied(1, {_RACES: frozenset()}, {_RACES: _race_keys(2)})
    assert await patched.write(plain.read) is not None
    assert reached(plain) == []


async def test_a_table_read_whole_names_why_and_is_written_by_that_situations_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a table read whole with no why is taken, or a checkpoint writing it whole again reads it by another
    situation's declared read than the follower's why (a reset is a cold start, a migration a schema change). From
    0.98.0 no older writer's whole record is read (legacy_whole_record and its rolling_upgrade read are gone), so a
    why the follower no longer reads for is refused."""
    copy, checkpoints, _, _ = await _written_world()
    with pytest.raises(ValueError, match="read whole"):
        checkpoints.applied(1, {_VOTES: None})
    reached: list[str] = []
    for kind, read in list(copy_checkpoint.WHOLE_WRITE_READS.items()):

        def recorded(cursor: Any, table: str, rows: int, *, kind: str = kind, read: Any = read) -> Any:
            reached.append(kind)
            return read(cursor, table, rows)

        monkeypatch.setitem(copy_checkpoint.WHOLE_WRITE_READS, kind, recorded)
    for why, kind in (("reset", "cold_start"), ("schema_change", "schema_change")):
        reached.clear()
        checkpoints.applied(1, {_VOTES: None}, whys={_VOTES: why})
        assert await checkpoints.write(copy.read) is not None
        assert reached == [kind], (why, reached)
    assert "rolling_upgrade" not in copy_checkpoint.WHOLE_WRITE_READS
    with pytest.raises(ValueError, match="read whole"):
        checkpoints.applied(1, {_VOTES: None}, whys={_VOTES: "legacy_whole_record"})


# --- a patched part: keyed.anti answers what the hand-written ANTI JOIN answered -----------------------------------


def _reference_patch(cursor: Any, table: FollowedTable, old: Any, keys: Sequence[Sequence[str]]) -> Any:
    """a table with no scope's part patched as it was written before keyed.anti (15b4ee732's parent): the copy's rows
    of the touched keys, and the old part's rows by an ANTI JOIN to the keys unnested from parameters. The key lists
    are bound through run_bound (one Arrow variable, the same rows as binding them), never a Python value at a time."""
    pk_unnest, pk_join = unnest_key_join(table.key, [table.key_cast(column) for column in table.key])
    fresh = run_bound(
        cursor,
        f"SELECT t.* FROM {quote_identifier(table.name)} AS t JOIN (SELECT {pk_unnest}) AS k ON {pk_join}",  # noqa: S608
        list(keys),
        lambda result: result.fetch_arrow_table(),
    )
    cursor.register("reference_part__", old)
    try:
        kept = run_bound(
            cursor,
            f"SELECT t.* FROM reference_part__ AS t ANTI JOIN (SELECT {pk_unnest}) AS k ON {pk_join}",  # noqa: S608
            list(keys),
            lambda result: result.fetch_arrow_table(),
        )
    finally:
        cursor.unregister("reference_part__")
    return pa.concat_tables([kept, fresh.cast(kept.schema)])


def _patched_and_reference(
    copy: _Copy, store: _Store, table: FollowedTable, old_name: str, new_name: str, keys: Sequence[Sequence[str]]
) -> tuple[Any, Any]:
    """the part the checkpoint wrote and the hand-written ANTI JOIN's over the same old part and keys. Run on a thread,
    the loop only awaits it: the parts' reads, the copy's snapshot (a shared-Arrow copy's read maps its version's files
    as it opens) and the reference's DuckDB work, its keys bound as one Arrow variable (run_bound in _reference_patch).
    On the loop, binding the keys' lists value by value held it past the loop-stall guard's limit
    (threetears.core.testing.loop_stall)."""
    old = ipc.open_stream(store.objects[old_name]).read_all()
    got = ipc.open_stream(store.objects[new_name]).read_all()
    with copy.backend.read_snapshot() as cursor:
        want = _reference_patch(cursor, table, old, [[key[i] for key in keys] for i in range(len(table.key))])
    return got, want


def _changed_world(seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, set[tuple[str, ...]]]]:
    """two tables with no scope, votes (a two-column key, text and bigint) and races (one bigint key): each one's rows
    before and after a change, and the keys the change touched: rows changed, added and dropped, keys no row holds on
    either side, and a text key value that is a number's spelling."""
    rng = random.Random(seed)
    states = ["VA", "IL", "OH", "10", "S 1"]
    old_votes = {(s, g): rng.randrange(100) for s in states for g in range(rng.randrange(5, 40))}
    new_votes = dict(old_votes)
    touched_votes: set[tuple[str, ...]] = {("NOWHERE", "99999")}
    for key in rng.sample(sorted(old_votes), k=len(old_votes) // 3):
        if rng.random() < 0.5:
            new_votes[key] = old_votes[key] + 1000
        else:
            del new_votes[key]
        touched_votes.add((key[0], str(key[1])))
    for g in range(100, 100 + rng.randrange(1, 10)):
        key = (rng.choice(states), g)
        new_votes[key] = 7
        touched_votes.add((key[0], str(g)))
    old_races = {r: f"race{r}" for r in range(rng.randrange(3, 30))}
    new_races = {r: (f"{n}!" if rng.random() < 0.3 else n) for r, n in old_races.items() if rng.random() > 0.2}
    new_races.update({r: f"new{r}" for r in range(500, 500 + rng.randrange(0, 5))})
    touched_races: set[tuple[str, ...]] = {
        (str(r),) for r in old_races.keys() | new_races.keys() if old_races.get(r) != new_races.get(r)
    }
    touched_races.add(("-1",))
    before = {
        _VOTES: _votes([(s, g, v) for (s, g), v in old_votes.items()]),
        _RACES: _races(list(old_races.items())),
    }
    after = {
        _VOTES: _votes([(s, g, v) for (s, g), v in new_votes.items()]),
        _RACES: _races(list(new_races.items())),
    }
    return before, after, {_VOTES: touched_votes, _RACES: touched_races}


@pytest.mark.parametrize("seed", range(40))
async def test_a_patched_part_holds_what_the_hand_written_anti_join_held(seed: int) -> None:
    """Flips if a checkpoint write patching a table with no scope (copy_checkpoint._patched_part: keyed.anti over the
    old part and the staged touched keys, cast to each key column's type) stores other rows, columns or types than
    the ANTI JOIN to the unnested keys it replaced, for a two-column key of text and bigint and a one-column bigint
    key: keys changed, added, dropped and named by no row, and a text value spelling a number. Mutation-checked:
    keyed.semi for keyed.anti, or a key column left out of the match, turns every seed red. (The keys left as text
    stay green: DuckDB casts a text to the bigint it is compared with, so that cast is the statement's type, not its
    rows.)"""
    before, after, touched = await asyncio.to_thread(_changed_world, seed)
    votes = FollowedTable(name=_VOTES, key=_VOTES_KEY, columns=_tables()[0].columns)
    tables = [votes, _tables()[1]]
    store, pointers = _Store(), _Pointers()
    copy = _Copy()
    for name, rows in before.items():
        copy.put(name, rows, f"{name}1", 1)
    checkpoints = CopyCheckpoints(
        name="copy",
        tables=tables,
        backend=copy.backend,
        store=store,
        pointers=pointers,
        retire=store.retire,
        owner="a",
        part_rows=10_000,
    )
    first = await checkpoints.write(copy.read)
    assert first is not None
    for name, rows in after.items():
        copy.put(name, rows, f"{name}2", 2)
    checkpoints.applied(
        1,
        {name: frozenset() for name in after},
        {table.name: _key_table(table.key, sorted(touched[table.name])) for table in tables},
    )
    second = await checkpoints.write(copy.read)
    assert second is not None
    for table in tables:
        [(old_name, _, _)], [(new_name, _, _)] = first.tables[table.name].parts, second.tables[table.name].parts
        got, want = await asyncio.to_thread(
            _patched_and_reference, copy, store, table, old_name, new_name, sorted(touched[table.name])
        )
        assert got.schema == want.schema, (table.name, got.schema, want.schema)
        assert sorted(zip(*got.to_pydict().values(), strict=True), key=repr) == sorted(
            zip(*want.to_pydict().values(), strict=True), key=repr
        ), table.name


# --- an operator's forget ----------------------------------------------------------------------------


async def test_forgotten_tables_load_as_a_cold_start_and_every_other_table_from_the_checkpoint() -> None:
    """Flips if forget leaves a table in the newest or the previous checkpoint (a start would walk the log from its
    stale mark again, stuck behind for good), drops a table it was not asked to, or keeps its parts in the store. An
    operator's act: the method is marked ``@operator_reset``."""
    copy, checkpoints, store, pointers = await _written_world()
    # a second checkpoint, so the pointer keeps a previous that holds the table too
    copy.put(_VOTES, _votes(_state("VA", 50) + _state("IL", 10, votes=2)), "v2", 2)
    checkpoints.applied(10, {_VOTES: frozenset({"state:IL"})})
    assert await checkpoints.write(copy.read) is not None
    assert getattr(CopyCheckpoints.forget, "__operator_reset__", "")
    kept = await checkpoints.forget([_VOTES])
    assert kept is not None and _VOTES not in kept.tables and kept.previous is not None
    assert _VOTES not in kept.previous.tables
    assert not _part_names(store, _VOTES)
    loaded, _, staged = await _stage_fresh(store, pointers)
    assert staged.missing == {_VOTES: COLD_START}
    assert dict(staged.marks) == {_RACES: "r1"}
    assert loaded.held(_RACES) == copy.held(_RACES)


async def test_forget_refuses_a_table_the_copy_does_not_hold_and_changes_nothing() -> None:
    _, checkpoints, store, pointers = await _written_world()
    before = dict(pointers.entries)
    with pytest.raises(ValueError, match="holds no table"):
        await checkpoints.forget(["nope"])
    assert pointers.entries == before and _part_names(store, _VOTES)


async def test_forget_while_another_replica_writes_changes_nothing() -> None:
    _, checkpoints, store, pointers = await _written_world()
    await pointers.create(key="copy-ckpt-lock", value=b"b")
    assert await checkpoints.forget([_VOTES]) is None
    assert _VOTES in (await checkpoints.newest())[0].tables and _part_names(store, _VOTES)


async def test_forget_with_no_checkpoint_is_nothing() -> None:
    copy, store, pointers = _Copy(), _Store(), _Pointers()
    assert await _checkpoints(copy, store, pointers, "a").forget([_VOTES]) is None
    assert "copy-ckpt-lock" not in pointers.entries


# --- a start's parts are rows the pod holds ------------------------------------------------------------


class _StagesStored:
    """the copy a checkpoint loads into, that tells stored rows from rows newly written (as ``SharedCopyStages``
    does): each part it is handed, by how."""

    def __init__(self, copy: _Copy) -> None:
        self._backend: DuckDBBackend = copy.backend
        self.stored: list[int] = []
        self.written: list[int] = []

    def stage_stored_rows(self, stage: str, table: str, rows: Any, key: Sequence[str]) -> int:
        self.stored.append(rows.num_rows)
        return int(self._backend.stage_rows(stage, table, rows, key))

    def stage_rows(self, stage: str, table: str, rows: Any, key: Sequence[str], *, unique_keys: bool = False) -> int:
        self.written.append(rows.num_rows)
        return int(self._backend.stage_rows(stage, table, rows, key, unique_keys=unique_keys))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._backend, name)


def _loading(stages: _StagesStored, store: _Store, pointers: _Pointers) -> CopyCheckpoints:
    """the checkpoints a fresh replica loads, into ``stages``."""
    return CopyCheckpoints(
        name="copy",
        tables=_tables(),
        backend=stages,
        store=store,
        pointers=pointers,
        retire=store.retire,
        owner="b",
        part_rows=40,
    )


async def test_a_checkpoint_stages_its_parts_as_rows_the_pod_holds() -> None:
    """Flips if a checkpoint stages its parts as rows newly written: a start would then respell every instant column
    of every table it loads (owner's ruling, 2026-12-14: rows the pod holds keep their text;
    ``test_start_keeps_stored_spellings``)."""
    _, _, store, pointers = await _written_world()
    fresh = _Copy()
    stages = _StagesStored(fresh)
    checkpoints = _loading(stages, store, pointers)
    staged = await checkpoints.stage()
    fresh.load(staged)
    assert staged.missing == {}
    assert sum(stages.stored) == staged.rows > 0, "every part's rows staged as stored rows"
    assert sum(stages.written) == 0, f"a checkpoint's rows staged as rows newly written: {stages.written}"
    assert fresh.held(_VOTES)
