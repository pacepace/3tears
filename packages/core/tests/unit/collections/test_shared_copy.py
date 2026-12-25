"""The copy's apply in a worker process (:mod:`threetears.core.collections.shared_copy`): it never runs in the serving
process, a change rewrites only the parts it lands in and the new version names every other part's file as the
version before held it, the version holds exactly what the same change applied by DuckDB holds, and the apply makes
no Python object a row."""

from __future__ import annotations

import ast
import asyncio
import math
import os
import sys
import threading
import tracemalloc
from concurrent.futures.process import BrokenProcessPool
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from pathlib import Path
from types import FrameType
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from prometheus_client import REGISTRY

from packages.core.tests.copy_workers_support import as_the_pool
from packages.core.tests.unit.collections import copy_hooks
from packages.core.tests.unit.collections.loop_reads import VERSION_READERS, loop_reads
from threetears.core import arrow_keys
from threetears.core.collections.copy_key_work import epoch_plan_job, ipc_bytes, merged_answer, merged_job
from threetears.core.collections.copy_parts import WHOLE_PART, Locator, PartRule, part_name, scope_of_part, tier_part
from threetears.core.collections.keyed_parts import KeyedRows
from threetears.core.collections.delta_files import NO_FLOOR, ORDERED_METADATA, TableDelta, write_delta_file
from threetears.core.collections.shared_copy import (
    COPY_STAMP_COLUMN,
    KEYS,
    ByCount,
    MARK_TABLE,
    ROWS,
    TRIM,
    ApplyPlan,
    ChangePage,
    Reloaded,
    ReloadScope,
    SharedCopyBackend,
    StagedReload,
    apply_job,
    held_parts,
    keyed_version_rows,
    record_version_entries,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, cleanup_floor, epoch_wall_ms
from threetears.core.shared_arrow import JobContext, MappedVersion, Parts, SharedArrowStore, read_version

_STATES = pa.array(["AZ", "GA", "NC", "PA", "VA"], pa.string())

#: the prefix a split table's locator is published beside it under
_LOCATED = "__located__"

SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("office_key", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
RUN_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)

_KEY = ("state", "office_key", "candidate_id")
_RACE_KEY = ("office_key", "candidate_id")
_RUN_KEY = ("state", "run_id", "candidate_id")

BY_STATE = PartRule("results", _KEY, scope_column="state")
LOCATED = PartRule("results", _RACE_KEY, scope_column="state", locator="office_key")
WHOLE = PartRule("results", _KEY)
BY_RUN = PartRule("runs", _RUN_KEY, scope_column="state", run_column="run_id")


def _rows(count: int, seed: int, *, races: int | None = None) -> pa.Table:
    """rows over five states, unsorted; each race (``office_key``) in one state, a key at most once."""
    rng = np.random.default_rng(seed)
    race = rng.integers(0, races or max(count // 4, 1), count)
    candidate = rng.integers(0, 1 << 40, count)
    rows = pa.table(
        {
            "state": _STATES.take(pa.array(race % len(_STATES))),
            "office_key": pc.cast(pa.array(race), pa.string()),
            "candidate_id": pa.array(candidate, pa.int64()),
            "votes": pa.array(rng.integers(0, 1_000, count), pa.int64()),
        }
    )
    return rows.take(pa.array(arrow_keys.last_rows(rows, _KEY)))


async def _in_version[T](store: SharedArrowStore, read: Callable[[MappedVersion], T]) -> T:
    """``read`` of the current version, mapped, on a thread: every read of a version's files in this module's async
    tests is the test's own work, never the loop's, so each goes through this or another async helper below.

    **Why** (2026-12-17, 2026-12-25): on the loop, the 1,100,000 rows' read held it 0.395 s of loop-thread CPU in one
    turn on a pool host (the 0.97.0 release's unit gate, host factor 1.00, past the loop-stall guard's 0.25 s), where a
    warm laptop takes 8.5 ms: the parts' pages faulted in from a cold page cache. A part's pages fault in from a cold
    cache whatever its row count, so a 5,000-row read past the guard failed a test on a busy pool runner too. The same
    holds for every whole read of the parts below (:func:`_parts_in_key_order`, :func:`_locator_bound`, :func:`_held`),
    which the async tests run on a thread."""
    current = store.current
    assert current is not None
    name = current.name

    def mapped_read() -> T:
        with read_version(store.root, name) as mapped:
            return read(mapped)

    return await asyncio.to_thread(mapped_read)


async def _version_rows(store: SharedArrowStore, table: str, schema: pa.Schema) -> pa.Table:
    """a table's rows as the current version holds them, every part's together, read on a thread
    (:func:`_in_version`' why)."""

    def combined(mapped: MappedVersion) -> pa.Table:
        rows = mapped.tables.get(table, schema.empty_table())
        return pa.table({name: rows[name].combine_chunks() for name in schema.names}, schema=schema)

    return await _in_version(store, combined)


async def _parts(store: SharedArrowStore, table: str, version: str | None = None) -> Mapping[str, Path]:
    """the parts of ``table`` ``version`` (the current one by default) holds, with their files: its manifest read on a
    thread (:func:`_in_version`' why)."""
    if version is None:
        current = store.current
        assert current is not None
        version = current.name
    return await asyncio.to_thread(held_parts, store.root, version, table)


async def _part(path: Path) -> pa.Table:
    """one part's file read whole, on a thread (:func:`_in_version`' why)."""
    return await asyncio.to_thread(_held, path)


async def _keyed(store: SharedArrowStore, rule: PartRule, keys: pa.Table, version: str | None = None) -> KeyedRows:
    """``keyed_version_rows`` of ``keys`` in ``version`` (the current one by default), on a thread: the version's
    manifest and the asked keys' parts read there (:func:`_in_version`' why)."""
    if version is None:
        current = store.current
        assert current is not None
        version = current.name
    return await asyncio.to_thread(keyed_version_rows, store.root, version, rule, keys)


async def _publish(store: SharedArrowStore, version: str, tables: Mapping[str, Parts], *, base: str) -> None:
    """``store.publish`` on a thread: its parts written whole and the version before's linked, never on the loop."""
    await asyncio.to_thread(store.publish, version, tables, base=base)


def _parts_in_key_order(store: SharedArrowStore, table: str, key: Sequence[str], *, sorted_too: bool = False) -> None:
    """each part of ``table`` the current version holds says it is in ``key`` order (and, ``sorted_too``, is): every
    part read whole, so the async tests run it on a thread (:func:`_in_version`' why)."""
    current = store.current
    assert current is not None
    for path in held_parts(store.root, current.name, table).values():
        written = _held(path)
        assert arrow_keys.states_key_order(written.schema, key), (table, path)
        if sorted_too:
            assert written.replace_schema_metadata(None).equals(_sorted(written, key)), (table, path)


def _locator_bound(paths: Iterable[Path]) -> int:
    """the values a key's search of every locator part in ``paths`` compares at most: ``log2`` of each part's values
    and one probe more. Every part read whole, so the async tests run it on a thread (:func:`_copy_rows`' why)."""
    return sum(math.ceil(math.log2(_held(path).num_rows + 1)) + 1 for path in paths)


def _sorted(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    return rows.sort_by([(column, "ascending") for column in key]).combine_chunks()


async def _files(store: SharedArrowStore, table: str) -> dict[str, tuple[Path, int]]:
    """each part of ``table`` the current version holds: its file and the file's inode, the manifest read and each
    file stated on a thread (:func:`_in_version`' why)."""
    current = store.current
    assert current is not None
    name = current.name

    def stated() -> dict[str, tuple[Path, int]]:
        return {part: (path, os.stat(path).st_ino) for part, path in held_parts(store.root, name, table).items()}

    return await asyncio.to_thread(stated)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


async def _backend(
    store: SharedArrowStore, *tables: tuple[str, pa.Schema, PartRule], **kwargs: Any
) -> SharedCopyBackend:
    """a backend over ``tables``. This module pins the cut by scope and by tier itself, so its small scopes are not
    packed (``pack_below=0``) unless a test says so; packing is ``test_copy_bounded_files``'."""
    kwargs.setdefault("pack_below", 0)
    return SharedCopyBackend(
        store, {name: schema for name, schema, _ in tables}, {name: rule for name, _, rule in tables}, **kwargs
    )


@pytest.fixture
async def by_state(store: SharedArrowStore) -> AsyncIterator[SharedCopyBackend]:
    backend = await _backend(store, ("results", SCHEMA, BY_STATE))
    yield backend
    await backend.close()


class _Calls:
    """every call this process makes, on any thread, to a function named in ``names`` (by its code's name)."""

    def __init__(self, names: frozenset[str]) -> None:
        self.names = names
        self.seen: list[tuple[str, int]] = []
        self._lock = threading.Lock()

    def __call__(self, frame: FrameType, event: str, arg: Any) -> None:
        if event == "call" and frame.f_code.co_name in self.names:
            with self._lock:
                self.seen.append((frame.f_code.co_name, threading.get_ident()))

    def __enter__(self) -> _Calls:
        sys.setprofile(self)
        threading.setprofile_all_threads(self)
        return self

    def __exit__(self, *exc: object) -> None:
        threading.setprofile_all_threads(None)
        sys.setprofile(None)


class TestTheApplyRunsInTheWorker:
    async def test_an_apply_never_runs_in_the_serving_process(self, by_state: SharedCopyBackend) -> None:
        await by_state.apply([ChangePage(ROWS, "results", _rows(2_000, 1))])
        change = [ChangePage(ROWS, "results", _rows(300, 2)), ChangePage(KEYS, "results", _rows(50, 1).select(_KEY))]
        # the apply's own work: the job, its settle of the pages, its match of held rows by key. Any of them called in
        # this process, on any thread, is the apply run here
        with _Calls(frozenset({"apply_job", "last_rows", "rows_named", "key_codes"})) as calls:
            applied = await by_state.apply(change)
        assert calls.seen == []
        assert applied.worker != os.getpid()
        assert applied.rows > 0

    async def test_the_change_is_published_with_its_mark(
        self, by_state: SharedCopyBackend, store: SharedArrowStore
    ) -> None:
        applied = await by_state.apply([ChangePage(ROWS, "results", _rows(100, 1))], mark=41)
        current = store.current
        assert current is not None and current.name == applied.version
        assert await _in_version(store, lambda mapped: mapped.tables[MARK_TABLE]["mark"].to_pylist()) == [41]


class TestAChangeRewritesOnlyItsParts:
    async def test_untouched_parts_are_the_version_befores_files(
        self, by_state: SharedCopyBackend, store: SharedArrowStore
    ) -> None:
        await by_state.apply([ChangePage(ROWS, "results", _rows(5_000, 1))])
        before = await _files(store, "results")
        assert sorted(before) == _STATES.to_pylist()
        held = await _version_rows(store, "results", SCHEMA)
        va = held.filter(pc.equal(held["state"], "VA"))
        changed = va.slice(0, 3).set_column(3, "votes", pa.array([7, 8, 9], pa.int64()))
        applied = await by_state.apply(
            [ChangePage(ROWS, "results", changed), ChangePage(KEYS, "results", va.slice(3, 2).select(_KEY))]
        )
        after = await _files(store, "results")
        assert applied.parts == {"results": {"VA": True}}
        for state in ("AZ", "GA", "NC", "PA"):
            assert after[state] == before[state]
        assert after["VA"][1] != before["VA"][1]

    async def test_a_part_the_change_empties_is_dropped(
        self, by_state: SharedCopyBackend, store: SharedArrowStore
    ) -> None:
        rows = _rows(1_000, 1)
        await by_state.apply([ChangePage(ROWS, "results", rows)])
        before = await _files(store, "results")
        az = rows.filter(pc.equal(rows["state"], "AZ")).select(_KEY)
        applied = await by_state.apply([ChangePage(KEYS, "results", az)])
        assert applied.parts == {"results": {"AZ": False}}
        after = await _files(store, "results")
        assert sorted(after) == ["GA", "NC", "PA", "VA"]
        assert all(after[state] == before[state] for state in after)


def _scopes_let_go(backend: SharedCopyBackend, table: str, column: str, values: Sequence[str]) -> StagedReload:
    """a per-scope reload of ``values`` staging no part: its publish takes their parts out of the version whole
    (``shared_copy._reloaded``), reading none of their rows, every other part kept as the version held it."""
    scope = ReloadScope(column, frozenset(values))
    let_go = Reloaded(table=table, parts=(), located=(), scope=scope, rule=backend.rules[table])
    return StagedReload(reloads=(let_go,), rows=0, written_bytes=0, worker=0, segment=None)


class TestAScopeLetGoWhole:
    """A scope of a table keyed with its scope is let go whole as a per-scope reload of it staging no part
    (:meth:`SharedCopyBackend.publish_reload`): its parts leave the version, every other part stays the version
    before's file, and nothing of any part is read or written. The step the copy's record of recent deletes trims its
    one-minute buckets by (ruled 2026-12-05); its use is built later."""

    async def test_one_of_three_scopes_goes_and_the_other_two_stay_byte_for_byte(
        self, by_state: SharedCopyBackend, store: SharedArrowStore
    ) -> None:
        """Flips if letting a scope go rewrites, re-links or drops another scope's part, or leaves a row of its own."""
        rows = _rows(3_000, 1)
        three = rows.filter(pc.is_in(rows["state"], value_set=pa.array(["AZ", "GA", "NC"], pa.string())))
        await by_state.apply([ChangePage(ROWS, "results", three)])
        before = await _files(store, "results")
        assert sorted(before) == ["AZ", "GA", "NC"]
        kept_bytes = {state: await asyncio.to_thread(before[state][0].read_bytes) for state in ("AZ", "NC")}
        applied = await by_state.publish_reload(_scopes_let_go(by_state, "results", "state", ["GA"]))
        assert applied.parts == {"results": {"GA": False}}
        assert (applied.rows, applied.written_bytes) == (0, 0)
        after = await _files(store, "results")
        assert sorted(after) == ["AZ", "NC"]
        for state in ("AZ", "NC"):
            assert after[state][1] == before[state][1]
            assert await asyncio.to_thread(after[state][0].read_bytes) == kept_bytes[state]
        held = await _version_rows(store, "results", SCHEMA)
        assert pc.sum(pc.equal(held["state"], "GA")).as_py() in (None, 0)
        assert held.num_rows == pc.sum(pc.is_in(three["state"], value_set=pa.array(["AZ", "NC"]))).as_py()
        current = store.current
        assert current is not None
        gone = three.filter(pc.equal(three["state"], "GA")).select(list(BY_STATE.key))
        assert (await _keyed(store, BY_STATE, gone, current.name)).rows.num_rows == 0

    async def test_a_scope_not_held_lets_nothing_go(self, by_state: SharedCopyBackend, store: SharedArrowStore) -> None:
        """Flips if letting go a scope the version does not hold drops, rewrites or re-links any part."""
        await by_state.apply([ChangePage(ROWS, "results", _rows(1_000, 1))])
        before = await _files(store, "results")
        applied = await by_state.publish_reload(_scopes_let_go(by_state, "results", "state", ["WY"]))
        assert applied.parts == {}
        assert (applied.rows, applied.written_bytes) == (0, 0)
        assert await _files(store, "results") == before

    async def test_a_small_tables_change_rewrites_its_own_states_rows_and_locator_alone(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a small table is held whole or packed, or its locator rewritten whole: a backend made with its
        defaults cuts a 400-row table keyed by its race a part a state, and one state's change writes that state's
        rows and its races' locator part, no row of another state (Pace, 2026-11-29: a change costs its own scopes'
        rows at every size)."""
        backend = SharedCopyBackend(store, {"results": SCHEMA}, {"results": LOCATED})
        try:
            rows = _rows(400, 3, races=40)
            await backend.apply([ChangePage(ROWS, "results", rows)])
            tables = ("results", f"{_LOCATED}results")
            before = {(table, part): held for table in tables for part, held in (await _files(store, table)).items()}
            assert (
                sorted(await _files(store, "results"))
                == sorted(await _files(store, f"{_LOCATED}results"))
                == sorted(set(rows["state"].to_pylist()))
            )
            ga = rows.filter(pc.equal(rows["state"], "GA"))
            moved = ga.set_column(3, "votes", pc.add(ga["votes"], 1))
            applied = await backend.apply([ChangePage(ROWS, "results", moved)])
            assert applied.parts["results"] == {"GA": True}
            after = {(table, part): held for table in tables for part, held in (await _files(store, table)).items()}
            assert after.keys() == before.keys()
            rewritten = {key for key, (_, inode) in after.items() if inode != before[key][1]}
            assert ("results", "GA") in rewritten
            # the locator's GA part at most (its races placed again where they were), never another state's file
            assert rewritten <= {("results", "GA"), (f"{_LOCATED}results", "GA")}, sorted(rewritten)
            counted = await _part(after[("results", "GA")][0])
            assert counted.num_rows == ga.num_rows
        finally:
            await backend.close()


def _duckdb_apply(
    db: duckdb.DuckDBPyConnection, table: str, key: Sequence[str], pages: Sequence[ChangePage], whole: bool
) -> None:
    """the same change in DuckDB, in this process: each page in order, a key's last row kept."""
    keys = ", ".join(key)
    types = dict(db.execute(f"SELECT column_name, column_type FROM (DESCRIBE {table})").fetchall())  # noqa: S608
    same = " AND ".join(f"{table}.{column} = CAST(p.{column} AS {types[column]})" for column in key)
    if whole:
        db.execute(f"DELETE FROM {table}")  # noqa: S608
    for page in pages:
        db.register("page", page.rows)
        db.execute(f"DELETE FROM {table} USING page AS p WHERE {same}")  # noqa: S608
        if page.kind == ROWS:
            db.execute(
                f"INSERT INTO {table} SELECT * EXCLUDE (n) FROM (SELECT *, row_number() OVER () AS n FROM page) "  # noqa: S608
                f"QUALIFY n = max(n) OVER (PARTITION BY {keys})"
            )
        db.unregister("page")


def _as_text(keys: pa.Table) -> pa.Table:
    """keys as a copy follower stages them: every column as text."""
    return pa.table({name: pc.cast(keys[name], pa.string()) for name in keys.column_names})


class TestTheVersionEqualsDuckDB:
    @pytest.mark.parametrize("rule", [BY_STATE, LOCATED, WHOLE], ids=["by-state", "located", "whole"])
    async def test_a_run_of_changes_leaves_what_duckdb_leaves(self, store: SharedArrowStore, rule: PartRule) -> None:
        backend = await _backend(store, ("results", SCHEMA, rule))
        db = duckdb.connect()
        db.execute(
            f"CREATE TABLE results (state VARCHAR, office_key VARCHAR, candidate_id BIGINT, votes BIGINT, "
            f"PRIMARY KEY ({', '.join(rule.key)}))"
        )
        try:
            rng = np.random.default_rng(7)
            held = _rows(3_000, 1, races=400)
            for step in range(8):
                fresh = _rows(400, 100 + step, races=400)
                current = await _version_rows(store, "results", SCHEMA) if step else held
                some = current.take(pa.array(rng.choice(current.num_rows, 200, replace=False)))
                again = some.slice(0, 100).set_column(3, "votes", pa.array(rng.integers(0, 9, 100), pa.int64()))
                # a page naming a key twice keeps its last row; a key deleted, then written again, is back
                twice = pa.concat_tables(
                    [again.slice(0, 10), again.slice(0, 10).set_column(3, "votes", pa.array([1] * 10, pa.int64()))]
                )
                pages = [
                    ChangePage(ROWS, "results", held if step == 0 else fresh),
                    ChangePage(ROWS, "results", again),
                    ChangePage(KEYS, "results", _as_text(some.slice(100, 100).select(list(rule.key)))),
                    ChangePage(KEYS, "results", _as_text(again.slice(0, 20).select(list(rule.key)))),
                    ChangePage(ROWS, "results", twice),
                ]
                whole = step == 4
                await backend.apply(pages, whole={"results"} if whole else ())
                _duckdb_apply(db, "results", rule.key, pages, whole)
                expected = _sorted(db.execute("SELECT * FROM results").fetch_arrow_table().cast(SCHEMA), _KEY)
                assert _sorted(await _version_rows(store, "results", SCHEMA), _KEY).equals(expected), f"step {step}"
            if rule.locator is not None:
                current = store.current
                assert current is not None
                # the locator is a part a state like its table (a change rewrites its own states' locator alone),
                # each part holding the races of its state, every race the version holds placed once
                located = await _parts(store, f"{_LOCATED}results", current.name)
                assert set(await _parts(store, "results", current.name)) <= located.keys()
                for state, path in located.items():
                    pairs = await _part(path)
                    assert set(pairs["part"].to_pylist()) == {state}
        finally:
            db.close()
            await backend.close()

    async def test_per_run_tiers_and_their_merge_leave_what_duckdb_leaves(self, store: SharedArrowStore) -> None:
        backend = await _backend(store, ("runs", RUN_SCHEMA, BY_RUN))
        db = duckdb.connect()
        db.execute("CREATE TABLE runs (state VARCHAR, run_id BIGINT, candidate_id BIGINT, votes BIGINT)")
        try:
            for run in range(1, 13):
                rows = pa.table(
                    {
                        "state": pa.array(["VA"] * 50 + ["NC"] * 50, pa.string()),
                        "run_id": pa.array([run] * 100, pa.int64()),
                        "candidate_id": pa.array(np.arange(100), pa.int64()),
                        "votes": pa.array(np.full(100, run), pa.int64()),
                    }
                )
                pages = [ChangePage(ROWS, "runs", rows)]
                await backend.apply(pages)
                _duckdb_apply(db, "runs", _RUN_KEY, pages, False)
            before = await _files(store, "runs")
            assert len(before) == 24
            merged = await backend.merge()
            assert merged is not None
            # the lowest level due, the first scope by name: NC's runs 1-10, its newest (12) and 11 left alone
            assert (merged.table, merged.into) == ("runs", tier_part("NC", 1, 1, 10))
            # each run is one NC never held (run 1 too: a state holding no part is routed by its empty run index since
            # order C6, never placed by range), so it lands in its change's arrival part, marked with that change's
            # publish (owner's ruling, 2026-12-07)
            assert merged.parts == tuple(
                tier_part("NC", 0, run, run, origin="c", seq=run - 1, ordinal=0) for run in range(1, 11)
            )
            after = await _files(store, "runs")
            assert sorted(set(after) - set(before)) == [merged.into]
            assert all(after[part] == before[part] for part in after if part != merged.into)
            # a key of a merged run that no part holds (NC holds candidates 50-99) lands in the change's arrival
            # part, marked with its publish (13: twelve changes and the merge before it); the merged tier is not
            # opened (owner's ruling, 2026-12-07: new keys of a held run go to the arrival part)
            fix = pa.table(
                {
                    "state": ["NC"],
                    "run_id": pa.array([3], pa.int64()),
                    "candidate_id": pa.array([5], pa.int64()),
                    "votes": pa.array([-1], pa.int64()),
                }
            )
            pages = [ChangePage(ROWS, "runs", fix)]
            applied = await backend.apply(pages)
            _duckdb_apply(db, "runs", _RUN_KEY, pages, False)
            assert applied.parts == {"runs": {tier_part("NC", 0, 3, 3, origin="c", seq=13, ordinal=0): True}}
            assert (await _files(store, "runs"))[merged.into] == after[merged.into]
            expected = _sorted(db.execute("SELECT * FROM runs").fetch_arrow_table().cast(RUN_SCHEMA), _RUN_KEY)
            assert _sorted(await _version_rows(store, "runs", RUN_SCHEMA), _RUN_KEY).equals(expected)
        finally:
            db.close()
            await backend.close()


class TestShapeAndHooks:
    async def test_a_table_crossing_into_split_is_cut_whole_as_its_change_lands(self, store: SharedArrowStore) -> None:
        backend = await _backend(store, ("results", SCHEMA, WHOLE))
        try:
            rows = _rows(2_000, 1)
            await backend.apply([ChangePage(ROWS, "results", rows)])
            assert sorted(await _files(store, "results")) == [WHOLE_PART]
            backend.use_rules({"results": BY_STATE})
            more = _rows(10, 5)
            applied = await backend.apply([ChangePage(ROWS, "results", more)])
            assert applied.parts["results"][WHOLE_PART] is False
            assert sorted(await _files(store, "results")) == _STATES.to_pylist()
            both = pa.concat_tables([rows, more])
            expected = _sorted(both.take(pa.array(arrow_keys.last_rows(both, _KEY))), _KEY)
            assert _sorted(await _version_rows(store, "results", SCHEMA), _KEY).equals(expected)
        finally:
            await backend.close()

    async def test_derived_tables_land_in_the_changes_own_publish(self, store: SharedArrowStore) -> None:
        backend = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, PartRule(copy_hooks.TOTALS, ("state",))),
            hooks=copy_hooks.StateTotals(),
            preload=(copy_hooks.__name__,),
        )
        try:
            rows = _rows(2_000, 1)
            first = await backend.apply([ChangePage(ROWS, "results", rows)])
            va = rows.filter(pc.equal(rows["state"], "VA"))
            second = await backend.apply([ChangePage(KEYS, "results", va.slice(0, 10).select(_KEY))])
            assert int(second.version.split("-")[1]) == int(first.version.split("-")[1]) + 1
            totals = await _version_rows(store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)
            held = await _version_rows(store, "results", SCHEMA)
            by_state = {
                state: pc.sum(held.filter(pc.equal(held["state"], state))["votes"]).as_py()
                for state in _STATES.to_pylist()
            }
            assert dict(zip(totals["state"].to_pylist(), totals["votes"].to_pylist(), strict=True)) == by_state
        finally:
            await backend.close()


class TestATableKeptAcrossScopes:
    """A derived table kept across scopes (``PartRule.across_scopes``: no scope, at most a declared bound of rows) is
    replaced by key: each publish names the keys its derived pages or let-go touched (``Applied.derived_keys``), the
    apply refuses a change leaving it past its bound or replacing it whole, and its one part is the change's only
    write of it, whatever the size of the tables it is derived from."""

    async def test_a_change_names_the_keys_it_derived_and_leaves_every_other_row(self, store: SharedArrowStore) -> None:
        """Flips if a publish does not name exactly the keys its derived pages wrote, or changes another row."""
        backend = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, PartRule(copy_hooks.TOTALS, ("state",), across_scopes=5)),
            hooks=copy_hooks.TouchedTotals(),
            preload=(copy_hooks.__name__,),
        )
        try:
            rows = _rows(2_000, 1)
            first = await backend.apply([ChangePage(ROWS, "results", rows)])
            assert first.derived_keys[copy_hooks.TOTALS].column("state").to_pylist() == sorted(_STATES.to_pylist())
            before = await _version_rows(store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)
            va = rows.filter(pc.equal(rows["state"], "VA"))
            second = await backend.apply([ChangePage(KEYS, "results", va.slice(0, 10).select(_KEY))])
            assert dict(second.derived_keys) == {copy_hooks.TOTALS: second.derived_keys[copy_hooks.TOTALS]}
            assert second.derived_keys[copy_hooks.TOTALS].column("state").to_pylist() == ["VA"]
            assert second.parts[copy_hooks.TOTALS] == {WHOLE_PART: True}
            after = await _version_rows(store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)
            unchanged = pc.not_equal(before["state"], "VA")
            assert after.filter(pc.not_equal(after["state"], "VA")).equals(before.filter(unchanged))
            # a change the hooks derive nothing of the table from names none
            assert not (await backend.apply([])).derived_keys
        finally:
            await backend.close()

    async def test_a_change_past_the_bound_or_replacing_it_whole_is_refused(self, store: SharedArrowStore) -> None:
        """Flips if the apply publishes the table past its declared bound, or lets a change replace it whole."""
        bounded = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, PartRule(copy_hooks.TOTALS, ("state",), across_scopes=4)),
            hooks=copy_hooks.StateTotals(),
            preload=(copy_hooks.__name__,),
        )
        try:
            with pytest.raises(
                ValueError, match="totals is kept across scopes at most 4 rows; this change leaves it 5"
            ):
                await bounded.apply([ChangePage(ROWS, "results", _rows(2_000, 1))])
            assert store.current is None or not await _version_rows(store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)
        finally:
            await bounded.close()
        whole = await _backend(
            SharedArrowStore(store.root.parent / "whole", max_bytes=1 << 30),
            ("results", SCHEMA, BY_STATE),
            (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, PartRule(copy_hooks.TOTALS, ("state",), across_scopes=5)),
            hooks=copy_hooks.TotalsReplacedWhole(),
            preload=(copy_hooks.__name__,),
        )
        try:
            with pytest.raises(
                ValueError, match=r"\['totals'\] are kept across scopes: a change replaces their rows by key"
            ):
                await whole.apply([ChangePage(ROWS, "results", _rows(100, 1))])
        finally:
            await whole.close()

    async def test_a_let_go_names_its_keys_or_is_refused(self, store: SharedArrowStore) -> None:
        """Flips if a let-go of the table's rows by its key is not named among the publish's keys, or one matching on
        other columns than its key is taken (its keys would be unknown to a checkpoint patching by key)."""
        rule = PartRule(copy_hooks.TOTALS, ("state",), across_scopes=5)
        totals = pa.table({"state": ["VA", "PA"], "votes": [1, 2]}, schema=copy_hooks.TOTALS_SCHEMA)
        by_key = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, rule),
            hooks=copy_hooks.LetsGoWith(copy_hooks.TOTALS, ("state",), (("VA",),), when="results"),
            preload=(copy_hooks.__name__,),
        )
        try:
            await by_key.apply([ChangePage(ROWS, copy_hooks.TOTALS, totals)])
            applied = await by_key.apply([ChangePage(ROWS, "results", _rows(10, 1))])
            assert applied.derived_keys[copy_hooks.TOTALS].column("state").to_pylist() == ["VA"]
        finally:
            await by_key.close()
        by_votes = await _backend(
            SharedArrowStore(store.root.parent / "votes", max_bytes=1 << 30),
            ("results", SCHEMA, BY_STATE),
            (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, rule),
            hooks=copy_hooks.LetsGoWith(copy_hooks.TOTALS, ("votes",), ((1,),), when="results"),
            preload=(copy_hooks.__name__,),
        )
        try:
            with pytest.raises(
                ValueError, match=r"a let-go of it names its whole key \['state'\], missing \['state'\]"
            ):
                await by_votes.apply([ChangePage(ROWS, "results", _rows(10, 1))])
        finally:
            await by_votes.close()


def _failures(why: str) -> float:
    return REGISTRY.get_sample_value("shared_copy_apply_failures_total", {"why": why}) or 0.0


def _reordered_count(when: str) -> float:
    """``shared_copy_parts_reordered_total`` for ``when`` in this process so far."""
    return REGISTRY.get_sample_value("shared_copy_parts_reordered_total", {"when": when}) or 0.0


def _room(store: SharedArrowStore) -> tuple[float | None, int]:
    """the room the copy's gauge says, and the store's room by its own tallies."""
    return (
        REGISTRY.get_sample_value("shared_copy_store_room_bytes"),
        store.max_bytes - int(store.status()["held_bytes"]),
    )


class TestHealth:
    """the copy's health, which a product's dashboard reads: each failed change counted by why, and the store's room
    set after each change, failed or not. Each store here has its own bound, so no other test's room can match."""

    async def test_a_change_sets_the_stores_room(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=(1 << 30) - 4_096)
        backend = await _backend(store, ("results", SCHEMA, BY_STATE))
        try:
            await backend.apply([ChangePage(ROWS, "results", _rows(500, 1))])
            said, room = _room(store)
            assert room < store.max_bytes
            assert said == room
        finally:
            await backend.close()

    async def test_a_dead_worker_is_counted_died_and_the_room_set(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=(1 << 30) - 8_192)
        dies = tmp_path / "die"
        backend = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            hooks=copy_hooks.DiesWhile(str(dies), once=False),
            preload=(copy_hooks.__name__,),
        )
        try:
            await backend.apply([ChangePage(ROWS, "results", _rows(500, 1))])
            died, failed = _failures("died"), _failures("failed")
            dies.touch()
            with pytest.raises(BrokenProcessPool):
                await backend.apply([ChangePage(ROWS, "results", _rows(500, 2))])
            assert (_failures("died"), _failures("failed")) == (died + 1, failed)
            said, room = _room(store)
            assert said == room
        finally:
            await backend.close()

    async def test_any_other_failure_is_counted_failed_and_the_room_set(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=(1 << 30) - 12_288)
        fails = tmp_path / "fail"
        fails.touch()
        backend = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            hooks=copy_hooks.FailsWhile(str(fails)),
            preload=(copy_hooks.__name__,),
        )
        try:
            died, failed = _failures("died"), _failures("failed")
            with pytest.raises(RuntimeError, match="failing while"):
                await backend.apply([ChangePage(ROWS, "results", _rows(500, 1))])
            # a whole settle with hooks that cannot derive whole fails too
            with pytest.raises(ValueError, match="derive_whole"):
                await backend.settle_whole()
            assert (_failures("died"), _failures("failed")) == (died, failed + 2)
            said, room = _room(store)
            assert said == room == store.max_bytes
        finally:
            await backend.close()


class TestArrowEndToEnd:
    """Arrow's buffers live in its own memory pool, which ``tracemalloc`` does not see; every Python object does, and
    every NumPy buffer. A 4k-row change to 200k held rows in five parts makes NumPy arrays of row numbers and key codes
    (measured 2026-11-25: 1.16 MB at its peak, about 5 bytes a held row, the held side freed part by part) and a few
    objects a part or a page; one Python object a held row (a 28-byte int at least, its list's 8-byte slot) would be
    7 MB more. The change's own rows cost NumPy about 50 bytes a row (its key codes, their sort, the row numbers), so
    the change is kept small here: the bound is the held rows'."""

    _ROWS = 200_000

    async def test_an_apply_makes_no_python_object_a_row(
        self, by_state: SharedCopyBackend, store: SharedArrowStore
    ) -> None:
        # the rows are built, and the apply measured, on a thread: the apply is the worker's job (the backend runs it in
        # its apply worker, never on a loop), called here in this process only so tracemalloc sees it; on the loop the
        # 200k rows' build held it 0.33 s and the apply 0.45 s (the loop-stall guard, 2026-11-26)
        held = await asyncio.to_thread(_rows, self._ROWS, 1)
        await by_state.apply([ChangePage(ROWS, "results", held)])
        some = held.take(pa.array(np.random.default_rng(3).choice(held.num_rows, 4_000, replace=False)))
        change = some.slice(0, 3_000).set_column(3, "votes", pa.array(np.zeros(3_000, np.int64)))
        pages = [ChangePage(ROWS, "results", change), ChangePage(KEYS, "results", some.slice(3_000).select(_KEY))]
        peak = await asyncio.to_thread(self._apply_peak, store, pages)
        # every part touched, each rewritten: the bound is the apply's own, not an idle one's
        assert peak < 5 << 19, f"{peak} bytes of Python objects for {self._ROWS} held rows"

    @staticmethod
    def _apply_peak(store: SharedArrowStore, pages: list[ChangePage]) -> int:
        """the peak bytes of Python objects :func:`apply_job` makes applying ``pages`` to the current version."""
        current = store.current
        assert current is not None
        plan = ApplyPlan(
            root=str(store.root),
            schemas=(("results", SCHEMA),),
            rules=(("results", BY_STATE),),
            pages=tuple((page.kind, page.table) for page in pages),
            whole=frozenset(),
            hooks=None,
        )
        slot = store.reserve(256 << 20)
        with store.handing({f"p{at}": page.rows for at, page in enumerate(pages)}) as handed, handed.mapped() as tables:
            with read_version(store.root, current.name) as version:
                context = JobContext(version=version, result=slot, tables=tables)
                peak = _python_bytes(lambda: apply_job(context, plan))
        segment = store.claim(slot)
        assert segment is not None
        segment.close()
        return peak


def _python_bytes(run: Callable[[], Any]) -> int:
    tracemalloc.start()
    try:
        run()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


SNAP_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("source_timestamp", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_SNAP_KEY = ("state", "source_timestamp", "candidate_id")


class TestAnInstantInAKey:
    async def test_a_key_named_in_another_spelling_finds_its_row(self, store: SharedArrowStore) -> None:
        backend = await _backend(
            store,
            ("snaps", SNAP_SCHEMA, PartRule("snaps", _SNAP_KEY, scope_column="state")),
            instants={"snaps": {"source_timestamp"}},
        )
        try:
            # the rail's spelling of the instants, then a change record's (key_text) and an offset's
            rows = pa.table(
                {
                    "state": ["VA", "VA", "NC"],
                    "source_timestamp": ["2026-11-03T23:59:00Z", "2026-11-04T00:01:00Z", "2026-11-03T22:00:00Z"],
                    "candidate_id": pa.array([1, 1, 2], pa.int64()),
                    "votes": pa.array([10, 11, 12], pa.int64()),
                },
                schema=SNAP_SCHEMA,
            )
            await backend.apply([ChangePage(ROWS, "snaps", rows)])
            held = await _version_rows(store, "snaps", SNAP_SCHEMA)
            assert sorted(held["source_timestamp"].to_pylist()) == [
                "2026-11-03T22:00:00.000000+00:00",
                "2026-11-03T23:59:00.000000+00:00",
                "2026-11-04T00:01:00.000000+00:00",
            ]
            keys = pa.table(
                {
                    "state": ["VA", "NC"],
                    "source_timestamp": ["2026-11-03T23:59:00.000000+00:00", "2026-11-03T17:00:00-05:00"],
                    "candidate_id": ["1", "2"],
                }
            )
            applied = await backend.apply([ChangePage(KEYS, "snaps", keys)])
            assert applied.parts == {"snaps": {"VA": True, "NC": False}}
            assert (await _version_rows(store, "snaps", SNAP_SCHEMA))["votes"].to_pylist() == [11]
        finally:
            await backend.close()

    async def test_an_instant_column_is_a_text_column(self, store: SharedArrowStore) -> None:
        with pytest.raises(ValueError, match="text column of the table"):
            await _backend(store, ("results", SCHEMA, BY_STATE), instants={"results": {"votes"}})


class TestAWholeChangeLandsInItsFinalTiers:
    async def test_a_per_run_tables_whole_change_is_never_a_part_a_run(self, store: SharedArrowStore) -> None:
        backend = await _backend(store, ("runs", RUN_SCHEMA, BY_RUN), merges=ByCount(fan_out=10))
        try:
            rows = pa.table(
                {
                    "state": pa.array(["VA"] * 250 + ["NC"] * 30, pa.string()),
                    "run_id": pa.array([*np.repeat(np.arange(1, 26), 10), *np.repeat(np.arange(1, 4), 10)], pa.int64()),
                    "candidate_id": pa.array(np.tile(np.arange(10), 28), pa.int64()),
                    "votes": pa.array(np.arange(280), pa.int64()),
                }
            )
            await backend.apply([ChangePage(ROWS, "runs", rows)], whole={"runs"})
            # each state's runs as the shared planner cuts them (run_pieces.whole_cut, order C6): filled to a part's
            # cap, a run never split, so VA's 25 small runs are one part and NC's three another, never a part a run
            assert sorted(await _files(store, "runs")) == sorted([tier_part("VA", 0, 1, 25), tier_part("NC", 0, 1, 3)])
            assert await backend.merge() is None
            assert _sorted(await _version_rows(store, "runs", RUN_SCHEMA), _RUN_KEY).equals(_sorted(rows, _RUN_KEY))
            # a change after it lands in the part holding its key
            fix = rows.slice(30, 1).set_column(3, "votes", pa.array([-1], pa.int64()))
            applied = await backend.apply([ChangePage(ROWS, "runs", fix)])
            assert applied.parts == {"runs": {tier_part("VA", 0, 1, 25): True}}
        finally:
            await backend.close()


_ODD_SCOPES = (
    "O'Brien County",
    "S\u00e3o Paulo",
    "all",
    "VA-r000000000001-000000000001-0",
    "",
    "x" * 200,
    "a.b",
    "NY-1",
)


class TestAnyScopeValueNamesAPart:
    @pytest.mark.parametrize("rule", [BY_STATE, LOCATED], ids=["by-state", "located"])
    async def test_scope_values_of_any_text_publish_and_name_their_parts(
        self, store: SharedArrowStore, rule: PartRule
    ) -> None:
        backend = await _backend(store, ("results", SCHEMA, rule))
        try:
            count = len(_ODD_SCOPES)
            rows = pa.table(
                {
                    "state": pa.array(list(_ODD_SCOPES), pa.string()),
                    "office_key": pa.array([f"race{n}" for n in range(count)], pa.string()),
                    "candidate_id": pa.array(np.arange(count), pa.int64()),
                    "votes": pa.array(np.arange(count), pa.int64()),
                }
            )
            await backend.apply([ChangePage(ROWS, "results", rows)])
            parts = sorted(await _files(store, "results"))
            assert parts == sorted(part_name(scope) for scope in _ODD_SCOPES)
            assert sorted(scope for scope in (scope_of_part(part) for part in parts) if scope is not None) == sorted(
                scope for scope in _ODD_SCOPES if len(scope) < 90
            )
            # a key of one (without its scope column, for the located table) finds its part
            gone = rows.slice(0, 1).select(list(rule.key))
            applied = await backend.apply([ChangePage(KEYS, "results", _as_text(gone))])
            assert applied.parts == {"results": {part_name(_ODD_SCOPES[0]): False}}
            assert _sorted(await _version_rows(store, "results", SCHEMA), _KEY).equals(_sorted(rows.slice(1), _KEY))
        finally:
            await backend.close()


class TestAWholeChangeInArrow:
    """a whole change of a per-run table (a cold start, a reload), its runs routed to their final tiers, its instant
    key column respelled and a scope value escaped: every row's work in Arrow and NumPy. The NumPy the settle of a
    change's own rows makes (key codes, their sort, row numbers) is about 50 bytes a row (``TestArrowEndToEnd``), so
    the bound is that and a margin; one Python object a row (a 28-byte int and its list's slot, or a 60-byte string a
    respelled instant) would pass it by 7-12 MB."""

    _ROWS = 200_000

    def test_a_whole_change_makes_no_python_object_a_row(self, store: SharedArrowStore) -> None:
        schema = pa.schema(
            [
                pa.field("state", pa.string()),
                pa.field("run_id", pa.int64()),
                pa.field("at", pa.string()),
                pa.field("candidate_id", pa.int64()),
                pa.field("votes", pa.int64()),
            ]
        )
        rule = PartRule("runs", ("state", "run_id", "at", "candidate_id"), scope_column="state", run_column="run_id")
        rng = np.random.default_rng(4)
        count = self._ROWS
        seconds = pa.array(rng.integers(1_793_750_000, 1_793_760_000, count) * 1_000_000, pa.int64())
        rows = pa.table(
            {
                "state": pa.array(["O'Brien County", "VA", "NC", "GA", "PA"], pa.string()).take(
                    pa.array(rng.integers(0, 5, count))
                ),
                "run_id": pa.array(rng.integers(1, 41, count), pa.int64()),
                "at": pc.strftime(pc.cast(seconds, pa.timestamp("us", tz="UTC")), format="%Y-%m-%dT%H:%M:%SZ"),
                "candidate_id": pa.array(np.arange(count), pa.int64()),
                "votes": pa.array(rng.integers(0, 1_000, count), pa.int64()),
            }
        )
        pages = [ChangePage(ROWS, "runs", rows)]
        plan = ApplyPlan(
            root=str(store.root),
            schemas=(("runs", schema),),
            rules=(("runs", rule),),
            pages=(("rows", "runs"),),
            whole=frozenset({"runs"}),
            hooks=None,
            merges=ByCount(),
            instants=(("runs", frozenset({"at"})),),
        )
        slot = store.reserve(512 << 20)
        with store.handing({"p0": rows}) as handed, handed.mapped() as tables:
            context = JobContext(version=None, result=slot, tables=tables)
            outcome: list[Any] = []
            peak = _python_bytes(lambda: outcome.append(apply_job(context, plan)))
        segment = store.claim(slot)
        assert segment is not None
        segment.close()
        # five scopes of 40 runs, each about 2.7 MB, under a part's cap (run_pieces.YOUNG_PIECE_BYTES): one part a
        # scope, as the shared planner cuts a whole change (order C6)
        assert len(outcome[0].parts) == 5
        assert peak < 14 << 20, f"{peak} bytes of Python objects for a whole change of {count} rows"
        assert pages[0].rows.num_rows == count


#: a table keyed without its scope column, its locator its item: each item names one scope
_ITEMS = pa.schema([pa.field("scope", pa.string()), pa.field("item", pa.int64()), pa.field("n", pa.int64())])
_BY_ITEM = PartRule("items", ("item",), scope_column="scope", locator="item")
_SCOPES = 51


def _items(items: np.ndarray, scopes: Sequence[str]) -> pa.Table:
    return pa.table(
        {
            "scope": pa.array(scopes, pa.string()),
            "item": pa.array(items, pa.int64()),
            "n": pa.array(np.asarray(items) + 1, pa.int64()),
        },
        schema=_ITEMS,
    )


def _scope_names(items: np.ndarray, per: int) -> list[str]:
    return [f"P{index:02d}" for index in (np.asarray(items) // per).tolist()]


@pytest.fixture(scope="module", params=[200_000, 1_000_000], ids=["200k", "1m"])
def counted_items(request: pytest.FixtureRequest) -> pa.Table:
    """``count`` items over 51 scopes, built in a sync fixture, never on a test's event loop.

    **Why** (2026-12-02): built in the test, the 1,000,000 rows' scope names (a Python string a row, then Arrow) held
    the loop 0.27 s of CPU on a laptop, past the loop-stall guard's 0.25 s (``threetears.core.testing.loop_stall``)
    whenever the host's factor did not cover it: a failure that came and went with the machine's load."""
    count = int(request.param)
    everything = np.arange(count)
    return _items(everything, _scope_names(everything, -(-count // _SCOPES)))


class TestAChangeFindsItsLocatorValuesByKey:
    """A change to a table keyed without its scope column finds its keys' parts in the locator by key, never by a
    hash of every locator value (2026-12-02: 12,000,007 locator values pushed through whole-locator lookups for a
    5-key change at 1,000,000 rows), and rewrites the locator parts of the values that moved alone."""

    async def test_five_keys_compare_a_few_values_a_locator_part_at_any_size(
        self, store: SharedArrowStore, counted_items: pa.Table
    ) -> None:
        """Flips if the apply hashes the whole locator again (``Applied.located`` would count every held value), or
        rewrites a locator part no value moved in or out of."""
        backend = await _backend(store, ("items", _ITEMS, _BY_ITEM))
        count = counted_items.num_rows
        per = -(-count // _SCOPES)
        try:
            await backend.apply([ChangePage(ROWS, "items", counted_items)], whole={"items"})
            current = store.current
            assert current is not None
            located = await _parts(store, f"{_LOCATED}items", current.name)
            assert len(located) == _SCOPES
            bound = await asyncio.to_thread(_locator_bound, located.values())
            # three held items written again where they are, one new, one moved to another scope
            same = np.array([7, count // 2, count - 1])
            change = pa.concat_tables(
                [
                    _items(same, _scope_names(same, per)),
                    _items(np.array([count + 5]), ["P10"]),
                    _items(np.array([12]), ["P30"]),
                ]
            )
            applied = await backend.apply([ChangePage(ROWS, "items", change)])
            # each of the 5 values searched in a locator part at most once, ``log2`` of its values and one probe more
            assert 0 < applied.located <= change.num_rows * bound, (applied.located, change.num_rows * bound)
            # item 12 left P00 for P30, the new item landed in P10: those parts' locator alone
            assert applied.parts[f"{_LOCATED}items"] == {"P00": True, "P10": True, "P30": True}
            assert (await _version_rows(store, "items", _ITEMS)).num_rows == count + 1
        finally:
            await backend.close()


def _content(path: Path) -> tuple[bytes, bool]:
    """a locator part file's rows as Arrow IPC bytes, its column tokens and order mark aside, and whether it says it
    is in value order."""
    with pa.memory_map(str(path)) as source:
        rows = pa.ipc.open_file(source).read_all()
    metadata = dict(rows.schema.metadata or {})
    marked = ORDERED_METADATA in metadata
    rows = rows.replace_schema_metadata(None)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, rows.schema) as writer:
        writer.write_table(rows)
    return sink.getvalue().to_pybytes(), marked


def _contents(files: Mapping[str, Path]) -> dict[str, tuple[bytes, bool]]:
    """:func:`_content` of each part in ``files``: every part read whole, so the async tests run it on a thread
    (:func:`_in_version`' why)."""
    return {part: _content(path) for part, path in files.items()}


def _expected(locator: Locator) -> dict[str, bytes]:
    """each part of a whole locator as the copy wrote it before it searched by key (``_write_locator`` from the
    locator extended by every change): its values in value order."""
    parts = locator.located["part"].combine_chunks()
    found: dict[str, bytes] = {}
    for part in pc.unique(parts).to_pylist():
        rows = locator.located.filter(pc.equal(parts, part)).sort_by("value").combine_chunks()
        sink = pa.BufferOutputStream()
        with pa.ipc.new_stream(sink, rows.schema) as writer:
            writer.write_table(rows)
        found[str(part)] = sink.getvalue().to_pybytes()
    return found


def _moved_parts(before: Locator, after: Locator) -> set[str]:
    """the parts the whole-locator writer rewrote: each value new or placed elsewhere, its new part and its old."""
    was = dict(zip(before.located["value"].to_pylist(), before.located["part"].to_pylist(), strict=True))
    moved: set[str] = set()
    for value, part in zip(after.located["value"].to_pylist(), after.located["part"].to_pylist(), strict=True):
        if was.get(value) != part:
            moved.add(part)
            if value in was:
                moved.add(was[value])
    return moved


class TestTheLocatorPartsWrittenAreTheWholeWritersOwn:
    """Byte for byte, every locator part a sequence of changes leaves is the part the whole-locator writer wrote for
    the same changes (``copy_parts.Locator.extended`` over every change's rows, each part's values in value order),
    and each change rewrites the same parts it did."""

    async def test_a_sequence_of_changes_writes_the_same_locator_parts(self, store: SharedArrowStore) -> None:
        schema = pa.schema([pa.field("scope", pa.string()), pa.field("item", pa.string()), pa.field("n", pa.int64())])
        rule = PartRule("items", ("item", "n"), scope_column="scope", locator="item")

        def rows(items: Sequence[str], scopes: Sequence[str], ns: Sequence[int]) -> pa.Table:
            return pa.table(
                {
                    "scope": pa.array(scopes, pa.string()),
                    "item": pa.array(items, pa.string()),
                    "n": pa.array(ns, pa.int64()),
                },
                schema=schema,
            )

        def keys(items: Sequence[str], ns: Sequence[int]) -> pa.Table:
            return pa.table({"item": pa.array(items, pa.string()), "n": pa.array(ns, pa.int64())})

        first = [f"i{index:04d}" for index in range(600) for _ in (0, 1)]
        scopes = ["A", "B", "C", "D", "E x"]
        held = rows(first, [scopes[index % 5] for index in range(600) for _ in (0, 1)], [0, 1] * 600)
        steps: list[tuple[list[ChangePage], pa.Table]] = [
            # in place; a new item in a new scope; an item moving scope; deletes; a scope's one item leaving it;
            # an item moving and a new one beside a delete; one row of an item moving
            (
                [ChangePage(ROWS, "items", rows(["i0007", "i0300"], ["C", "A"], [0, 1]))],
                rows(["i0007", "i0300"], ["C", "A"], [0, 1]),
            ),
            (
                [ChangePage(ROWS, "items", rows(["i9001", "i9002"], ["B", "F"], [0, 0]))],
                rows(["i9001", "i9002"], ["B", "F"], [0, 0]),
            ),
            (
                [ChangePage(ROWS, "items", rows(["i0012", "i0012"], ["A", "A"], [0, 1]))],
                rows(["i0012", "i0012"], ["A", "A"], [0, 1]),
            ),
            ([ChangePage(KEYS, "items", keys(["i0013", "i0013"], [0, 1]))], schema.empty_table()),
            ([ChangePage(ROWS, "items", rows(["i9002"], ["B"], [0]))], rows(["i9002"], ["B"], [0])),
            (
                [
                    ChangePage(ROWS, "items", rows(["i0001", "i0002", "i9003"], ["A", "B", "E x"], [0, 5, 0])),
                    ChangePage(KEYS, "items", keys(["i0004"], [1])),
                ],
                rows(["i0001", "i0002", "i9003"], ["A", "B", "E x"], [0, 5, 0]),
            ),
            ([ChangePage(ROWS, "items", rows(["i0016"], ["D"], [0]))], rows(["i0016"], ["D"], [0])),
        ]
        backend = await _backend(store, ("items", schema, rule))
        try:
            await backend.apply([ChangePage(ROWS, "items", held)], whole={"items"})
            locator = Locator().extended(rule, held)
            for step, (pages, written) in enumerate(steps):
                applied = await backend.apply(pages)
                after = locator.extended(rule, written)
                current = store.current
                assert current is not None
                files = await _parts(store, f"{_LOCATED}items", current.name)
                contents = await asyncio.to_thread(_contents, files)
                assert all(marked for _, marked in contents.values()), step
                assert {part: body for part, (body, _) in contents.items()} == _expected(after), step
                assert set(applied.parts.get(f"{_LOCATED}items", {})) == _moved_parts(locator, after), step
                locator = after
        finally:
            await backend.close()


def _held(path: Path) -> pa.Table:
    with pa.memory_map(str(path)) as source:
        return pa.ipc.open_file(source).read_all()


def _unordered(rows: pa.Table, seed: int) -> pa.Table:
    """a part as a writer before every writer ordered its parts may have left it: its rows in another order, saying
    nothing of order."""
    order = np.random.default_rng(seed).permutation(rows.num_rows)
    return rows.replace_schema_metadata(None).take(pa.array(order)).combine_chunks()


@pytest.fixture(scope="module")
def million_located() -> pa.Table:
    """1,000,000 items over 51 scopes, built in a sync fixture (:func:`counted_items`' why)."""
    everything = np.arange(1_000_000)
    return _items(everything, _scope_names(everything, -(-1_000_000 // _SCOPES)))


class TestAPartWithoutItsOrderIsRepairedAlone:
    """A version may hold a part that does not say it is in key order (written before every writer ordered its
    parts: 2026-12-02, a version whose locator parts lacked the mark failed every apply to its table). The apply
    puts exactly that part in key order, reads no other part to do it and never rebuilds the table, and goes on by
    key. Counted, never timed: ``Applied.reordered`` and the values the repair read, ``Applied.reordered_rows``."""

    async def test_an_apply_over_one_unordered_locator_part_repairs_that_part_alone_at_a_million_rows(
        self, store: SharedArrowStore, million_located: pa.Table
    ) -> None:
        """Flips if the apply refuses the version (``PartNotInKeyOrderError``, its search of the locator), hashes or
        sorts the whole locator, or reads another part to repair it."""
        count = 1_000_000
        backend = await _backend(store, ("items", _ITEMS, _BY_ITEM))
        per = -(-count // _SCOPES)
        located_name = f"{_LOCATED}items"
        try:
            await backend.apply([ChangePage(ROWS, "items", million_located)], whole={"items"})
            current = store.current
            assert current is not None
            located = await _parts(store, located_name, current.name)
            # the parts' whole reads and the unordered part's write on a thread (:func:`_copy_rows`' why)
            unordered = await asyncio.to_thread(lambda: _unordered(_held(located["P20"]), 7))
            bound = await asyncio.to_thread(_locator_bound, located.values())
            await asyncio.to_thread(
                store.publish,
                "old-1",
                {located_name: Parts(Locator().located.schema, {"P20": unordered})},
                base=current.name,
            )
            old = (await _parts(store, located_name, "old-1"))["P20"]
            assert (await asyncio.to_thread(_content, old))[1] is False
            # two held items written again where they are: one in the unordered part, one elsewhere
            same = np.array([20 * per + 3, 5 * per + 9])
            change = _items(same, _scope_names(same, per))
            applied = await backend.apply([ChangePage(ROWS, "items", change)])
            # that part alone put in value order: its values read, ~19,600 of the 1,000,000
            assert (applied.reordered, applied.reordered_rows) == (1, unordered.num_rows)
            assert applied.reordered_rows <= per
            assert applied.parts[located_name] == {"P20": True}
            assert 0 < applied.located <= change.num_rows * bound, (applied.located, change.num_rows * bound)
            after = store.current
            assert after is not None
            files = await _parts(store, located_name, after.name)
            assert await asyncio.to_thread(lambda: all(_content(path)[1] for path in files.values()))
            repaired = await asyncio.to_thread(_held, files["P20"])
            assert repaired.replace_schema_metadata(None).equals(_sorted(unordered, ("value",)))
            assert (await _version_rows(store, "items", _ITEMS)).num_rows == count
            # the next change finds the repaired part in order: nothing left to repair
            again = await backend.apply([ChangePage(ROWS, "items", _items(same[:1], _scope_names(same[:1], per)))])
            assert again.reordered == 0
        finally:
            await backend.close()

    async def test_a_change_rewriting_an_unordered_part_writes_it_in_key_order(self, store: SharedArrowStore) -> None:
        """a change replacing held rows one for one keeps the held part's order (``_in_place``): over a part that
        does not say it is in key order, the part written is put in key order, that part alone."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE))
        try:
            rows = _rows(4_000, 3)
            await backend.apply([ChangePage(ROWS, "results", rows)], whole={"results"})
            current = store.current
            assert current is not None
            held = await _parts(store, "results", current.name)
            unordered = _unordered(await _part(held["VA"]), 9)
            await _publish(store, "old-1", {"results": Parts(SCHEMA, {"VA": unordered})}, base=current.name)
            # one held row of VA written again with other votes: replaced in its place
            change = unordered.slice(0, 1).set_column(3, "votes", pa.array([123_456], pa.int64()))
            repaired_before = _reordered_count("apply")
            applied = await backend.apply([ChangePage(ROWS, "results", change)])
            assert (applied.reordered, applied.reordered_rows) == (1, unordered.num_rows)
            assert _reordered_count("apply") - repaired_before == 1, "the part's repair was not counted once"
            assert applied.parts["results"] == {"VA": True}
            after = store.current
            assert after is not None
            written = await _part((await _parts(store, "results", after.name))["VA"])
            assert arrow_keys.states_key_order(written.schema, _KEY)
            assert written.replace_schema_metadata(None).equals(_sorted(written, _KEY))
            assert 123_456 in written["votes"].to_pylist()
        finally:
            await backend.close()


class TestAChangeNeverPublishesAPartUnmarked:
    """study of unknown keys (2026-12-02), cause 8: a part the apply writes is in key order with each key once, and
    says so, or is never published. A null in a key is refused at the write (``arrow_keys.NullKeyError``), naming the
    table, the column and the part; a part whose rows name a key twice keeps each key's newest row, by the rule a
    change's upsert settles by (``arrow_keys.last_rows`` over the rows oldest first). Before (to 2026-12-03) either
    was written as it was, saying nothing, and every keyed read of the table was refused."""

    async def test_a_change_holding_a_null_key_is_refused_naming_table_column_and_part(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a change whose row holds a null in a key column is published (its part written unmarked)."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE))
        try:
            await backend.apply([ChangePage(ROWS, "results", _rows(400, 3))], whole={"results"})
            before = store.current
            assert before is not None
            nulled = pa.table(
                {
                    "state": pa.array(["VA"], pa.string()),
                    "office_key": pa.array([None], pa.string()),
                    "candidate_id": pa.array([7], pa.int64()),
                    "votes": pa.array([1], pa.int64()),
                },
                schema=SCHEMA,
            )
            with pytest.raises(arrow_keys.NullKeyError) as refused:
                await backend.apply([ChangePage(ROWS, "results", nulled)])
            assert (refused.value.table, refused.value.column, refused.value.part) == ("results", "office_key", "VA")
            after = store.current
            assert after is not None and after.name == before.name
        finally:
            await backend.close()

    async def test_a_part_naming_a_key_twice_is_written_with_its_newest_row_marked(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a change rewriting a held part that names a key twice (no writer of today writes one) writes the
        key twice, unmarked: the part's later row of the key wins, and the part says it is in key order."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE))
        try:
            await backend.apply([ChangePage(ROWS, "results", _rows(4_000, 3))], whole={"results"})
            current = store.current
            assert current is not None
            held = (await _part((await _parts(store, "results", current.name))["VA"])).replace_schema_metadata(None)
            newer = held.slice(0, 1).set_column(3, "votes", pa.array([999_999], pa.int64()))
            twice = pa.concat_tables([_unordered(held, 9), newer]).combine_chunks()
            await _publish(store, "old-1", {"results": Parts(SCHEMA, {"VA": twice})}, base=current.name)
            # a new key of VA: the part is rewritten (not one for one), its held rows kept
            fresh = held.slice(1, 1).set_column(2, "candidate_id", pa.array([(1 << 41) + 1], pa.int64()))
            applied = await backend.apply([ChangePage(ROWS, "results", fresh)])
            after = store.current
            assert after is not None
            written = await _part((await _parts(store, "results", after.name))["VA"])
            assert arrow_keys.states_key_order(written.schema, _KEY)
            assert written.replace_schema_metadata(None).equals(_sorted(written, _KEY))
            assert written.num_rows == held.num_rows + 1
            assert applied.superseded == 1
            found = await _keyed(store, BY_STATE, held.slice(0, 1).select(list(_KEY)), after.name)
            assert found.rows["votes"].to_pylist() == [999_999]
        finally:
            await backend.close()


_ORDINARY = PartRule("items", ("scope", "item"), scope_column="scope")
_MILLION = 1_000_000
_PER = -(-_MILLION // _SCOPES)
#: the change of 100,000 brand-new keys, each among the held keys of its scope
_NEW = 100_000
_NAMES = pa.array([f"P{index:02d}" for index in range(_SCOPES)], pa.string())


def _held_items(places: np.ndarray, *, new: bool = False, scopes: pa.Array | None = None) -> pa.Table:
    """items at ``places``: the held item at place ``i`` is ``2 * i``, in scope ``i // _PER``; a new one is ``2 * i +
    1``, beside it (so new keys fall among the held ones, never all after them). Scope names as a take of the 51
    names: no Python string a row."""
    places = np.asarray(places, dtype=np.int64)
    items = 2 * places + (1 if new else 0)
    return pa.table(
        {
            "scope": _NAMES.take(pa.array(places // _PER)) if scopes is None else scopes,
            "item": pa.array(items, pa.int64()),
            "n": pa.array(items + 1, pa.int64()),
        },
        schema=_ITEMS,
    )


@pytest.fixture(scope="module")
def million_items() -> pa.Table:
    """1,000,000 items over 51 scopes, built once (a sync fixture: never on a test's event loop)."""
    return _held_items(np.arange(_MILLION))


@pytest.fixture(scope="module")
def million_epoched(million_items: pa.Table) -> pa.Table:
    """the million items, every one at epoch 20 (a sync fixture: never on a test's event loop)."""
    return million_items.append_column("epoch", pa.array(np.full(_MILLION, 20), pa.int64()))


@pytest.fixture(scope="module")
def new_items() -> pa.Table:
    """100,000 items the copy does not hold, each beside a held item of its scope, drawn at random."""
    places = np.sort(np.random.default_rng(5).choice(_MILLION, _NEW, replace=False))
    return _held_items(places, new=True)


def _five(rule: PartRule) -> pa.Table:
    """three held items written again where they are, one new, and one more: for a located table a held item moved to
    another scope, for one keyed with its scope another new item (its key holds its scope, so it cannot move)."""
    other = (
        _held_items(np.array([12]), scopes=pa.array(["P30"]))
        if rule.locator is not None
        else _held_items(np.array([30 * _PER + 7]), new=True)
    )
    return pa.concat_tables(
        [
            _held_items(np.array([7, _MILLION // 2, _MILLION - 1])),
            _held_items(np.array([10 * _PER + 5]), new=True),
            other,
        ]
    )


def _log(rows: int) -> int:
    return math.ceil(math.log2(rows + 1))


class TestAChangeCostsItsOwnRowsAtAMillion:
    """Every stage of an apply does work sized to the change, never to the part or the table (Pace, 2026-12-02): a
    change of ``c`` rows into parts of ``n`` rows (1,000,000 rows over 51 parts, ~19,608 a part) orders the parts it
    writes, finds its keys' held rows and keeps the column tokens by comparing about ``c * log2(n)`` key values, never
    ``n``. Counted, never timed (:attr:`Applied.ordered`, :attr:`Applied.matched`, :attr:`Applied.stamped`,
    :attr:`Applied.located`). Measured before (2026-12-02, located / keyed with its scope): 5 keys ordered 1,980,422 /
    1,451,030 values (a pass over each part written, and a sort of each part a new key landed in), matched 98,032 (a
    hash of each part rewritten) and stamped 117,624 / 176,448 (each column compared whole); 100,000 new keys among
    the held ones compared 76,568,764 locator values and ordered 36,299,847 / 37,399,796.

    The rewritten parts' bytes are still the parts' own: a part is one file of one record batch, written whole."""

    @pytest.mark.parametrize("rule", [_BY_ITEM, _ORDINARY], ids=["located", "with-its-scope"])
    async def test_five_keys_compare_a_few_values_at_every_stage(
        self, store: SharedArrowStore, million_items: pa.Table, rule: PartRule
    ) -> None:
        """Flips if a part written is proven in key order by a pass over its rows or sorted, a part's held rows of
        the change's keys are found by hashing the part, or a column's token is kept by comparing it whole."""
        backend = await _backend(store, ("items", _ITEMS, rule))
        try:
            await backend.apply([ChangePage(ROWS, "items", million_items)], whole={"items"})
            change = _five(rule)
            applied = await backend.apply([ChangePage(ROWS, "items", change)])
            width = len(rule.key)
            # each changed row is written into at most one table part and one locator part (key ``value``), and placed
            # there by key (at most ``ceil(log2(n + 1)) + 1`` a key column, the first held key not less than it), its
            # order with the next proven (one) and its two neighbours compared (two)
            ordered = 2 * change.num_rows * (_log(_PER) + 4) * width
            assert 0 < applied.ordered <= ordered, (applied.ordered, ordered)
            # a key written back into the part holding it is found by the splice that places it (in ``ordered``); a
            # named key the change moves out of its part (the located table's item 12) is searched there, by key
            matched = 2 * change.num_rows * (_log(_PER) + 2) * width
            assert applied.matched <= matched, (applied.matched, matched)
            assert (applied.matched > 0) == (rule.locator is not None), applied.matched
            # a token kept or not by the changed rows' own columns: three rows rewritten in place, every column of
            # theirs compared with the held row's
            assert applied.stamped <= change.num_rows * len(_ITEMS), applied.stamped
            held = await _version_rows(store, "items", _ITEMS)
            assert held.num_rows == _MILLION + (1 if rule.locator is not None else 2)
            await asyncio.to_thread(_parts_in_key_order, store, "items", rule.key, sorted_too=True)
        finally:
            await backend.close()

    @pytest.mark.parametrize("rule", [_BY_ITEM, _ORDINARY], ids=["located", "with-its-scope"])
    async def test_five_keys_one_named_twice_keep_its_newest_row_at_the_changes_cost(
        self, store: SharedArrowStore, million_items: pa.Table, rule: PartRule
    ) -> None:
        """Flips if a part written pays the gate every part passes (a null in its key refused, a key named twice
        resolved newest-wins: study of unknown keys, cause 8) by reading its rows, or a change naming a key twice
        writes it twice. The five rows' change, one of its keys named first in an older page, at 1,000,000 rows: the
        older row is settled away before any part is written (each key's last page wins), nothing is superseded at the
        write, the values compared are the change's (the same bound as the five rows' alone), the parts written are
        the ones its keys land in, and each says it is in key order."""
        backend = await _backend(store, ("items", _ITEMS, rule))
        try:
            await backend.apply([ChangePage(ROWS, "items", million_items)], whole={"items"})
            change = _five(rule)
            older = change.slice(0, 1).set_column(2, "n", pa.array([-1], pa.int64()))
            applied = await backend.apply([ChangePage(ROWS, "items", older), ChangePage(ROWS, "items", change)])
            width = len(rule.key)
            assert applied.superseded == 0
            assert 0 < applied.ordered <= 2 * change.num_rows * (_log(_PER) + 4) * width, applied.ordered
            assert applied.matched <= 2 * change.num_rows * (_log(_PER) + 2) * width, applied.matched
            # each changed row lands in one table part and, located, one locator part: never more parts than that
            landed = len(set(pc.unique(change["scope"]).to_pylist()))
            written = sum(1 for parts in applied.parts.values() for wrote in parts.values() if wrote)
            assert 0 < written <= (2 if rule.locator is not None else 1) * landed + (1 if rule.locator else 0), (
                applied.parts
            )
            await asyncio.to_thread(_parts_in_key_order, store, "items", rule.key)
            current = store.current
            assert current is not None
            found = await _keyed(store, rule, change.slice(0, 1).select(list(rule.key)), current.name)
            assert found.rows["n"].to_pylist() == change["n"].to_pylist()[:1]
        finally:
            await backend.close()

    @pytest.mark.parametrize("rule", [_BY_ITEM, _ORDINARY], ids=["located", "with-its-scope"])
    async def test_five_flagged_keys_compare_at_most_five_held_epochs(
        self, store: SharedArrowStore, million_items: pa.Table, million_epoched: pa.Table, rule: PartRule
    ) -> None:
        """Flips if the newer-row compare (``apply(keep_newer=True)``) reads held rows beyond the epoch at each
        replaced written row's place, searches again, or turns the older row's key away by deleting it. The five rows'
        change at 1,000,000 rows, every held row at epoch 20, the first written row at 12: turned away, the held row
        kept, and the same bounds as the five rows' unflagged. The located table's fifth row, a held item moved to
        another scope's part at epoch 1, is turned away too (2026-12-05: the compare covers a row that moves between
        parts); keyed with its scope, the fifth row is new and compared with nothing."""
        schema = _ITEMS.append(pa.field("epoch", pa.int64()))
        backend = await _backend(store, ("items", schema, rule))
        try:
            await backend.apply([ChangePage(ROWS, "items", million_epoched)], whole={"items"})
            change = _five(rule).append_column("epoch", pa.array([12, 25, 20, 1, 1], pa.int64()))
            applied = await backend.apply([ChangePage(ROWS, "items", change)], keep_newer=True)
            width = len(rule.key)
            # one gather and one compare a written row replacing a held row, in its part or where its move found it:
            # at most the change's rows
            assert 0 < applied.compared <= change.num_rows, applied.compared
            assert applied.turned_away == (2 if rule.locator is not None else 1)
            assert 0 < applied.ordered <= 2 * change.num_rows * (_log(_PER) + 4) * width, applied.ordered
            assert applied.matched <= 2 * change.num_rows * (_log(_PER) + 2) * width, applied.matched
            assert (applied.matched > 0) == (rule.locator is not None), applied.matched
            assert applied.stamped <= change.num_rows * len(schema), applied.stamped
            current = store.current
            assert current is not None
            kept = await _keyed(store, rule, change.slice(0, 1).select(list(rule.key)), current.name)
            assert kept.rows["n"].to_pylist() == [million_items["n"][7].as_py()]
            assert kept.rows["epoch"].to_pylist() == [20]
            assert (await _version_rows(store, "items", schema)).num_rows == _MILLION + (
                1 if rule.locator is not None else 2
            )
        finally:
            await backend.close()

    async def test_five_flagged_keys_two_moved_compare_at_most_five_and_map_no_part_more_than_unflagged(
        self, tmp_path: Path, million_epoched: pa.Table
    ) -> None:
        """Flips if the compare of a row moving between parts (2026-12-05) searches its held part again, reads more of
        it than the epoch at the place the move already finds, or maps a part the same change unflagged does not. Five
        rows into a located million-row table, every held row at epoch 20: three written back in place (one at 12,
        turned away) and two moved to another scope's part (one at 1, turned away; one at 25, moved)."""
        schema = _ITEMS.append(pa.field("epoch", pa.int64()))
        held_rows = million_epoched
        moved = pa.concat_tables(
            [
                _held_items(np.array([12]), scopes=pa.array(["P30"])),
                _held_items(np.array([10 * _PER + 5]), scopes=pa.array(["P40"])),
            ]
        )
        change = pa.concat_tables([_held_items(np.array([7, _MILLION // 2, _MILLION - 1])), moved])
        change = change.append_column("epoch", pa.array([12, 25, 20, 1, 25], pa.int64()))
        runs = {}
        for flagged in (False, True):
            store = SharedArrowStore(tmp_path / f"flagged-{flagged}", max_bytes=1 << 30)
            backend = await _backend(store, ("items", schema, _BY_ITEM))
            try:
                await backend.apply([ChangePage(ROWS, "items", held_rows)], whole={"items"})
                runs[flagged] = await backend.apply([ChangePage(ROWS, "items", change)], keep_newer=flagged)
                if flagged:
                    current = store.current
                    assert current is not None
                    found = (await _keyed(store, _BY_ITEM, moved.select(["item"]), current.name)).rows
                    places = dict(
                        zip(
                            found["item"].to_pylist(),
                            zip(found["scope"].to_pylist(), found["epoch"].to_pylist(), strict=True),
                            strict=True,
                        )
                    )
                    assert places == {24: ("P00", 20), 2 * (10 * _PER + 5): ("P40", 25)}, places
                    assert (await _version_rows(store, "items", schema)).num_rows == _MILLION
            finally:
                await backend.close()
        applied, unflagged = runs[True], runs[False]
        # one gather and one compare a written row with a held row: in its part, or where its move found it
        assert (applied.compared, applied.turned_away) == (5, 2)
        assert 0 < applied.ordered <= 2 * change.num_rows * (_log(_PER) + 4), applied.ordered
        assert 0 < applied.matched <= 2 * change.num_rows * (_log(_PER) + 2), applied.matched
        assert applied.stamped <= change.num_rows * len(schema), applied.stamped
        # the moved rows' held places are the ones the move searches unflagged: never searched again, never more parts
        assert applied.located <= unflagged.located, (applied.located, unflagged.located)
        assert applied.matched <= unflagged.matched, (applied.matched, unflagged.matched)
        assert 0 < applied.mapped <= unflagged.mapped, (applied.mapped, unflagged.mapped)

    @pytest.mark.parametrize("rule", [_BY_ITEM, _ORDINARY], ids=["located", "with-its-scope"])
    async def test_a_hundred_thousand_new_keys_compare_less_than_the_whole_copy_holds(
        self, store: SharedArrowStore, million_items: pa.Table, new_items: pa.Table, rule: PartRule
    ) -> None:
        """Flips if the new keys are searched a value at a time in every locator part (81,465,830 values, where the
        hash of the whole locator before c37f787d1 pushed 12 a held value: 12,000,007), or a part a new key lands in
        is sorted whole or passed over to prove its order."""
        backend = await _backend(store, ("items", _ITEMS, rule))
        try:
            await backend.apply([ChangePage(ROWS, "items", million_items)], whole={"items"})
            applied = await backend.apply([ChangePage(ROWS, "items", new_items)])
            width = len(rule.key)
            # as many values as the whole locator's hash pushed, at most
            assert applied.located <= 12 * _MILLION, applied.located
            # each new row placed by key in its table part and, for a located table, its locator part: the shorter
            # side's keys searched in the longer, ``ceil(log2(rows + 1)) + 1`` a key column at most, the batch's
            # ascent proven and each row's two neighbours compared
            parts = 2 if rule.locator is not None else 1
            ordered = parts * _NEW * (_log(_PER + _NEW) + 4) * width
            assert 0 < applied.ordered <= ordered, (applied.ordered, ordered)
            # a new key of a located table names no held part (its locator holds no value of it), so is searched in
            # none; one keyed with its scope is searched in its scope's part
            matched = 2 * _NEW * (_log(_PER + _NEW) + 2) * width
            assert applied.matched <= matched, (applied.matched, matched)
            # every part grew: no column of one compared
            assert applied.stamped == 0, applied.stamped
            assert (await _version_rows(store, "items", _ITEMS)).num_rows == _MILLION + _NEW
            for table, key in (("items", rule.key), (f"{_LOCATED}items", ("value",))):
                await asyncio.to_thread(_parts_in_key_order, store, table, key)
        finally:
            await backend.close()

    async def test_a_small_scope_let_go_whole_beside_a_million_rows_reads_and_writes_nothing(
        self, store: SharedArrowStore, million_items: pa.Table
    ) -> None:
        """Flips if letting a scope go whole (a per-scope reload staging no part, the record of recent deletes'
        trim) reads a row of any part, rewrites one, or re-links another scope's: five rows in their own scope beside
        1,000,000 over 51 scopes, the five let go, every counter of the apply's work at zero and the 51 parts the
        version before's files."""
        backend = await _backend(store, ("items", _ITEMS, _ORDINARY))
        try:
            small = pa.table(
                {
                    "scope": pa.array(["Q"] * 5, pa.string()),
                    "item": pa.array(range(5), pa.int64()),
                    "n": pa.array(range(5), pa.int64()),
                },
                schema=_ITEMS,
            )
            await backend.apply([ChangePage(ROWS, "items", pa.concat_tables([million_items, small]))], whole={"items"})
            before = await _files(store, "items")
            assert len(before) == _SCOPES + 1
            applied = await backend.publish_reload(_scopes_let_go(backend, "items", "scope", ["Q"]))
            assert applied.parts == {"items": {"Q": False}}
            counted = (
                applied.rows,
                applied.written_bytes,
                applied.located,
                applied.reordered,
                applied.reordered_rows,
                applied.superseded,
                applied.ordered,
                applied.matched,
                applied.stamped,
                applied.compared,
            )
            assert counted == (0,) * len(counted), counted
            after = await _files(store, "items")
            assert after == {part: held for part, held in before.items() if part != "Q"}
            assert (await _version_rows(store, "items", _ITEMS)).num_rows == _MILLION
        finally:
            await backend.close()


class TestATableKeptAcrossScopesCostsItsPartNotTheCopy:
    """A change of one key of a derived table kept across scopes (357 rows: 7 a scope of 51) beside a 1,000,000-row
    table writes that table's one part and the change's one scope part, and names the one key: nothing it writes
    grows with the copy."""

    async def test_one_key_changed_beside_a_million_rows_writes_one_part_of_it_and_names_one_key(
        self, store: SharedArrowStore, million_items: pa.Table
    ) -> None:
        """Flips if a one-key change rewrites more than its scope's part of the copy and the kept table's one part,
        names other keys than its own, or leaves the kept table past its 357 rows."""
        backend = await _backend(
            store,
            ("items", _ITEMS, PartRule("items", ("scope", "item"), scope_column="scope")),
            (
                copy_hooks.COUNTS,
                copy_hooks.COUNTS_SCHEMA,
                PartRule(copy_hooks.COUNTS, ("scope", "bucket"), across_scopes=400),
            ),
            hooks=copy_hooks.BucketCounts(),
            preload=(copy_hooks.__name__,),
        )
        try:
            first = await backend.apply([ChangePage(ROWS, "items", million_items)], whole={"items"})
            assert first.derived_keys[copy_hooks.COUNTS].num_rows == 357
            held = million_items.slice(17 * _PER + 3, 1)
            changed = pa.table({"scope": held["scope"], "item": held["item"], "n": pa.array([-1], pa.int64())})
            applied = await backend.apply([ChangePage(ROWS, "items", changed)])
            bucket = held["item"][0].as_py() % 7
            keys = applied.derived_keys[copy_hooks.COUNTS]
            assert list(zip(keys["scope"].to_pylist(), keys["bucket"].to_pylist(), strict=True)) == [
                ("P17", str(bucket))
            ]
            assert applied.parts == {"items": {"P17": True}, copy_hooks.COUNTS: {WHOLE_PART: True}}
            counts = await _version_rows(store, copy_hooks.COUNTS, copy_hooks.COUNTS_SCHEMA)
            assert counts.num_rows == 357
        finally:
            await backend.close()


#: items carrying the row epoch a writer stamped them with (null for a row with none)
_EPOCHED = copy_hooks.HEARD_SCHEMA
_BY_SCOPE = PartRule("items", ("scope", "item"), scope_column="scope")


def _epoched(scope: str, items: Sequence[int], ns: Sequence[int], epochs: Sequence[int | None]) -> pa.Table:
    return pa.table(
        {
            "scope": pa.array([scope] * len(items), pa.string()),
            "item": pa.array(items, pa.int64()),
            "n": pa.array(ns, pa.int64()),
            "epoch": pa.array(epochs, pa.int64()),
        },
        schema=_EPOCHED,
    )


def _held_epoched() -> pa.Table:
    """P00 items 0..9 at epoch 20 (item 8 with none), P01 items 100..104 at epoch 20; each item's ``n`` its own."""
    p00 = _epoched("P00", list(range(10)), list(range(10)), [20] * 8 + [None, 20])
    p01 = _epoched("P01", list(range(100, 105)), list(range(100, 105)), [20] * 5)
    return pa.concat_tables([p00, p01])


#: the change every case below writes into P00: item 1 at 12 under the held 20 (turned away when flagged); item 2 at
#: 20 (equal: applies); item 3 at 25 (applies); item 8 at 5 over a held row with no epoch (applies); item 4 with no
#: epoch (applies)
_CHANGE = _epoched("P00", [1, 2, 3, 8, 4], [-1, -2, -3, -8, -4], [12, 20, 25, 5, None])


async def _heard_backend(store: SharedArrowStore, rule: PartRule = _BY_SCOPE, schema: pa.Schema = _EPOCHED) -> Any:
    return await _backend(
        store,
        ("items", schema, rule),
        (copy_hooks.HEARD, copy_hooks.HEARD_SCHEMA, PartRule(copy_hooks.HEARD, ("scope", "item"))),
        (copy_hooks.HEARD_TOUCHED, copy_hooks.HEARD_TOUCHED_SCHEMA, PartRule(copy_hooks.HEARD_TOUCHED, ("scope",))),
        (copy_hooks.HEARD_GONE, copy_hooks.HEARD_GONE_SCHEMA, PartRule(copy_hooks.HEARD_GONE, ("scope", "item"))),
        hooks=copy_hooks.HeardRows(),
        preload=(copy_hooks.__name__,),
    )


def _by_item(rows: pa.Table) -> dict[tuple[str, int], tuple[int, int | None]]:
    """each row's (n, epoch) by its (scope, item): a handful of rows, read in the test alone."""
    return {
        (scope, item): (n, epoch)
        for scope, item, n, epoch in zip(
            rows["scope"].to_pylist(),
            rows["item"].to_pylist(),
            rows["n"].to_pylist(),
            rows["epoch"].to_pylist(),
            strict=True,
        )
    }


async def _heard(store: SharedArrowStore) -> set[tuple[str, int]]:
    rows = await _version_rows(store, copy_hooks.HEARD, copy_hooks.HEARD_SCHEMA)
    return set(zip(rows["scope"].to_pylist(), rows["item"].to_pylist(), strict=True))


async def _touched(store: SharedArrowStore) -> list[str]:
    return sorted(
        (await _version_rows(store, copy_hooks.HEARD_TOUCHED, copy_hooks.HEARD_TOUCHED_SCHEMA))["scope"].to_pylist()
    )


async def _heard_gone(store: SharedArrowStore) -> set[tuple[str, int]]:
    rows = await _version_rows(store, copy_hooks.HEARD_GONE, copy_hooks.HEARD_GONE_SCHEMA)
    return set(zip(rows["scope"].to_pylist(), rows["item"].to_pylist(), strict=True))


async def _found(store: SharedArrowStore, items: Sequence[int]) -> dict[int, tuple[str, int | None]]:
    """each item's (scope, epoch) as a keyed read through the located table's locator finds it, on a thread."""
    keys = pa.table({"item": pa.array(items, pa.int64())})
    rows = (await _keyed(store, _BY_ITEM, keys)).rows
    return {
        item: (scope, epoch)
        for item, scope, epoch in zip(
            rows["item"].to_pylist(), rows["scope"].to_pylist(), rows["epoch"].to_pylist(), strict=True
        )
    }


def _moved_after(moves: dict[tuple[str, int], pa.Table]) -> dict[tuple[str, int], Any]:
    """the held rows with each of ``moves``' held keys (scope, item) replaced by its one written row, in its scope."""
    expected = _by_item(_held_epoched())
    for held, written in moves.items():
        del expected[held]
        expected.update(_by_item(written))
    return expected


def _expected_after(change: pa.Table, turned: Sequence[tuple[str, int]] = ()) -> dict[tuple[str, int], Any]:
    expected = _by_item(_held_epoched())
    for key, value in _by_item(change).items():
        if key not in turned:
            expected[key] = value
    return expected


class TestTheCopyKeepsTheNewerRow:
    """Flagged (``apply(keep_newer=True)``, the copy follower's delta-file passes once wired), a written row whose
    ``epoch`` is below the held row's of its key (both known) is turned away: the copy keeps the held row, and the
    hooks never hear the row that did not land. Equal applies; a null on either side, or no ``epoch`` column, applies
    as before. Unflagged, every change applies as it always did. The same rule holds on the keyed splice, on a held
    part rewritten by its join (a part not saying it is in key order) and on a table cut afresh (its rule changed)."""

    async def test_a_flagged_row_below_the_held_epoch_is_turned_away_and_unheard(self, store: SharedArrowStore) -> None:
        """Flips if the older row lands, its key is deleted instead of kept, the hooks hear it, or an equal, newer or
        epoch-less row is turned away."""
        backend = await _heard_backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            applied = await backend.apply([ChangePage(ROWS, "items", _CHANGE)], keep_newer=True)
            assert (applied.compared, applied.turned_away) == (5, 1)
            # the rows upserted: the four that landed, and the hooks' four heard rows and one touched scope
            assert applied.rows == 4 + 4 + 1
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == _expected_after(_CHANGE, [("P00", 1)])
            assert await _heard(store) == {("P00", 2), ("P00", 3), ("P00", 8), ("P00", 4)}
            assert await _touched(store) == ["P00"]
        finally:
            await backend.close()

    async def test_unflagged_the_older_row_applies_as_before(self, store: SharedArrowStore) -> None:
        """Flips if the default compares anything: every caller but the follower's delta-file passes is unchanged."""
        backend = await _heard_backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            applied = await backend.apply([ChangePage(ROWS, "items", _CHANGE)])
            assert (applied.compared, applied.turned_away) == (0, 0)
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == _expected_after(_CHANGE)
            assert await _heard(store) == {("P00", item) for item in (1, 2, 3, 8, 4)}
        finally:
            await backend.close()

    async def test_a_table_without_epoch_applies_as_before_when_flagged(self, store: SharedArrowStore) -> None:
        """Flips if a copy holding no ``epoch`` column compares or turns away anything."""
        backend = await _heard_backend(store, schema=_ITEMS)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched().drop_columns(["epoch"]))], whole={"items"})
            applied = await backend.apply([ChangePage(ROWS, "items", _CHANGE.drop_columns(["epoch"]))], keep_newer=True)
            assert (applied.compared, applied.turned_away) == (0, 0)
            rows = await _version_rows(store, "items", _ITEMS)
            assert rows.filter(pc.equal(rows["item"], 1))["n"].to_pylist() == [-1]
            assert await _heard(store) == {("P00", item) for item in (1, 2, 3, 8, 4)}
        finally:
            await backend.close()

    async def test_the_same_rule_on_a_held_part_rewritten_by_its_join(self, store: SharedArrowStore) -> None:
        """Flips if the fallback for a part not saying it is in key order (``_part_rows``) lets the older row land,
        deletes its key, or reports it to the hooks."""
        backend = await _heard_backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            current = store.current
            assert current is not None
            unordered = _unordered(await _part((await _parts(store, "items", current.name))["P00"]), 3)
            await _publish(store, "old-1", {"items": Parts(_EPOCHED, {"P00": unordered})}, base=current.name)
            applied = await backend.apply([ChangePage(ROWS, "items", _CHANGE)], keep_newer=True)
            # the fallback's join hashes the held part whole (its rows, ``matched``); the splice searches by key
            assert applied.matched == unordered.num_rows, "the change did not take the fallback path"
            assert (applied.compared, applied.turned_away) == (5, 1)
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == _expected_after(_CHANGE, [("P00", 1)])
            assert await _heard(store) == {("P00", 2), ("P00", 3), ("P00", 8), ("P00", 4)}
        finally:
            await backend.close()

    async def test_the_same_rule_on_a_table_cut_afresh(self, store: SharedArrowStore) -> None:
        """Flips if a table re-cut to a new rule as the change lands (``afresh``) lets the older row land, deletes its
        key, or reports it to the hooks."""
        backend = await _heard_backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            backend.use_rules({**backend.rules, "items": PartRule("items", ("scope", "item"))})
            applied = await backend.apply([ChangePage(ROWS, "items", _CHANGE)], keep_newer=True)
            assert applied.parts["items"].get(WHOLE_PART) is True, applied.parts
            assert (applied.compared, applied.turned_away) == (5, 1)
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == _expected_after(_CHANGE, [("P00", 1)])
            assert await _heard(store) == {("P00", 2), ("P00", 3), ("P00", 8), ("P00", 4)}
        finally:
            await backend.close()

    async def test_a_mixed_change_ends_exactly_right_and_the_hooks_hear_exactly_what_landed(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a turned-away row's key is lost or rewritten, its part (P01, whose every written row is turned
        away) is rewritten or reported touched, a new key or a delete beside them goes missing, or the hooks hear a
        row that did not land."""
        backend = await _heard_backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            before = await _files(store, "items")
            change = pa.concat_tables(
                [
                    _epoched("P00", [1, 2, 50], [-1, -2, -50], [12, 25, 1]),
                    _epoched("P01", [101], [-101], [10]),
                    _epoched("P02", [200], [-200], [3]),
                ]
            )
            deleted = _epoched("P00", [5], [0], [None]).select(["scope", "item"])
            applied = await backend.apply(
                [ChangePage(ROWS, "items", change), ChangePage(KEYS, "items", deleted)], keep_newer=True
            )
            assert (applied.compared, applied.turned_away) == (3, 2)
            expected = _expected_after(change, [("P00", 1), ("P01", 101)])
            del expected[("P00", 5)]
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == expected
            assert "P01" not in applied.parts["items"], applied.parts
            assert (await _files(store, "items"))["P01"] == before["P01"]
            assert await _heard(store) == {("P00", 2), ("P00", 50), ("P02", 200)}
            assert await _touched(store) == ["P00", "P02"]
        finally:
            await backend.close()

    async def test_a_flagged_row_moved_below_the_held_epoch_stays_where_it_was_and_unheard(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a located table's key written into another scope's part below its held row's epoch lands there,
        leaves its held part, moves its locator value, or the hooks hear of it: as a row, a deleted row, or a scope
        touched (2026-12-05: the compare covers a row that moves between parts)."""
        backend = await _heard_backend(store, rule=_BY_ITEM)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            before, located = await _files(store, "items"), await _files(store, f"{_LOCATED}items")
            moved = _epoched("P01", [3], [-3], [12])
            applied = await backend.apply([ChangePage(ROWS, "items", moved)], keep_newer=True)
            assert (applied.compared, applied.turned_away) == (1, 1)
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == _by_item(_held_epoched())
            assert not applied.parts.get("items") and not applied.parts.get(f"{_LOCATED}items"), applied.parts
            assert await _files(store, "items") == before and await _files(store, f"{_LOCATED}items") == located
            assert await _found(store, [3]) == {3: ("P00", 20)}
            assert (await _heard(store), await _heard_gone(store), await _touched(store)) == (set(), set(), [])
        finally:
            await backend.close()

    async def test_a_flagged_row_moved_at_a_newer_epoch_leaves_its_held_part(self, store: SharedArrowStore) -> None:
        """Flips if a moved row newer than its held row is turned away, stays in its old part as well, or the hooks
        miss it or either scope."""
        backend = await _heard_backend(store, rule=_BY_ITEM)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            moved = _epoched("P01", [3], [-3], [25])
            applied = await backend.apply([ChangePage(ROWS, "items", moved)], keep_newer=True)
            assert (applied.compared, applied.turned_away) == (1, 0)
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == _moved_after({("P00", 3): moved})
            assert await _found(store, [3]) == {3: ("P01", 25)}
            assert (await _heard(store), await _heard_gone(store), await _touched(store)) == (
                {("P01", 3)},
                set(),
                ["P00", "P01"],
            )
        finally:
            await backend.close()

    async def test_a_flagged_moved_row_with_a_null_epoch_on_either_side_moves(self, store: SharedArrowStore) -> None:
        """Flips if a moved row with no epoch, or moved over a held row with none, is turned away."""
        backend = await _heard_backend(store, rule=_BY_ITEM)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            moved = _epoched("P01", [3, 8], [-3, -8], [None, 5])
            applied = await backend.apply([ChangePage(ROWS, "items", moved)], keep_newer=True)
            assert (applied.compared, applied.turned_away) == (2, 0)
            expected = _moved_after({("P00", 3): moved.slice(0, 1), ("P00", 8): moved.slice(1, 1)})
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == expected
            assert await _found(store, [3, 8]) == {3: ("P01", None), 8: ("P01", 5)}
            assert await _heard(store) == {("P01", 3), ("P01", 8)}
        finally:
            await backend.close()

    async def test_unflagged_an_older_moved_row_moves_as_before(self, store: SharedArrowStore) -> None:
        """Flips if the default compares a moved row: every caller but the follower's delta-file passes is
        unchanged."""
        backend = await _heard_backend(store, rule=_BY_ITEM)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            moved = _epoched("P01", [3], [-3], [12])
            applied = await backend.apply([ChangePage(ROWS, "items", moved)])
            assert (applied.compared, applied.turned_away) == (0, 0)
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == _moved_after({("P00", 3): moved})
            assert await _found(store, [3]) == {3: ("P01", 12)}
            assert (await _heard(store), await _touched(store)) == ({("P01", 3)}, ["P00", "P01"])
        finally:
            await backend.close()

    async def test_a_mixed_change_of_moved_rows_ends_exactly_right_and_the_hooks_hear_exactly_what_landed(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if any of a moved-and-turned-away row (each way between two parts), a moved-and-applied row, a
        same-part row turned away and a new key ends in the wrong part, is lost or doubled, the locator answers
        another part for any, or the hooks hear a row that did not land."""
        backend = await _heard_backend(store, rule=_BY_ITEM)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_epoched())], whole={"items"})
            into_p01 = _epoched("P01", [3, 5], [-3, -5], [12, 30])
            change = pa.concat_tables(
                [into_p01, _epoched("P00", [1, 101], [-1, -101], [12, 10]), _epoched("P02", [50], [-50], [1])]
            )
            applied = await backend.apply([ChangePage(ROWS, "items", change)], keep_newer=True)
            assert (applied.compared, applied.turned_away) == (4, 3)
            expected = _moved_after({("P00", 5): into_p01.slice(1, 1)})
            expected[("P02", 50)] = (-50, 1)
            assert _by_item(await _version_rows(store, "items", _EPOCHED)) == expected
            assert await _found(store, [1, 3, 5, 50, 101]) == {
                1: ("P00", 20),
                3: ("P00", 20),
                5: ("P01", 30),
                50: ("P02", 1),
                101: ("P01", 20),
            }
            assert applied.parts["items"] == {"P00": True, "P01": True, "P02": True}, applied.parts
            assert set(applied.parts[f"{_LOCATED}items"]) == {"P00", "P01", "P02"}, applied.parts
            assert await _heard(store) == {("P01", 5), ("P02", 50)}
            assert (await _heard_gone(store), await _touched(store)) == (set(), ["P00", "P01", "P02"])
        finally:
            await backend.close()


#: the wall minutes the record tests' entries are stamped in
_MINUTE = 29_480_000


def _stamp(minute: int, at: int) -> int:
    """an epoch stamped ``at`` ms into wall minute ``minute``: the wall part above the logical bits, read back by
    ``row_epoch.epoch_wall_ms``, and a logical part of 3."""
    stamp = ((minute * 60_000 + at) << 15) + 3
    assert epoch_wall_ms(stamp) == minute * 60_000 + at
    return stamp


def _cleared(entries: Sequence[tuple[str | None, str | None, int | None, int]]) -> pa.Table:
    """``results``' keys and prefixes as a delta file names them (``arrow_keys.prefix_table_schema``): each entry's
    named columns, a null past its width."""
    columns = list(zip(*entries, strict=True))
    fields = [SCHEMA.field(column) for column in _KEY]
    return pa.Table.from_arrays(
        [pa.array(values, field.type) for values, field in zip(columns[:3], fields, strict=True)]
        + [pa.array(columns[3], pa.int32())],
        schema=arrow_keys.prefix_table_schema(fields),
    )


def _full_keys(state: str, count: int, start: int = 0) -> pa.Table:
    """``count`` full keys of one state, as a delta file names them: every column named, width 3."""
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "office_key": pa.array(["G"] * count, pa.string()),
            "candidate_id": pa.array(np.arange(start, start + count), pa.int64()),
            arrow_keys.PREFIX_WIDTH: pa.array(np.full(count, 3), pa.int32()),
        },
        schema=arrow_keys.prefix_table_schema([SCHEMA.field(column) for column in _KEY]),
    )


def _stamps(minute: int, count: int) -> pa.Array:
    return pa.array([_stamp(minute, at) for at in range(count)], pa.int64())


class TestTheRecordOfRecentDeletes:
    """A delta-file table's record of recent deletes (``SharedCopyBackend(records=)``, chosen 2026-12-05): a table of
    its own beside the table, keyed by its minute bucket, the entry's depth and the table's key, every key column not
    null and filled past the depth, cut a part a bucket. Declared here; written and read by later steps."""

    async def test_a_reset_a_prefix_and_a_full_key_of_the_same_values_are_three_rows_in_key_order(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a prefix or a reset is refused for a null in its key, two of the three entries collapse into one
        row, the part is not in key order, or a probe filled the same way does not find its entry by key."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=("results",))
        try:
            record = backend.record_table("results")
            rule = backend.rules[record]
            schema = backend.schemas[record]
            assert record not in ("results",) and rule.scope_column == rule.key[0] and rule.locator is None
            # every key column of the record is declared not null: depth says what an entry names, never a null
            assert all(not schema.field(column).nullable for column in rule.key)
            entries = _cleared([("VA", "7", 11, 3), (None, None, None, 0), ("VA", None, None, 1)])
            stamps = pa.array([_stamp(_MINUTE, 30), _stamp(_MINUTE, 10), _stamp(_MINUTE, 20)], pa.int64())
            page = backend.record_page("results", entries, stamps, pa.array([False, False, True]))
            await backend.apply([ChangePage(ROWS, record, page)])
            held = await _version_rows(store, record, schema)
            assert [tuple(row.values()) for row in held.to_pylist()] == [
                (_MINUTE, 0, "", "", 0, _stamp(_MINUTE, 10), False),
                (_MINUTE, 1, "VA", "", 0, _stamp(_MINUTE, 20), True),
                (_MINUTE, 3, "VA", "7", 11, _stamp(_MINUTE, 30), False),
            ]
            assert held.column(0).to_pylist() == [
                epoch_wall_ms(stamp) // 60_000 for stamp in held.column(5).to_pylist()
            ]
            current = store.current
            assert current is not None
            (path,) = (await _parts(store, record, current.name)).values()
            assert arrow_keys.states_key_order((await _part(path)).schema, rule.key)
            # a probe at each depth, filled as the page fills, finds that entry alone by key
            found = await _keyed(store, rule, page.select(list(rule.key)).slice(1, 1), current.name)
            assert found.rows.column(1).to_pylist() == [0]
        finally:
            await backend.close()

    async def test_a_five_entry_change_across_two_buckets_writes_those_two_buckets_alone(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a record change writes a bucket it does not land in, or compares more than its own entries' few
        key values: 20 buckets of 1,000 entries each, then five entries in two of them."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=("results",))
        try:
            record = backend.record_table("results")
            held = [
                backend.record_page(
                    "results",
                    _full_keys(f"S{at:02d}", 1_000),
                    _stamps(_MINUTE + at, 1_000),
                    pa.array(np.zeros(1_000, bool)),
                )
                for at in range(20)
            ]
            await backend.apply([ChangePage(ROWS, record, page) for page in held])
            before = await _files(store, record)
            assert sorted(before) == [str(_MINUTE + at) for at in range(20)]
            change = pa.concat_tables(
                [
                    backend.record_page(
                        "results", _full_keys("S03", 3, start=5_000), _stamps(_MINUTE + 3, 3), pa.array([False] * 3)
                    ),
                    backend.record_page(
                        "results", _full_keys("S11", 2, start=5_000), _stamps(_MINUTE + 11, 2), pa.array([True] * 2)
                    ),
                ]
            )
            applied = await backend.apply([ChangePage(ROWS, record, change)])
            assert applied.parts == {record: {str(_MINUTE + 3): True, str(_MINUTE + 11): True}}
            after = await _files(store, record)
            assert after.keys() == before.keys()
            assert all(after[part] == before[part] for part in after if part not in applied.parts[record])
            width = len(backend.rules[record].key)
            assert 0 < applied.ordered <= 2 * change.num_rows * (_log(1_000) + 4) * width, applied.ordered
            assert applied.matched <= 2 * change.num_rows * (_log(1_000) + 2) * width, applied.matched
            assert (await _version_rows(store, record, backend.schemas[record])).num_rows == 20_005
        finally:
            await backend.close()

    async def test_a_record_of_a_table_keyed_by_a_type_with_no_fixed_fill_is_refused(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a record is declared for a table whose key holds a type the record has no fixed value to fill past
        a depth with (a float), rather than refused as the backend is made."""
        floats = pa.schema(
            [pa.field("state", pa.string()), pa.field("share", pa.float64()), pa.field("votes", pa.int64())]
        )
        rule = PartRule("shares", ("state", "share"), scope_column="state")
        with pytest.raises(ValueError, match="share"):
            SharedCopyBackend(store, {"shares": floats}, {"shares": rule}, records=("shares",))


class TestTheApplyWritesTheRecord:
    """The record of recent deletes is written in the same change as its table's rows (2026-12-05): a record page
    spells its keys as the copy holds the table's, product hooks never hear of the record table, a table the copy keeps
    no record of writes nothing new, and the record's write costs its own few buckets alone."""

    async def test_a_record_entry_spells_its_key_as_the_copy_holds_the_table_s_rows(self, tmp_path: Path) -> None:
        """Flips if a record entry's one-spelling text key (a NUMERIC held as text) or instant key is held in another
        spelling than the table's own row of that key, or a fill past an entry's depth is respelled."""
        cases: tuple[tuple[dict[str, Any], str, str], ...] = (
            ({"canonical": {"results": {"office_key": "numeric"}}}, "07.50", "7.5"),
            (
                {"instants": {"results": ("office_key",)}},
                "2026-11-03T23:59:00Z",
                "2026-11-03T23:59:00.000000+00:00",
            ),
        )
        for at, (kept, raw, held) in enumerate(cases):
            store = SharedArrowStore(tmp_path / f"spelled-{at}", max_bytes=1 << 28)
            backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=("results",), **kept)
            try:
                record = backend.record_table("results")
                row = pa.table({"state": ["VA"], "office_key": [raw], "candidate_id": [1], "votes": [3]}, schema=SCHEMA)
                entries = _cleared([("VA", raw, 1, 3), ("VA", None, None, 1)])
                stamps = pa.array([_stamp(_MINUTE, 1), _stamp(_MINUTE, 2)], pa.int64())
                page = backend.record_page("results", entries, stamps, pa.array([False, False]))
                await backend.apply([ChangePage(ROWS, "results", row), ChangePage(ROWS, record, page)])
                rows = await _version_rows(store, "results", SCHEMA)
                entries_held = await _version_rows(store, record, backend.schemas[record])
                assert rows.column("office_key").to_pylist() == [held]
                assert sorted(entries_held.column("office_key").to_pylist()) == ["", held]
            finally:
                await backend.close()

    async def test_product_hooks_hear_nothing_of_the_record_table(self, store: SharedArrowStore) -> None:
        """Flips if a change carrying a record page tells the product's hooks of the record table in any field, or
        names one of its minute buckets among the scopes the change touched."""
        backend = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            (
                copy_hooks.HEARD_TABLES,
                copy_hooks.HEARD_TABLES_SCHEMA,
                PartRule(copy_hooks.HEARD_TABLES, ("where", "name")),
            ),
            records=("results",),
            hooks=copy_hooks.HeardTables(),
            preload=(copy_hooks.__name__,),
        )
        try:
            record = backend.record_table("results")
            rows = _rows(200, 4)
            await backend.apply([ChangePage(ROWS, "results", rows)])
            gone = rows.filter(pc.equal(rows["state"], "VA")).slice(0, 2).select(_KEY)
            entries = _cleared([(*key.values(), 3) for key in gone.to_pylist()])
            page = backend.record_page("results", entries, _stamps(_MINUTE, 2), pa.array([False, False]))
            applied = await backend.apply([ChangePage(KEYS, "results", gone), ChangePage(ROWS, record, page)])
            assert applied.parts[record] == {str(_MINUTE): True}
            heard = (await _version_rows(store, copy_hooks.HEARD_TABLES, copy_hooks.HEARD_TABLES_SCHEMA)).to_pylist()
            assert heard, "the hooks heard nothing"
            assert not [row for row in heard if row["name"].startswith("__record__")], heard
            assert sorted(row["name"] for row in heard if row["where"] == "touched") == ["VA"]
            assert {row["name"] for row in heard if row["where"] == "rows"} == {"results"}
        finally:
            await backend.close()

    async def test_a_change_with_two_stamped_deletes_writes_their_buckets_alone_and_costs_the_table_nothing(
        self, tmp_path: Path
    ) -> None:
        """Flips if a five-row change with two stamped deletes writes more than two record parts, changes what it
        writes of its table, or costs the table's own parts more work (``ordered``, ``matched``) than the same change
        with no record; or if a backend keeping no record (``records=`` not naming the table) writes anything new."""
        base = _rows(5_000, 5)
        va = base.filter(pc.equal(base["state"], "VA"))
        gone = va.slice(0, 2).select(_KEY)
        upserts = pa.table(
            {
                "state": ["VA", "IL", "OH"],
                "office_key": ["x1", "x2", "x3"],
                "candidate_id": pa.array([1, 2, 3], pa.int64()),
                "votes": pa.array([7, 8, 9], pa.int64()),
            },
            schema=SCHEMA,
        )
        change = [ChangePage(ROWS, "results", upserts), ChangePage(KEYS, "results", gone)]
        stamps = pa.array([_stamp(_MINUTE, 5), _stamp(_MINUTE + 1, 5)], pa.int64())
        entries = _cleared([(*key.values(), 3) for key in gone.to_pylist()])
        outcomes: dict[str, Any] = {}
        for name, records, pages in (
            ("plain", (), "table"),
            ("kept", ("results",), "both"),
            ("record_alone", ("results",), "record"),
        ):
            store = SharedArrowStore(tmp_path / name, max_bytes=1 << 30)
            backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=records)
            try:
                await backend.apply([ChangePage(ROWS, "results", base)])
                record = (
                    []
                    if not records
                    else [
                        ChangePage(
                            ROWS,
                            backend.record_table("results"),
                            backend.record_page("results", entries, stamps, pa.array([False, False])),
                        )
                    ]
                )
                applied = await backend.apply({"table": change, "both": [*change, *record], "record": record}[pages])
                current = store.current
                assert current is not None
                names = await _in_version(store, lambda mapped: sorted(mapped.tables))
                outcomes[name] = (applied, names, backend.records, backend.record_spec("results"))
            finally:
                await backend.close()
        plain, plain_names, plain_records, plain_spec = outcomes["plain"]
        kept, kept_names, _, _ = outcomes["kept"]
        alone, _, _, _ = outcomes["record_alone"]
        # a table the copy keeps no record of: no record table, no spec, nothing written beside its own parts
        assert plain_records == frozenset() and plain_spec is None
        assert not [name for name in plain_names if name.startswith("__record__")], plain_names
        assert set(plain.parts) == {"results"}
        # kept: the table's parts as without the record, the record's two buckets alone
        assert kept.parts["results"] == plain.parts["results"]
        assert kept.parts["__record__results"] == {str(_MINUTE): True, str(_MINUTE + 1): True}
        assert set(kept.parts) == {"results", "__record__results"}
        assert "__record__results" in kept_names
        # the table's own work unchanged: the change with the record costs the change without it plus the record's
        assert kept.ordered == plain.ordered + alone.ordered, (kept.ordered, plain.ordered, alone.ordered)
        assert kept.matched == plain.matched + alone.matched, (kept.matched, plain.matched, alone.matched)
        assert kept.rows == plain.rows + 2


def _floor_minute(newest: int) -> int:
    """the wall minute of the record window's floor for ``newest``, the newest row epoch applied: buckets below it go."""
    return epoch_wall_ms(cleanup_floor(newest)) // 60_000


def _trim(backend: SharedCopyBackend, table: str, minute: int) -> ChangePage:
    """the trim of ``table``'s record of recent deletes to ``minute`` (``copy_stages.stage_record_trim``'s page)."""
    return ChangePage(TRIM, backend.record_table(table), pa.table({"_3tears_bucket": pa.array([minute], pa.int64())}))


def _one_a_minute(backend: SharedCopyBackend, minutes: Sequence[int]) -> pa.Table:
    """a delete of ``("VA", "k<m>", m)`` recorded in each minute ``m`` of ``minutes``."""
    entries = _cleared([("VA", f"k{minute}", minute, 3) for minute in minutes])
    stamps = pa.array([_stamp(minute, 1) for minute in minutes], pa.int64())
    return backend.record_page("results", entries, stamps, pa.array([False] * len(minutes)))


async def _probe(store: SharedArrowStore, record: str, minute: int) -> int:
    """the record entries a keyed probe for the key deleted in ``minute`` finds, read on a thread."""
    current = store.current
    assert current is not None
    keys = pa.table({"state": ["VA"], "office_key": [f"k{minute}"], "candidate_id": [str(minute)]})
    found = await asyncio.to_thread(record_version_entries, store.root, current.name, record, keys)
    return int(found.rows.num_rows)


class TestTheRecordWindowLetsOldBucketsGo:
    """The record of recent deletes keeps a 20-minute window behind the newest row epoch its table applied
    (``cleanup_floor``, 2026-12-05): a change's trim page lets every bucket wholly below the floor's minute go whole in
    the same apply, through the step that lets a scope go (``_reloaded``), the buckets read off the version's manifest.
    No row of a dropped bucket is read, every other bucket keeps its file, and the product's hooks hear nothing."""

    async def test_buckets_wholly_below_the_floor_go_whole_and_the_floors_own_minute_stays(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a change in minute 22 does not let bucket 1 go (wholly below the floor's minute 2), lets the
        floor's own minute or a later one go, rewrites a kept bucket's file, or a key of a dropped bucket is still
        found by the merge's keyed probe; or if a later change in minute 25 does not let minutes 2 to 4 go."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=("results",))
        try:
            record = backend.record_table("results")
            minutes = [_MINUTE + at for at in range(1, 23)]
            await backend.apply([ChangePage(ROWS, record, _one_a_minute(backend, minutes))])
            before = await _files(store, record)
            assert sorted(before) == [str(minute) for minute in minutes]
            row = pa.table({"state": ["VA"], "office_key": ["x"], "candidate_id": [1], "votes": [1]}, schema=SCHEMA)
            floor = _floor_minute(_stamp(_MINUTE + 22, 5))
            assert floor == _MINUTE + 2
            applied = await backend.apply([ChangePage(ROWS, "results", row), _trim(backend, "results", floor)])
            assert applied.parts[record] == {str(_MINUTE + 1): False}
            after = await _files(store, record)
            assert after == {part: held for part, held in before.items() if part != str(_MINUTE + 1)}
            assert (await _version_rows(store, "results", SCHEMA)).num_rows == 1
            assert await _probe(store, record, _MINUTE + 1) == 0
            assert await _probe(store, record, _MINUTE + 2) == 1
            floor = _floor_minute(_stamp(_MINUTE + 25, 5))
            applied = await backend.apply([ChangePage(ROWS, "results", row), _trim(backend, "results", floor)])
            assert applied.parts[record] == {str(_MINUTE + at): False for at in (2, 3, 4)}
            assert sorted(await _files(store, record)) == [str(_MINUTE + at) for at in range(5, 23)]
            assert [await _probe(store, record, _MINUTE + at) for at in (4, 5)] == [0, 1]
        finally:
            await backend.close()

    async def test_a_change_without_a_trim_lets_no_bucket_go(self, store: SharedArrowStore) -> None:
        """Flips if an apply lets a record bucket go when its change carries no trim: the window moves only when the
        table applies a change, by the epoch it applied, never by a clock (owner's ruling, 2026-12-05)."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=("results",))
        try:
            record = backend.record_table("results")
            await backend.apply([ChangePage(ROWS, record, _one_a_minute(backend, [_MINUTE - 10_000, _MINUTE]))])
            before = await _files(store, record)
            row = pa.table({"state": ["VA"], "office_key": ["x"], "candidate_id": [1], "votes": [1]}, schema=SCHEMA)
            applied = await backend.apply([ChangePage(ROWS, "results", row)])
            assert record not in applied.parts
            assert await _files(store, record) == before
        finally:
            await backend.close()

    async def test_a_trim_of_a_table_that_is_no_record_is_refused(self, store: SharedArrowStore) -> None:
        """Flips if a trim page naming a table that is no record of recent deletes is applied: it would let a
        product table's scopes go."""
        backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=("results",))
        try:
            page = ChangePage(TRIM, "results", pa.table({"_3tears_bucket": pa.array([_MINUTE], pa.int64())}))
            with pytest.raises(ValueError, match="no record"):
                await backend.apply([page])
        finally:
            await backend.close()

    async def test_product_hooks_hear_nothing_of_a_trim(self, store: SharedArrowStore) -> None:
        """Flips if a change that lets record buckets go tells the product's hooks of the record table in any field
        (``reloaded`` and ``parts`` among them), or names one of its buckets among the scopes the change touched."""
        backend = await _backend(
            store,
            ("results", SCHEMA, BY_STATE),
            (
                copy_hooks.HEARD_TABLES,
                copy_hooks.HEARD_TABLES_SCHEMA,
                PartRule(copy_hooks.HEARD_TABLES, ("where", "name")),
            ),
            records=("results",),
            hooks=copy_hooks.HeardTables(),
            preload=(copy_hooks.__name__,),
        )
        try:
            record = backend.record_table("results")
            await backend.apply([ChangePage(ROWS, record, _one_a_minute(backend, [_MINUTE + 1, _MINUTE + 2]))])
            row = pa.table({"state": ["VA"], "office_key": ["x"], "candidate_id": [1], "votes": [1]}, schema=SCHEMA)
            applied = await backend.apply([ChangePage(ROWS, "results", row), _trim(backend, "results", _MINUTE + 2)])
            assert applied.parts[record] == {str(_MINUTE + 1): False}
            heard = (await _version_rows(store, copy_hooks.HEARD_TABLES, copy_hooks.HEARD_TABLES_SCHEMA)).to_pylist()
            assert heard, "the hooks heard nothing"
            assert not [row for row in heard if row["name"].startswith("__record__")], heard
            assert not [row for row in heard if row["where"] == "reloaded"], heard
            assert sorted(row["name"] for row in heard if row["where"] == "touched") == ["VA"]
        finally:
            await backend.close()

    async def test_a_trim_beside_a_million_rows_reads_and_writes_nothing(
        self, store: SharedArrowStore, million_items: pa.Table
    ) -> None:
        """Flips if letting five record buckets go beside a table of 1,000,000 rows in 51 parts reads or writes a
        row or a byte, or touches any part but the dropped buckets': every counter of the apply's work at zero."""
        backend = await _backend(store, ("items", _ITEMS, _ORDINARY), records=("items",))
        try:
            await backend.apply([ChangePage(ROWS, "items", million_items)], whole={"items"})
            record = backend.record_table("items")
            minutes = [_MINUTE + at for at in range(1, 9)]
            entries = pa.Table.from_arrays(
                [
                    pa.array(["P00"] * len(minutes), pa.string()),
                    pa.array(minutes, pa.int64()),
                    pa.array([2] * len(minutes), pa.int32()),
                ],
                schema=arrow_keys.prefix_table_schema([_ITEMS.field("scope"), _ITEMS.field("item")]),
            )
            stamps = pa.array([_stamp(minute, 1) for minute in minutes], pa.int64())
            page = backend.record_page("items", entries, stamps, pa.array([False] * len(minutes)))
            await backend.apply([ChangePage(ROWS, record, page)])
            items, kept = await _files(store, "items"), await _files(store, record)
            applied = await backend.apply([_trim(backend, "items", _MINUTE + 6)])
            assert applied.parts == {record: {str(_MINUTE + at): False for at in range(1, 6)}}
            counted = (
                applied.rows,
                applied.written_bytes,
                applied.located,
                applied.reordered,
                applied.reordered_rows,
                applied.superseded,
                applied.ordered,
                applied.matched,
                applied.stamped,
                applied.compared,
            )
            assert counted == (0,) * len(counted), counted
            assert await _files(store, "items") == items
            assert await _files(store, record) == {
                part: held for part, held in kept.items() if int(part) >= _MINUTE + 6
            }
        finally:
            await backend.close()


class TestARecordedKeyIsFoundInAnySpelling:
    """A table's instant and one-spelling text key columns are held in one spelling (``instants=``, ``canonical=``):
    a record entry is respelled so as it is written, and a pass's keys so as they probe the record and are matched
    against its entries (``copy_key_work._record_keys``, one rule), so a delete recorded under one spelling of a key
    reaches a later upsert of the same key spelled another way."""

    async def test_a_delete_recorded_in_one_spelling_floors_the_same_key_spelled_another_way(
        self, tmp_path: Path
    ) -> None:
        """Flips if a delete recorded for a key written ``07.50`` (a NUMERIC held as text) or ``...Z`` (an instant)
        is not found by the keyed probe for the same key spelled ``7.500`` or with another offset, or does not floor
        it at the delete's stamp: a later upsert of the key below that stamp would then come back."""
        cases: tuple[tuple[dict[str, Any], str, str], ...] = (
            ({"canonical": {"results": {"office_key": "numeric"}}}, "07.50", "7.500"),
            ({"instants": {"results": ("office_key",)}}, "2026-11-03T23:59:00Z", "2026-11-03T18:59:00-05:00"),
        )
        for at, (kept, written, asked) in enumerate(cases):
            store = SharedArrowStore(tmp_path / f"spelling-{at}", max_bytes=1 << 28)
            backend = await _backend(store, ("results", SCHEMA, BY_STATE), records=("results",), **kept)
            try:
                spec = backend.record_spec("results")
                assert spec is not None
                stamp = _stamp(_MINUTE, 7)
                page = backend.record_page(
                    "results", _cleared([("VA", written, 4, 3)]), pa.array([stamp], pa.int64()), pa.array([False])
                )
                await backend.apply([ChangePage(ROWS, spec.name, page)])
                current = store.current
                assert current is not None
                keys = pa.table({"state": ["VA", "VA"], "office_key": [asked, "other"], "candidate_id": ["4", "4"]})
                spelled = {**dict.fromkeys(spec.instants, "timestamptz"), **dict(spec.canonical)}
                entries = (
                    await asyncio.to_thread(
                        record_version_entries, store.root, current.name, spec.name, keys, spelled=spelled
                    )
                ).rows
                assert entries.num_rows == 1, (written, asked)
                # the floors the copy's merge seeds from those entries: the asked key's upsert a step below the
                # delete's stamp is turned away and one at it lands (its floor is the stamp); the other key's upsert at
                # the least int64 lands (no entry floors it)
                volume = tmp_path / f"volume-{at}"
                below = {asked: stamp - 1, "other": NO_FLOOR}
                landed_below = await asyncio.to_thread(_landed, volume, "below", spec.plain(), entries, below)
                assert landed_below == {"other"}, (written, asked)
                landed_at = await asyncio.to_thread(_landed, volume, "at", spec.plain(), entries, {asked: stamp})
                assert landed_at == {asked}, (written, asked)
            finally:
                await backend.close()


def _landed(volume: Path, write: str, record: Any, entries: pa.Table, upserts: dict[str, int]) -> set[str]:
    """one pass of the copy's merge job (``copy_key_work.merged_job``, the worker's) over the keys ``(VA, office_key,
    4)`` of ``upserts``, handed the table's record (plain) and the record's entries read for the keys as the follower
    hands them: the copy holding none of the keys, one file upserting each at its stamp. The office keys whose row
    lands. A delta file written and read and the worker's job run in this process, so the async test runs it on a
    thread (:func:`_in_version`' why)."""
    offices = sorted(upserts)
    keys = pa.table({"state": ["VA"] * len(offices), "office_key": offices, "candidate_id": ["4"] * len(offices)})
    types = {**dict(zip(SCHEMA.names, SCHEMA.types, strict=True)), EPOCH_COLUMN: pa.int64()}
    delta = TableDelta(name="results", types=types, key=_KEY)
    delta.rows(
        [
            {"state": "VA", "office_key": office, "candidate_id": 4, "votes": 1, EPOCH_COLUMN: epoch}
            for office, epoch in sorted(upserts.items())
        ],
        list(types),
    )
    name = write_delta_file(volume, delta, write)
    pairs = pa.table({"__epoch": ["a:1"] * keys.num_rows, "__at": pa.array(range(keys.num_rows), pa.int64())})
    wait, rows, *_ = merged_answer(
        as_the_pool(
            merged_job,
            "results",
            _KEY,
            frozenset(),
            ipc_bytes(keys),
            ipc_bytes(pa.schema(list(types.items())).empty_table()),
            as_the_pool(epoch_plan_job, ipc_bytes(pairs), keys.num_rows),
            (("a:1", name),),
            (),
            str(volume),
            b"",
            record,
            ipc_bytes(entries),
        )
    )
    assert wait is None, wait
    return set(rows.column("office_key").to_pylist())


def test_the_copy_stamp_column_is_the_row_epoch_column() -> None:
    """Flips if the copy's public stamp name drifts from the column the copy holds the row epoch in: a consumer that
    leaves ``COPY_STAMP_COLUMN`` out of what readers see would then ship the stamp to them."""
    assert COPY_STAMP_COLUMN == EPOCH_COLUMN


#: what reads or writes a copy's files, or runs a worker's file job, in this process: wider than the version readers
#: every copy test is held to (``loop_reads.VERSION_READERS``), as this module also reads part files whole, publishes
#: versions of its own and runs a merge job in the test's process
_FILE_WORK = VERSION_READERS | {"open_file", "memory_map", "read_bytes", "publish", "write_delta_file", "as_the_pool"}


def test_no_async_function_here_does_file_work_on_its_loop() -> None:
    """Flips if an async test or helper of this module reads or writes the copy's files on its loop (:data:`_FILE_WORK`,
    or a sync helper over one) rather than through :func:`_in_version` and the async helpers beside it."""
    assert loop_reads(ast.parse(Path(__file__).read_text(encoding="utf-8")), _FILE_WORK) == {}
