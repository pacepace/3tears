"""Which scopes of a copy table hold rows at a version (:meth:`SharedCopyBackend.held_scopes`), answered from the part
names the store holds in memory: no row read, no file read.

The contracts.

- **Exact both ways.** A scope is answered exactly when the version holds at least one row of it: the copy drops every
  part a change leaves no row (an upsert, a delete of a scope's last row, a let-go, a whole change or a clear, a
  per-scope reload, a state-at-a-time landing), so the parts it names are the scopes with rows. Checked against a whole
  read of the version (allowed in a test alone), case by case and over random sequences of changes.
- **Names are the scope epochs' names**: the declared prefix and the value (``state:VA``), a scope's tiers one scope.
- **"Cannot say" is its own answer**, never an empty set: a table held as one part or written whole, packed, or with
  any part of many scopes answers :class:`~threetears.core.collections.copy_parts.ScopesUnknown`.
- **Refused, never empty**, for a version the store holds no manifest of
  (:class:`~threetears.core.shared_arrow.PartNamesUnknownError`) or a table the copy does not declare.
- **Its work is the asked tables' parts.** It opens, maps, stats or lists no file and reads no manifest from disk; at
  night size (51 scopes in tiers, ~9,600 files a version) its per-part work is the asked table's parts, the same at a
  tenth of the other files.

Why (owner's ruling 2026-12-13): a report set's states come from the copy, with no new table or loader-written record.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import sys
import threading
from collections.abc import AsyncIterator, Iterator, Sequence
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core import arrow_keys
from threetears.core.cache.duckdb import StagedChange
from threetears.core.collections import copy_parts, volume_fulls
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import DeclaredTable, PartDeclaration, ScopesUnknown, tier_part
from threetears.core.collections.copy_stages import SharedCopyStages
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.collections.shared_copy import (
    KEYS,
    ROWS,
    ChangePage,
    Reloaded,
    ReloadScope,
    SharedCopyBackend,
    StagedReload,
)
from threetears.core.collections.volume_fulls import FullTable, VolumeFulls, publish_full_manifest, write_full_part
from threetears.core.shared_arrow import Parts, PartNamesUnknownError, SharedArrowPool, SharedArrowStore, read_version

_STATES: Final = ("AZ", "GA", "NC", "PA", "VA", "WY")
_PREFIX: Final = "state:"

_KEY: Final = ("state", "office_key", "candidate_id")
_RUN_KEY: Final = ("state", "run_id", "candidate_id")
SCHEMA: Final = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("office_key", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
RUN_SCHEMA: Final = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
TOTALS_SCHEMA: Final = pa.schema([pa.field("state", pa.string()), pa.field("votes", pa.int64())])

#: the copy's tables as a product declares them: a table a part a state, a per-run table in tiers from its first byte,
#: and a table that declares no scope (one part)
DECLARED: Final = PartDeclaration(
    tables=(
        DeclaredTable("results", _KEY, scope=("state", _PREFIX)),
        DeclaredTable("runs", _RUN_KEY, scope=("state", _PREFIX)),
        DeclaredTable("totals", ("state",)),
    ),
    runs={"runs": "run_id"},
    floor=1,
)
SCHEMAS: Final = {"results": SCHEMA, "runs": RUN_SCHEMA, "totals": TOTALS_SCHEMA}


def _rows(rng: np.random.Generator, count: int, states: Sequence[str], *, races: int = 6) -> pa.Table:
    """``results`` rows over ``states``, a key at most once (its last kept)."""
    rows = pa.table(
        {
            "state": pa.array(rng.choice(list(states), count), pa.string()),
            "office_key": pc.cast(pa.array(rng.integers(0, races, count)), pa.string()),
            "candidate_id": pa.array(rng.integers(0, 4, count), pa.int64()),
            "votes": pa.array(rng.integers(0, 1_000, count), pa.int64()),
        },
        schema=SCHEMA,
    )
    return rows.take(pa.array(arrow_keys.last_rows(rows, _KEY)))


def _run_rows(rng: np.random.Generator, count: int, states: Sequence[str], run: int) -> pa.Table:
    """``runs`` rows of one run over ``states``, a key at most once."""
    rows = pa.table(
        {
            "state": pa.array(rng.choice(list(states), count), pa.string()),
            "run_id": pa.array(np.full(count, run), pa.int64()),
            "candidate_id": pa.array(rng.integers(0, 6, count), pa.int64()),
            "votes": pa.array(rng.integers(0, 1_000, count), pa.int64()),
        },
        schema=RUN_SCHEMA,
    )
    return rows.take(pa.array(arrow_keys.last_rows(rows, _RUN_KEY)))


def _of(rows: pa.Table, *states: str) -> pa.Table:
    return rows.filter(pc.is_in(rows["state"], value_set=pa.array(list(states), pa.string())))


def _read(store: SharedArrowStore, version: str, table: str) -> pa.Table:
    """a table's every row in ``version``: a whole read, allowed in a test alone."""
    with read_version(store.root, version) as mapped:
        rows = mapped.tables[table]
        return pa.table({name: rows[name].combine_chunks() for name in rows.column_names})


def _read_scopes(store: SharedArrowStore, version: str, table: str) -> frozenset[str]:
    """the scopes ``version`` holds rows of, read from every row (the answer :meth:`held_scopes` must equal)."""
    rows = _read(store, version, table)
    return frozenset(f"{_PREFIX}{value}" for value in pc.unique(rows["state"]).to_pylist())


def _scopes(*states: str) -> frozenset[str]:
    return frozenset(f"{_PREFIX}{state}" for state in states)


def _now(store: SharedArrowStore) -> str:
    current = store.current
    assert current is not None
    return current.name


def _agrees(backend: SharedCopyBackend, tables: Sequence[str] = ("results",)) -> dict[str, Any]:
    """the answer for the current version, checked equal to a whole read's scopes for each of ``tables``."""
    version = _now(backend.store)
    found = backend.held_scopes(version, tables)
    for table in tables:
        assert found[table] == _read_scopes(backend.store, version, table), (table, version)
    return found


def _scopes_let_go(backend: SharedCopyBackend, table: str, values: Sequence[str]) -> StagedReload:
    """a per-scope reload of ``values`` staging no part: its publish takes their parts out of the version whole."""
    scope = ReloadScope("state", frozenset(values))
    let_go = Reloaded(table=table, parts=(), located=(), scope=scope, rule=backend.rules[table])
    return StagedReload(reloads=(let_go,), rows=0, written_bytes=0, worker=0, segment=None)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


async def _backend(store: SharedArrowStore, **kwargs: Any) -> SharedCopyBackend:
    kwargs.setdefault("pack_below", 0)
    kwargs.setdefault("merges", copy_hooks.MergesNone())
    kwargs.setdefault("preload", (copy_hooks.__name__,))
    return SharedCopyBackend(store, SCHEMAS, DECLARED.rules({"runs": 1}), declared=DECLARED, **kwargs)


@pytest.fixture
async def backend(store: SharedArrowStore) -> AsyncIterator[SharedCopyBackend]:
    made = await _backend(store)
    yield made
    await made.close()


class TestExactAfterEachKindOfChange:
    async def test_first_rows_name_their_scopes_with_the_declared_prefix(self, backend: SharedCopyBackend) -> None:
        """Flips if a scope with rows is missed, one without is named, or the names are not prefix plus value."""
        rng = np.random.default_rng(1)
        await backend.apply([ChangePage(ROWS, "results", _rows(rng, 200, ("AZ", "GA", "NC")))])
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("AZ", "GA", "NC")

    async def test_an_upsert_adds_a_new_scope_and_keeps_the_rest(self, backend: SharedCopyBackend) -> None:
        """Flips if an upsert into a new scope is missed, or one into held rows changes the answer."""
        rng = np.random.default_rng(2)
        rows = _rows(rng, 200, ("AZ", "GA"))
        await backend.apply([ChangePage(ROWS, "results", rows)])
        changed = rows.slice(0, 5).set_column(3, "votes", pa.array([9] * 5, pa.int64()))
        await backend.apply([ChangePage(ROWS, "results", changed)])
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("AZ", "GA")
        await backend.apply([ChangePage(ROWS, "results", _rows(rng, 20, ("VA",)))])
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("AZ", "GA", "VA")

    async def test_a_delete_of_a_scopes_last_row_takes_the_scope_out(self, backend: SharedCopyBackend) -> None:
        """Flips if a scope whose every row was deleted is still answered (its emptied part left in the version)."""
        rng = np.random.default_rng(3)
        rows = _rows(rng, 300, ("AZ", "GA", "NC"))
        await backend.apply([ChangePage(ROWS, "results", rows)])
        await backend.apply([ChangePage(KEYS, "results", _of(rows, "GA").select(list(_KEY)))])
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("AZ", "NC")

    async def test_a_delete_leaving_rows_keeps_the_scope(self, backend: SharedCopyBackend) -> None:
        """Flips if a scope that still holds a row after a delete is dropped from the answer."""
        rng = np.random.default_rng(4)
        rows = _rows(rng, 300, ("AZ", "GA"))
        await backend.apply([ChangePage(ROWS, "results", rows)])
        ga = _of(rows, "GA")
        await backend.apply([ChangePage(KEYS, "results", ga.slice(1).select(list(_KEY)))])
        assert (await asyncio.to_thread(_read, backend.store, _now(backend.store), "results")).num_rows == _of(
            rows, "AZ"
        ).num_rows + 1
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("AZ", "GA")

    async def test_a_let_go_emptying_a_part_takes_its_scope_out(self, store: SharedArrowStore) -> None:
        """Flips if a scope whose every row a let-go took is still answered; a let-go leaving rows keeps it."""
        made = await _backend(store, hooks=copy_hooks.LetsGoWith("results", ("state",), (("WY",),), when="runs"))
        try:
            rng = np.random.default_rng(5)
            await made.apply([ChangePage(ROWS, "results", _rows(rng, 300, ("AZ", "WY")))])
            assert (await asyncio.to_thread(_agrees, made))["results"] == _scopes("AZ", "WY")
            # a change carrying runs' rows lets every WY row of results go
            await made.apply([ChangePage(ROWS, "runs", _run_rows(rng, 30, ("AZ",), 1))])
            assert await asyncio.to_thread(_agrees, made, ("results", "runs")) == {
                "results": _scopes("AZ"),
                "runs": _scopes("AZ"),
            }
        finally:
            await made.close()

    async def test_a_let_go_of_some_rows_keeps_the_scope(self, store: SharedArrowStore) -> None:
        """Flips if a let-go that leaves a scope rows takes it out of the answer."""
        made = await _backend(store, hooks=copy_hooks.LetsGoWith("results", ("office_key",), (("0",),), when="runs"))
        try:
            rng = np.random.default_rng(6)
            rows = _rows(rng, 300, ("AZ", "GA"))
            await made.apply([ChangePage(ROWS, "results", rows)])
            await made.apply([ChangePage(ROWS, "runs", _run_rows(rng, 30, ("AZ",), 1))])
            held = await asyncio.to_thread(_read, made.store, _now(made.store), "results")
            assert held.num_rows < rows.num_rows
            assert (await asyncio.to_thread(_agrees, made))["results"] == _scopes("AZ", "GA")
        finally:
            await made.close()

    async def test_a_whole_change_names_its_own_scopes_and_a_clear_names_none(self, backend: SharedCopyBackend) -> None:
        """Flips if a whole change leaves a scope it no longer holds, or a clear answers anything but the empty set
        (a clear is known empty, not "cannot say")."""
        rng = np.random.default_rng(7)
        await backend.apply([ChangePage(ROWS, "results", _rows(rng, 300, ("AZ", "GA", "NC")))])
        await backend.apply([ChangePage(ROWS, "results", _rows(rng, 100, ("NC", "VA")))], whole={"results"})
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("NC", "VA")
        await backend.apply([ChangePage(ROWS, "results", SCHEMA.empty_table())], whole={"results"})
        assert (await asyncio.to_thread(_agrees, backend))["results"] == frozenset()

    async def test_a_per_scope_reload_replaces_its_scopes_alone(self, backend: SharedCopyBackend) -> None:
        """Flips if a per-scope reload's scope left empty is still answered, or one it brings rows to is missed."""
        rng = np.random.default_rng(8)
        await backend.apply([ChangePage(ROWS, "results", _rows(rng, 300, ("AZ", "GA", "NC")))])
        # a scope let go whole: a per-scope reload staging no part
        await backend.publish_reload(_scopes_let_go(backend, "results", ["GA"]))
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("AZ", "NC")
        # a per-scope reload staged in a worker: NC reloaded empty, VA reloaded with rows
        pool = SharedArrowPool(backend.store, workers=1, private_bytes=1 << 28, name="held-scopes-reload")
        try:
            staged = await backend.reload_run(
                pool,
                [ChangePage(ROWS, "results", _rows(rng, 40, ("VA",)))],
                tables={"results"},
                scopes={"results": ReloadScope("state", frozenset({"NC", "VA"}))},
            )
            try:
                await backend.publish_reload(staged)
            finally:
                await staged.close()
        finally:
            await pool.close()
        assert (await asyncio.to_thread(_agrees, backend))["results"] == _scopes("AZ", "VA")

    async def test_tiers_of_one_scope_are_one_scope(self, backend: SharedCopyBackend) -> None:
        """Flips if a per-run table's tiers are answered as parts rather than their one scope, or a scope's last run
        deleted leaves it answered."""
        rng = np.random.default_rng(9)
        runs = [_run_rows(rng, 60, ("AZ", "GA"), run) for run in (1, 2, 3)]
        for rows in runs:
            await backend.apply([ChangePage(ROWS, "runs", rows)])
        names = backend.store.part_names(_now(backend.store), ["runs"])["runs"].parts
        assert len(names) > 2, names  # several tiers a scope
        assert (await asyncio.to_thread(_agrees, backend, ("runs",)))["runs"] == _scopes("AZ", "GA")
        ga = pa.concat_tables([_of(rows, "GA") for rows in runs]).select(list(_RUN_KEY))
        await backend.apply([ChangePage(KEYS, "runs", ga)])
        assert (await asyncio.to_thread(_agrees, backend, ("runs",)))["runs"] == _scopes("AZ")


class TestCannotSayIsItsOwnAnswer:
    async def test_a_table_declaring_no_scope_cannot_say(self, backend: SharedCopyBackend) -> None:
        """Flips if a table held as one part answers a set (empty or not) of scopes."""
        rows = pa.table({"state": ["AZ", "GA"], "votes": [1, 2]}, schema=TOTALS_SCHEMA)
        await backend.apply([ChangePage(ROWS, "totals", rows)])
        found = backend.held_scopes(_now(backend.store), ["totals", "results"])
        unknown = found["totals"]
        assert isinstance(unknown, ScopesUnknown)
        assert unknown.table == "totals"
        assert found["results"] == frozenset()

    async def test_a_split_table_held_in_one_part_or_written_whole_cannot_say(self, store: SharedArrowStore) -> None:
        """Flips if a split table's part of many scopes (held as one part: :data:`copy_parts.WHOLE_PART`) or a table
        written whole answers a set."""
        store.publish(
            "v1",
            {
                "results": Parts(
                    schema=SCHEMA, parts={copy_parts.WHOLE_PART: _rows(np.random.default_rng(1), 9, _STATES)}
                ),
                "runs": RUN_SCHEMA.empty_table(),
                "totals": TOTALS_SCHEMA.empty_table(),
            },
        )
        made = await _backend(store)
        try:
            found = made.held_scopes("v1", ["results", "runs"])
            assert isinstance(found["results"], ScopesUnknown)
            assert isinstance(found["runs"], ScopesUnknown)
        finally:
            await made.close()

    async def test_a_packed_table_cannot_say(self, store: SharedArrowStore) -> None:
        """Flips if a table whose small scopes share a pack answers a set: a pack holds many scopes."""
        made = await _backend(store, pack_below=1 << 20)
        try:
            await made.apply([ChangePage(ROWS, "results", _rows(np.random.default_rng(10), 200, ("AZ", "GA", "NC")))])
            names = made.store.part_names(_now(made.store), ["results"])["results"].parts
            assert any(copy_parts.is_pack(name) for name in names), names
            found = made.held_scopes(_now(made.store), ["results"])["results"]
            assert isinstance(found, ScopesUnknown)
        finally:
            await made.close()


class TestRefusedNeverEmpty:
    async def test_a_version_the_store_holds_no_manifest_of_is_refused(self, backend: SharedCopyBackend) -> None:
        """Flips if a version the store cannot see answers (an empty set would say no scope holds rows)."""
        await backend.apply([ChangePage(ROWS, "results", _rows(np.random.default_rng(11), 50, ("AZ",)))])
        with pytest.raises(PartNamesUnknownError):
            backend.held_scopes("c-999", ["results"])

    async def test_a_table_the_copy_does_not_declare_is_refused(self, backend: SharedCopyBackend) -> None:
        """Flips if a table with no declared scope prefix (unknown to the copy) answers anything."""
        await backend.apply([ChangePage(ROWS, "results", _rows(np.random.default_rng(12), 50, ("AZ",)))])
        with pytest.raises(ValueError, match="nope"):
            backend.held_scopes(_now(backend.store), ["results", "nope"])

    async def test_a_backend_with_no_declaration_is_refused(self, store: SharedArrowStore) -> None:
        """Flips if a backend that knows no table's scope prefix answers names it cannot form."""
        made = SharedCopyBackend(store, SCHEMAS, DECLARED.rules({"runs": 1}), pack_below=0)
        try:
            await made.apply([ChangePage(ROWS, "results", _rows(np.random.default_rng(13), 50, ("AZ",)))])
            with pytest.raises(ValueError, match="declared"):
                made.held_scopes(_now(store), ["results"])
        finally:
            await made.close()


#: the landing test's table, followed from a volume's fulls
_LANDED: Final = "votes"
_LANDED_KEY: Final = ("state", "geo_id")
_LANDED_SCHEMA: Final = pa.schema([("state", pa.string()), ("geo_id", pa.int64()), ("votes", pa.int64())])
_FOLLOWED: Final = FollowedTable(
    name=_LANDED,
    key=_LANDED_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ),
    scope=("state", _PREFIX),
    delta_files=True,
)


def _full(root: Path, states: Sequence[str], term: int) -> volume_fulls.FullManifest:
    """a full of ``states``, a part file each (written as a copy's store holds the state's part)."""
    parts = tuple(
        write_full_part(
            root,
            _LANDED,
            f"{_PREFIX}{state}",
            pa.table({"state": [state] * 40, "geo_id": list(range(40)), "votes": [term] * 40}, schema=_LANDED_SCHEMA),
            f"inc:{term}",
            key=_LANDED_KEY,
            scope_column="state",
        )
        for state in states
    )
    return publish_full_manifest(root, term=term, tables={_LANDED: FullTable(version=f"inc:{term}", parts=parts)})


async def test_a_state_at_a_time_landing_is_exact_at_every_version_it_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if any version a landing publishes (a state's part file at a time, then the finish dropping the states the
    new full lacks) answers a scope it holds no row of or misses one it does; parts adopted from the full as they are
    included."""
    volume = tmp_path / "volume"
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    backend = SharedCopyBackend(
        store,
        {_LANDED: _LANDED_SCHEMA},
        PartDeclaration((_FOLLOWED,)).rules(),
        declared=PartDeclaration((_FOLLOWED,)),
        merges=copy_hooks.MergesNone(),
        preload=(copy_hooks.__name__,),
    )
    copy = SharedCopyStages(backend)
    seen: list[tuple[str, Any, frozenset[str]]] = []
    publish = store.publish

    def watched(version: str, tables: Any, *, base: str | None = None) -> Any:
        made = publish(version, tables, base=base)
        # on the publishing thread, the version just made current and not yet superseded
        seen.append((version, backend.held_scopes(version, [_LANDED])[_LANDED], _read_scopes(store, version, _LANDED)))
        return made

    try:
        await copy.start()

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        first = await asyncio.to_thread(_full, volume, ("AZ", "GA", "NC", "PA"), 1)
        assert not isinstance(
            await VolumeFulls(volume, [_FOLLOWED]).stage(copy, manifest=first, apply_each=apply_each),
            volume_fulls.FullAbsent,
        )
        assert backend.held_scopes(_now(store), [_LANDED])[_LANDED] == _scopes("AZ", "GA", "NC", "PA")
        monkeypatch.setattr(store, "publish", watched)
        # the second full drops GA and PA and brings VA: landed a part file at a time on the running copy
        second = await asyncio.to_thread(_full, volume, ("AZ", "NC", "VA"), 2)
        assert not isinstance(
            await VolumeFulls(volume, [_FOLLOWED]).stage(
                copy, manifest=second, apply_each=apply_each, whole_kind="recovery"
            ),
            volume_fulls.FullAbsent,
        )
    finally:
        await copy.close()
    assert len(seen) > 2, seen  # landed a state at a time, then finished
    for version, answered, read in seen:
        assert answered == read, version
    assert seen[-1][1] == _scopes("AZ", "NC", "VA")


def _changes(rng: np.random.Generator, backend: SharedCopyBackend) -> list[tuple[str, Any]]:
    """one random step: an upsert, a delete (some or all of a scope's rows), a whole change or a clear, a scope let go
    by a per-scope reload, or a run's rows (which lets every WY row of results go: :class:`copy_hooks.LetsGoWith`)."""
    kind = int(rng.integers(0, 6))
    states = list(rng.choice(_STATES, int(rng.integers(1, 4)), replace=False))
    version = _now(backend.store)
    if kind == 0:
        return [("apply", ([ChangePage(ROWS, "results", _rows(rng, int(rng.integers(1, 60)), states))], ()))]
    if kind == 1:
        held = _read(backend.store, version, "results")
        some = _of(held, *states)
        take = some if rng.random() < 0.5 else some.slice(0, int(rng.integers(0, some.num_rows + 1)))
        return [("apply", ([ChangePage(KEYS, "results", take.select(list(_KEY)))], ()))]
    if kind == 2:
        rows = _rows(rng, int(rng.integers(0, 40)), states) if rng.random() < 0.7 else SCHEMA.empty_table()
        return [("apply", ([ChangePage(ROWS, "results", rows)], ("results",)))]
    if kind == 3:
        return [("let_go", states)]
    if kind == 4:
        run = int(rng.integers(1, 6))
        return [("apply", ([ChangePage(ROWS, "runs", _run_rows(rng, int(rng.integers(1, 40)), states, run))], ()))]
    held = _read(backend.store, version, "runs")
    some = _of(held, *states)
    return [("apply", ([ChangePage(KEYS, "runs", some.select(list(_RUN_KEY)))], ()))]


@pytest.mark.parametrize("seed", [21, 22, 23, 24])
async def test_over_random_changes_the_answer_is_a_whole_reads_scopes(store: SharedArrowStore, seed: int) -> None:
    """Flips if, after any step of a random sequence of upserts, deletes, whole changes, clears, per-scope let-gos,
    hook let-gos and per-run tiers, the answer differs from the distinct scopes a whole read of the version finds."""
    made = await _backend(store, hooks=copy_hooks.LetsGoWith("results", ("state",), (("WY",),), when="runs"))
    try:
        rng = np.random.default_rng(seed)
        await made.apply([ChangePage(ROWS, "results", _rows(rng, 50, _STATES))])
        for _ in range(24):
            for step, given in await asyncio.to_thread(_changes, rng, made):
                if step == "apply":
                    pages, whole = given
                    await made.apply(pages, whole=whole)
                else:
                    await made.publish_reload(_scopes_let_go(made, "results", given))
            await asyncio.to_thread(_agrees, made, ("results", "runs"))
    finally:
        await made.close()


#: night size (reports' change-cost night, 2026-11-28: 49-51 states, ~9,600 files a version): the asked table's scopes
#: and tiers a scope, and the files of the tables not asked at the large size and at a tenth of it
_NIGHT_SCOPES: Final = 51
_NIGHT_TIERS: Final = 4
_OTHER_FILES: Final = {"small": 940, "large": 9_400}
_OTHER_TABLES: Final = 20

_FS_EVENTS: Final = frozenset({"open", "os.listdir", "os.scandir"})
#: the open count and the thread whose calls it counts (the one asking): the store's own sweep thread is not asked
_COUNTING: list[tuple[collections.Counter[str], int]] = []
_HOOKED: list[bool] = []


def _audited(event: str, _args: tuple[Any, ...]) -> None:
    if _COUNTING and event in _FS_EVENTS and _COUNTING[-1][1] == threading.get_ident():
        _COUNTING[-1][0][event] += 1


@contextlib.contextmanager
def _file_work(monkeypatch: pytest.MonkeyPatch) -> Iterator[collections.Counter[str]]:
    """count the file work done in the block: every open and listing (an audit hook), ``os.stat``, Arrow memory map
    and read of a version's manifest file (an open, as any)."""
    if not _HOOKED:
        # an audit hook stays for the process; it counts only while a count is open
        sys.addaudithook(_audited)
        _HOOKED.append(True)
    counter: collections.Counter[str] = collections.Counter()
    asking = threading.get_ident()

    def counting(real: Any, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if threading.get_ident() == asking:
                counter[name] += 1
            return real(*args, **kwargs)

        return call

    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", counting(os.stat, "os.stat"))
        patched.setattr(pa, "memory_map", counting(pa.memory_map, "pa.memory_map"))
        _COUNTING.append((counter, asking))
        try:
            yield counter
        finally:
            _COUNTING.pop()


def _night(root: Path, other_files: int) -> SharedArrowStore:
    """a store holding one version at night shape: ``results`` a part a scope and ``_NIGHT_TIERS`` tiers each (named
    as the copy names them), beside ``other_files`` files of other tables."""
    made = SharedArrowStore(root, max_bytes=4 << 30)
    one = pa.table({"state": ["X"], "office_key": ["0"], "candidate_id": [0], "votes": [0]}, schema=SCHEMA)
    tiers = {
        tier_part(f"S{scope:02d}", 0, tier, tier): one for scope in range(_NIGHT_SCOPES) for tier in range(_NIGHT_TIERS)
    }
    tables: dict[str, Any] = {
        "results": Parts(schema=SCHEMA, parts=tiers),
        "runs": RUN_SCHEMA.empty_table(),
        "totals": TOTALS_SCHEMA.empty_table(),
    }
    each = other_files // _OTHER_TABLES
    for table in range(_OTHER_TABLES):
        tables[f"other{table:02d}"] = Parts(schema=SCHEMA, parts={f"p{part:04d}": one for part in range(each)})
    made.publish("v1", tables)
    # the sweep a publish leaves on the store's own thread run to its end, so nothing of it runs beside what is counted
    made.settle()
    return made


async def test_its_work_is_the_asked_tables_parts_and_it_reads_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the answer opens, maps, stats or lists a file or reads a manifest from disk, or if its per-part work
    grows with the tables not asked: at night size and at a tenth of the other files it maps exactly the asked
    table's parts to their scopes."""
    mapped: list[str] = []
    real = copy_parts.part_scope

    def counting(part: str) -> str | None:
        mapped.append(part)
        return real(part)

    monkeypatch.setattr(copy_parts, "part_scope", counting)
    for size, other in _OTHER_FILES.items():
        night = await asyncio.to_thread(_night, tmp_path / size, other)
        made = await _backend(night)
        try:
            mapped.clear()
            with _file_work(monkeypatch) as work:
                found = made.held_scopes("v1", ["results"])["results"]
            assert sum(work.values()) == 0, f"{size}: {dict(work)}"
            assert found == frozenset(f"{_PREFIX}S{scope:02d}" for scope in range(_NIGHT_SCOPES))
            assert len(mapped) == _NIGHT_SCOPES * _NIGHT_TIERS, size
        finally:
            await made.close()
