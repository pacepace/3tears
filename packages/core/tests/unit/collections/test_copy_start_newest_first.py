"""A copy that starts from the volume loads each per-run table newest first and works back, in segments bounded by
size: never the whole table at once.

Why (reports pod restart, a prod P1, 2026-12-01/02): a start loaded every table of the full whole before it served
(lsf_projections 9,040,089 rows). The owner's design (Pace): load the newest first and work back, never a full load,
in segments by size rather than by state; serving early is fine provided no state's data is partial; stale is OK,
missing is a P0.

The world: two per-run tables (``FollowedTable.runs``) and one with no run column, three states, a part a state on the
volume. A run's number does not order runs by time (its ``data_time`` does). ``lsf``: two offices' runs a state, office
A's over geos 0-99, office B's over geos 100-159; the oldest of office B's runs also holds geos 160-169, which no other
run does, so that old run holds those keys' newest rows. ``feed``: every run over the same 40 items. ``places``: no run
column, loaded whole in the first step. Nothing is committed after the full, and nothing is read from L3.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prometheus_client import REGISTRY

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

import numpy as np  # noqa: E402

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from threetears.core.collections import volume_fulls  # noqa: E402
from threetears.core.collections.delta_fold import FoldedTable, fold_round  # noqa: E402
from threetears.core.collections.delta_recreate import DeltaRecreateRequester, DeltaRecreator  # noqa: E402
from threetears.nats.forward import ForwardedHandlerError  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS, as_the_pool  # noqa: E402
from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.generation import HeldMarks  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    current_full_manifest,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import read_version  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_SCOPE = ("state", "state:")
_LSF = FollowedTable(
    name="lsf",
    key=("state", "run_id", "geo_id"),
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="run_id", column_type=BIGINT_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="data_time", column_type=DATETIMETZ_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ),
    scope=_SCOPE,
    delta_files=True,
    runs=("run_id", "data_time"),
)
_FEED = FollowedTable(
    name="feed",
    key=("state", "run_id", "item"),
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="run_id", column_type=BIGINT_TYPE),
        Column(name="item", column_type=BIGINT_TYPE),
        Column(name="data_time", column_type=DATETIMETZ_TYPE),
        Column(name="note", column_type=BIGINT_TYPE),
    ),
    scope=_SCOPE,
    delta_files=True,
    runs=("run_id", "data_time"),
)
_PLACES = FollowedTable(
    name="places",
    key=("state", "geo_id"),
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="name", column_type=BIGINT_TYPE),
    ),
    scope=_SCOPE,
    delta_files=True,
)
_TABLES = (_LSF, _FEED, _PLACES)
_PER_RUN = (_LSF, _FEED)

_STATES = ("S0", "S1", "S2")
_RUNS = 8
#: each run's minute by its place: a run's number never orders it by time
_MINUTES = (50, 10, 70, 80, 20, 30, 40, 60)
#: a step's bound, scaled down with the world: the start reads the module's value
_BOUND = 150


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    monkeypatch.setattr(copy_follower, "START_SEGMENT_ROWS", _BOUND)
    yield tmp_path


def _minute(state: int, run: int) -> int:
    """a run's minute: each state's runs in another order by number."""
    return _MINUTES[(run + state) % _RUNS]


def _at(minute: int) -> str:
    return f"2026-11-03T{20 + minute // 60:02d}:{minute % 60:02d}:00.000000+00:00"


def _schema(table: FollowedTable) -> Any:
    return pa.schema(list(rail_arrow_types(table.columns).items()))


def _lsf_rows(state: int) -> Any:
    """a state's runs of ``lsf``: odd runs office A (geos 0-99), even runs office B (geos 100-159), and office B's
    oldest run also geos 160-169."""
    b_runs = [run for run in range(1, _RUNS + 1) if run % 2 == 0]
    oldest_b = min(b_runs, key=lambda run: _minute(state, run))
    pieces = []
    for run in range(1, _RUNS + 1):
        geos = np.arange(0, 100) if run % 2 else np.arange(100, 160)
        if run == oldest_b:
            geos = np.concatenate([geos, np.arange(160, 170)])
        pieces.append(
            pa.table(
                {
                    "state": pa.array(np.full(len(geos), _STATES[state])),
                    "run_id": pa.array(np.full(len(geos), run, dtype=np.int64)),
                    "geo_id": pa.array(geos.astype(np.int64)),
                    "data_time": pa.array([_at(_minute(state, run))] * len(geos)),
                    "votes": pa.array(geos.astype(np.int64) + run * 1_000),
                }
            ).cast(_schema(_LSF))
        )
    return pa.concat_tables(pieces)


def _feed_rows(state: int) -> Any:
    pieces = []
    for run in range(1, _RUNS + 1):
        items = np.arange(40, dtype=np.int64)
        pieces.append(
            pa.table(
                {
                    "state": pa.array(np.full(40, _STATES[state])),
                    "run_id": pa.array(np.full(40, run, dtype=np.int64)),
                    "item": pa.array(items),
                    "data_time": pa.array([_at(_minute(state, run))] * 40),
                    "note": pa.array(items + run),
                }
            ).cast(_schema(_FEED))
        )
    return pa.concat_tables(pieces)


def _places_rows(state: int) -> Any:
    geos = np.arange(170, dtype=np.int64)
    return pa.table(
        {"state": pa.array(np.full(170, _STATES[state])), "geo_id": pa.array(geos), "name": pa.array(geos * 7)}
    ).cast(_schema(_PLACES))


_ROWS = {"lsf": _lsf_rows, "feed": _feed_rows, "places": _places_rows}


def _truth(table: str) -> Any:
    return pa.concat_tables([_ROWS[table](state) for state in range(len(_STATES))])


def _newest_runs(table: FollowedTable) -> set[tuple[str, int]]:
    """each (state, run) holding some key's newest row, by its time: what the first step must hold whole."""
    rows = _truth(table.name)
    rest = [column for column in table.key if column != "run_id"]
    newest = rows.group_by(rest).aggregate([("data_time", "max")])
    joined = rows.join(newest, rest)
    held = joined.filter(pc.equal(joined["data_time"], joined["data_time_max"]))
    return set(zip(held["state"].to_pylist(), held["run_id"].to_pylist(), strict=True))


class _L3:
    """L3, never read: every statement counted."""

    def __init__(self) -> None:
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return []


class _Log:
    """the tables' write generation: nothing committed after the full."""

    async def current(self, table: str) -> str:
        return "inc:1"

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(None for _ in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    def __init__(self) -> None:
        self.epochs = {f"state:{state}": 1 for state in _STATES}

    async def settled(self) -> Any:
        return SimpleNamespace(version=1, epochs=dict(self.epochs), pending=frozenset())


def _full(volume: Path) -> None:
    """the writer's full: a part a state of each table, every part at inc:1. Blocking: the test's setup."""
    tables = {}
    for table in _TABLES:
        parts = tuple(
            write_full_part(
                volume, table.name, f"state:{_STATES[state]}", _ROWS[table.name](state), "inc:1", key=table.key
            )
            for state in range(len(_STATES))
        )
        tables[table.name] = FullTable(version="inc:1", parts=parts)
    publish_full_manifest(volume, term=1, tables=tables)


class _Steps(logging.Handler):
    """the rows each step of the start staged (a segment's line's ``segment_rows``)."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[tuple[str, int]] = []

    def emit(self, record: logging.LogRecord) -> None:
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict) and "segment_rows" in extra:
            self.rows.append((str(extra["table"]), int(extra["segment_rows"])))


class _World:
    def __init__(
        self,
        volume: Path,
        shared: SharedCopy | None = None,
        *,
        recreate: Any = None,
        retry_waits: tuple[float, float] = (1.0, 60.0),
    ) -> None:
        self.volume = volume
        self.l3, self.log, self.lock = _L3(), _Log(), _Scopes()
        self.shared = SharedCopy(list(_TABLES)) if shared is None else shared
        registry = CollectionRegistry()
        for table in _TABLES:
            registry.follow_generation(table.name)
        self.follower = CopyFollower(
            registry,
            list(_TABLES),
            self.shared.copy,
            self.l3,
            settled=self.lock.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50_000,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(volume, list(_TABLES), poll_seconds=0.01),
            drift_workers=COPY_WORKERS,
            queries=self.shared.queries,
            recreate=recreate,
            retry_waits=retry_waits,
        )
        self.steps = _Steps()
        self.loggers = [logging.getLogger(copy_follower.__name__), logging.getLogger(VolumeFulls.__module__)]
        self.levels = [logger.level for logger in self.loggers]

    async def __aenter__(self) -> _World:
        await asyncio.to_thread(_full, self.volume)
        for logger in self.loggers:
            logger.addHandler(self.steps)
            logger.setLevel(logging.INFO)
        self.follower.register()
        await self.shared.started()
        await self.follower.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        for logger, level in zip(self.loggers, self.levels, strict=True):
            logger.removeHandler(self.steps)
            logger.setLevel(level)
        self.follower.stop()
        await self.shared.close()

    def held(self) -> dict[str, Any]:
        """each table's rows as the copy's current version holds them (what a reader reads)."""
        current = self.shared.store.current
        assert current is not None
        with read_version(self.shared.store.root, current.name) as mapped:
            return {table.name: mapped.tables[table.name].combine_chunks() for table in _TABLES}

    def caught_up(self, caught: bool) -> bool:
        status = self.follower.status()
        stamp = status.stamp
        return (
            caught
            and not isinstance(stamp, PartialStamp)
            and getattr(stamp, "epochs", None) == self.lock.epochs
            and not status.pending
        )


def _run_rows(rows: Any) -> dict[tuple[str, int], int]:
    """each (state, run)'s rows held (a test's look, per run)."""
    counted = rows.group_by(["state", "run_id"]).aggregate([("run_id", "count")])
    return {
        (state, run): count
        for state, run, count in zip(
            counted["state"].to_pylist(),
            counted["run_id"].to_pylist(),
            counted["run_id_count"].to_pylist(),
            strict=True,
        )
    }


def _keys(rows: Any, table: FollowedTable) -> set[tuple[Any, ...]]:
    return set(zip(*(rows[column].to_pylist() for column in table.key), strict=True))


async def test_a_start_loads_each_states_newest_runs_first_then_works_back_by_time_in_bounded_segments(
    _volume: Path,
) -> None:
    """Flips if a start from the volume loads a per-run table whole before readers are let in, lets readers in before
    every state's newest run of every key is held whole, back fills older runs other than newest to oldest by their
    time, stages more than START_SEGMENT_ROWS in any step, ever takes a served row away, or ends without every run."""
    async with _World(_volume) as world:
        truth = {table.name: _truth(table.name) for table in _TABLES}
        whole = {table.name: _run_rows(truth[table.name]) for table in _PER_RUN}
        # (a) readers are let in (the start returned): every key's newest run of every state, whole; nothing older
        first = await asyncio.to_thread(world.held)
        assert first["places"].num_rows == truth["places"].num_rows
        for table in _PER_RUN:
            newest = _newest_runs(table)
            held = _run_rows(first[table.name])
            assert {run: held.get(run, 0) for run in newest} == {run: whole[table.name][run] for run in newest}, (
                f"{table.name}: a state's newest run is missing or partial once readers are let in"
            )
            older = {run: count for run, count in held.items() if run not in newest}
            assert not older, (
                f"{table.name}: the start held {sum(older.values())} rows of {len(older)} older runs before readers "
                f"were let in: a full load, not newest first ({first[table.name].num_rows} of "
                f"{truth[table.name].num_rows} rows)"
            )
        # then the back fill, a step a pass, while the copy serves
        seen = [first]
        for _ in range(200):
            caught = await world.follower.catch_up()
            seen.append(await asyncio.to_thread(world.held))
            if world.caught_up(caught):
                break
        assert world.l3.statements == 0
        # (e) every run held at the end, each row as the full holds it
        for table in _TABLES:
            assert seen[-1][table.name].num_rows == truth[table.name].num_rows, f"{table.name} never held every run"
            assert _keys(seen[-1][table.name], table) == _keys(truth[table.name], table)
        # (c) no step staged more than the bound, and the per-run tables took more than one step
        assert world.steps.rows, "no step of the start said how many rows it staged"
        over = [step for step in world.steps.rows if step[1] > _BOUND]
        assert not over, f"steps past the bound {_BOUND}: {over}"
        for table in _PER_RUN:
            assert sum(1 for name, _ in world.steps.rows if name == table.name) > 1
        for before, after in zip(seen, seen[1:], strict=False):
            for table in _PER_RUN:
                grown = after[table.name].num_rows - before[table.name].num_rows
                assert grown <= _BOUND, f"{table.name}: one back fill step applied {grown} rows (bound {_BOUND})"
        # (d) no served row ever went away
        for before, after in zip(seen, seen[1:], strict=False):
            for table in _TABLES:
                lost = _keys(before[table.name], table) - _keys(after[table.name], table)
                assert not lost, f"{table.name}: {len(lost)} served rows went away between steps"

        # (b) the older runs arrived newest to oldest by their time (a run cut by the bound arrives over steps)
        def minute(run: tuple[str, int]) -> int:
            return _minute(_STATES.index(run[0]), run[1])

        for table in _PER_RUN:
            started = set(_run_rows(seen[0][table.name]))
            arrived: list[tuple[str, int]] = []
            for version in seen[1:]:
                new = [run for run in _run_rows(version[table.name]) if run not in arrived and run not in started]
                arrived.extend(sorted(new, key=minute, reverse=True))
            minutes = [minute(run) for run in arrived]
            assert minutes == sorted(minutes, reverse=True), (
                f"{table.name}: older runs arrived out of time order: {list(zip(arrived, minutes, strict=True))}"
            )
            assert len(arrived) + len(_newest_runs(table)) == len(whole[table.name])


async def test_a_start_from_the_volume_derives_nothing_until_the_one_whole_settle_after_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a start from the volume runs a change's settle hooks while it applies its tables (whole, newest first,
    or a back fill step), or ends without exactly one whole settle after it. Why (cobalt prod 2026-12-03, a reports pod
    13.5 min to start): six whole newest-first steps at 64-68 s each re-derived 46 states' pages, never served, that
    the whole settle after the start derives again."""
    said = _volume / "hooks-said"
    shared = SharedCopy(
        list(_TABLES),
        derived={copy_hooks.TABLE_ROWS: (copy_hooks.TABLE_ROWS_SCHEMA, PartRule(copy_hooks.TABLE_ROWS, ("state",)))},
        hooks=copy_hooks.CountedTableRows(path=str(said), sources=tuple(table.name for table in _TABLES)),
        preload=(copy_hooks.__name__,),
    )

    def runs() -> list[str]:
        return said.read_text(encoding="utf-8").split() if said.exists() else []

    async with _World(_volume, shared=shared) as world:
        backend = shared.copy.backend
        assert world.steps.rows, "the start staged no step"
        assert await asyncio.to_thread(runs) == [], (
            f"the start's applies ran the settle hooks: {await asyncio.to_thread(runs)}"
        )
        assert shared.rows(copy_hooks.TABLE_ROWS) == []
        assert backend.whole_settle_due
        settles: list[str] = []
        settle_whole = backend.settle_whole

        async def counted() -> Any:
            settles.append("asked")
            return await settle_whole()

        monkeypatch.setattr(backend, "settle_whole", counted)
        for _ in range(200):
            caught = await world.follower.catch_up()
            if world.caught_up(caught) and not backend.whole_settle_due:
                break
        assert world.caught_up(caught)
        assert settles == ["asked"]
        assert await asyncio.to_thread(runs) == ["whole"], (
            f"settle hooks run other than the one whole settle: {await asyncio.to_thread(runs)}"
        )
        assert not backend.whole_settle_due
        hows = {how for *_rest, how in shared.rows(copy_hooks.TABLE_ROWS)}
        assert hows == {"whole"}


def _derived_held(world: _World, version: str) -> int:
    """the derived table's rows a version holds (none when it holds no part of it). Blocking: on a thread."""
    with read_version(world.shared.store.root, version) as mapped:
        table = mapped.tables.get(copy_hooks.TABLE_ROWS)
        return 0 if table is None else int(table.num_rows)


async def test_a_pin_says_its_derived_tables_are_not_filled_from_the_start_until_the_whole_settle_publishes(
    _volume: Path,
) -> None:
    """Flips if a pin of the copy (``CopyFollower.current``) after a start from the volume says its derived tables are
    filled (``HeldMarks.derived_whole``) before the whole settle publishes them, or says not filled after; or if the
    listener told once the settle published (``_settled_whole``) pins anything but the filled state. Why (cobalt dev
    2026-12-16): the follower published the full as c-21, reached ``current`` and told its listeners, and published the
    filled derived tables as c-22 ~0.7 s later; a reports move told at ``current`` pinned c-21 and wrote cuts with the
    derived tables empty (443 derived rows missing), the pin saying nothing of it."""
    said = _volume / "hooks-said"
    shared = SharedCopy(
        list(_TABLES),
        derived={copy_hooks.TABLE_ROWS: (copy_hooks.TABLE_ROWS_SCHEMA, PartRule(copy_hooks.TABLE_ROWS, ("state",)))},
        hooks=copy_hooks.CountedTableRows(path=str(said), sources=tuple(table.name for table in _TABLES)),
        preload=(copy_hooks.__name__,),
    )
    async with _World(_volume, shared=shared) as world:
        backend, follower = shared.copy.backend, world.follower
        # each pin: whether the settle was due when it was asked, what it said, the derived rows its version holds
        pins: list[tuple[bool, bool, int]] = []
        asked: list[asyncio.Task[None]] = []

        async def pin(due: bool) -> None:
            async with follower.current() as (state, _stamp, marks):
                assert isinstance(marks, HeldMarks), marks
                version = str(getattr(state, "version"))  # noqa: B009 -- the shared copy's pinned state names it
                held = await asyncio.to_thread(_derived_held, world, version)
                pins.append((due, marks.derived_whole, held))

        # a consumer as reports' move is: told, it pins the copy (the settle's due flag read as it is told)
        follower.on_change(lambda _label: asked.append(asyncio.create_task(pin(backend.whole_settle_due))))
        await pin(backend.whole_settle_due)
        assert pins == [(True, False, 0)], "between the full's publish and the fill: a pin says not filled"
        for _ in range(200):
            caught = await follower.catch_up()
            if world.caught_up(caught) and not backend.whole_settle_due:
                break
        await asyncio.gather(*asked)
        filled = len(shared.rows(copy_hooks.TABLE_ROWS))
        assert filled > 0
        assert [p for p in pins if p[0] and p[1]] == [], f"a pin said filled while the settle was due: {pins}"
        assert all(held == filled for _due, whole, held in pins if whole), f"a pin said filled, short: {pins}"
        told_after = [p for p in pins[1:] if not p[0]]
        assert told_after == [(False, True, filled)], f"the listener told after the fill pinned: {pins}"
        await pin(backend.whole_settle_due)
        assert pins[-1] == (False, True, filled)


def _swept_lsf(volume: Path, order: tuple[str, ...] = _LSF.key) -> None:
    """a newer full that wrote ``lsf``'s parts again (the same rows, new files, sorted by ``order``), and the sweep of
    the old ones: what a fold and the cleanup after it leave while a copy is still back filling from the old parts.
    Blocking: on a thread."""
    manifest = current_full_manifest(volume)
    assert manifest is not None
    old = manifest.tables[_LSF.name]
    parts = tuple(
        write_full_part(volume, _LSF.name, f"state:{_STATES[state]}", _lsf_rows(state), "inc:1", key=order)
        for state in range(len(_STATES))
    )
    publish_full_manifest(
        volume, term=1, tables={**manifest.tables, _LSF.name: FullTable(version="inc:1", parts=parts)}
    )
    for part in old.parts:
        for file in part.own_files():
            (volume / file).unlink()


class _Swept(logging.Handler):
    """the back fill's lines saying it met a part a newer full swept: each line's table, and the parts it took for
    gone (the replan's line names them)."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[str] = []
        self.gone: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        extra = getattr(record, "extra_data", None)
        if "a newer full swept" in record.getMessage() and isinstance(extra, dict):
            self.tables.append(str(extra.get("table")))
            self.gone.extend(str(file) for file in extra.get("gone") or ())


#: an older writer's order of ``lsf``'s rows: its runs interleave, so no run is one range of a part
_OLDER_ORDER = ("state", "geo_id", "run_id")


@pytest.mark.parametrize("order", [_LSF.key, _OLDER_ORDER], ids=["ranged_by_run", "not_ranged_by_run"])
async def test_a_back_fill_whose_parts_a_newer_full_swept_plans_again_and_ends_holding_every_row(
    _volume: Path, order: tuple[str, ...]
) -> None:
    """Flips if a back fill that meets a part a newer full swept from the volume (CopyFollower._replan) fails its
    passes, ends short of any row the full holds, takes a served row away, or lets a reader see a state's newest run
    partial: its runs still to load are taken from the newer full's part of the same state. A newer part whose runs
    are not ranges of it (an older writer's order) is loaded whole: its state's runs still to load were dropped with
    an ERROR, missing from the copy until a restart or a reload."""
    swept = _Swept()
    logger = logging.getLogger(copy_follower.__name__)
    logger.addHandler(swept)
    try:
        async with _World(_volume) as world:
            truth = {table.name: _truth(table.name) for table in _TABLES}
            newest = _run_rows(truth["lsf"])
            newest = {run: newest[run] for run in _newest_runs(_LSF)}
            seen = [await asyncio.to_thread(world.held)]
            # one step of the back fill from the old parts, then the newer full and the sweep of lsf's old parts
            await world.follower.catch_up()
            seen.append(await asyncio.to_thread(world.held))
            assert "back filling" in world.follower.status().detail, "the back fill ended before the sweep"
            await asyncio.to_thread(_swept_lsf, _volume, order)
            for _ in range(200):
                caught = await world.follower.catch_up()
                seen.append(await asyncio.to_thread(world.held))
                if world.caught_up(caught):
                    break
            assert swept.tables and set(swept.tables) == {"lsf"}, (
                f"the back fill never met a swept part: {swept.tables}"
            )
            for table in _TABLES:
                assert seen[-1][table.name].num_rows == truth[table.name].num_rows, (
                    f"{table.name}: {seen[-1][table.name].num_rows} rows held, the full holds {truth[table.name].num_rows}"
                )
                assert _keys(seen[-1][table.name], table) == _keys(truth[table.name], table)
                order_by = [(column, "ascending") for column in table.key]
                held_rows = seen[-1][table.name].select(truth[table.name].column_names).sort_by(order_by)
                assert held_rows.equals(truth[table.name].sort_by(order_by)), f"{table.name}: rows differ from the full"
            for version in seen:
                held = _run_rows(version["lsf"])
                assert {run: held.get(run, 0) for run in newest} == newest, "a state's newest run was served partial"
            for before, after in zip(seen, seen[1:], strict=False):
                for table in _TABLES:
                    lost = _keys(before[table.name], table) - _keys(after[table.name], table)
                    assert not lost, f"{table.name}: {len(lost)} served rows went away between steps"
    finally:
        logger.removeHandler(swept)


def _swept_one_state(volume: Path) -> tuple[str, list[str]]:
    """a newer full that wrote ``lsf``'s parts again, and the sweep of only the first state's old part: the other
    states' old parts stay on the volume (a copy's pin holds them). Blocking: on a thread.

    :return: the swept part's file, and the old parts' files left on the volume
    """
    manifest = current_full_manifest(volume)
    assert manifest is not None
    old = manifest.tables[_LSF.name]
    parts = tuple(
        write_full_part(volume, _LSF.name, f"state:{_STATES[state]}", _lsf_rows(state), "inc:1", key=_LSF.key)
        for state in range(len(_STATES))
    )
    publish_full_manifest(
        volume, term=1, tables={**manifest.tables, _LSF.name: FullTable(version="inc:1", parts=parts)}
    )
    swept = next(part for part in old.parts if part.scope == f"state:{_STATES[0]}")
    for file in swept.own_files():
        (volume / file).unlink()
    left = [file for part in old.parts if part is not swept for file in part.own_files()]
    return swept.whole_file, left


async def test_a_back_fill_meeting_a_volume_error_on_a_part_s_lookup_keeps_its_plan_and_replans_nothing(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a back fill that met a swept part takes a part for gone when the volume fails its lookup (EIO: an
    outage, not an answer) and plans it again from the current full: only a lookup answering "no such file" is gone.
    Here one state's old part is swept and the volume answers EIO for the other states' old parts, still there: the
    passes that meet it fail (the copy's doubling wait follows, run), nothing is replanned, and once the volume heals the
    back fill replans the swept part alone and ends holding every row, none taken away."""
    swept = _Swept()
    logger = logging.getLogger(copy_follower.__name__)
    logger.addHandler(swept)
    try:
        async with _World(_volume) as world:
            truth = {table.name: _truth(table.name) for table in _TABLES}
            seen = [await asyncio.to_thread(world.held)]
            await world.follower.catch_up()
            seen.append(await asyncio.to_thread(world.held))
            assert "back filling" in world.follower.status().detail, "the back fill ended before the sweep"
            gone, left = await asyncio.to_thread(_swept_one_state, _volume)
            unreachable = {str(_volume / file) for file in left}
            real_stat = os.stat

            def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                # the copy's own lookups meet the outage; a part read in a worker process does not
                if os.fspath(path) in unreachable:
                    raise OSError(errno.EIO, "Input/output error", os.fspath(path))
                return real_stat(path, *args, **kwargs)

            failed: list[OSError] = []
            with monkeypatch.context() as patched:
                patched.setattr(os, "stat", stat)
                for _ in range(200):
                    try:
                        caught = await world.follower.catch_up()
                    except OSError as error:
                        failed.append(error)
                        break
                    seen.append(await asyncio.to_thread(world.held))
                    if world.caught_up(caught):
                        break
                assert not set(swept.gone) - {gone}, (
                    f"a part the volume could not look up was taken for gone and planned again: {swept.gone}"
                )
                assert failed and failed[0].errno == errno.EIO, "the outage's lookup did not fail the pass"
            assert world.follower.status().failures == 1
            for _ in range(200):
                caught = await world.follower.catch_up()
                seen.append(await asyncio.to_thread(world.held))
                if world.caught_up(caught):
                    break
            assert set(swept.gone) == {gone}, f"the healed back fill replanned other than the swept part: {swept.gone}"
            for table in _TABLES:
                assert _keys(seen[-1][table.name], table) == _keys(truth[table.name], table), (
                    f"{table.name}: the back fill ended short of the full"
                )
            for before, after in zip(seen, seen[1:], strict=False):
                for table in _TABLES:
                    lost = _keys(before[table.name], table) - _keys(after[table.name], table)
                    assert not lost, f"{table.name}: {len(lost)} served rows went away between steps"
    finally:
        logger.removeHandler(swept)


# --- a swept state's part not cut by run: the writer cuts it (decision 57) -------------------------------------------


class _Cutter:
    """the writer's side of the ask to cut a part by run, in the test's process: the writer's own fold round
    (``delta_fold.fold_round``, asked to cut the state's part and nothing else), which rewrites the current full's part
    of the state and publishes it. ``old``: a writer older than the ask, which reads it as an ask for the table's full (``present``).
    ``fail``: that many asks of each state answered ``failed`` first. Each ask's time is kept."""

    def __init__(self, volume: Path, *, old: bool = False, fail: int = 0) -> None:
        self.volume = volume
        self.old = old
        self.fail = fail
        self.asks: list[tuple[float, str, str]] = []
        self.failed: Counter[str] = Counter()

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        return "present"

    async def ranged_part(self, table: str, scope: str) -> str:
        self.asks.append((time.monotonic(), table, scope))
        if self.old:
            return "present"
        if self.failed[scope] < self.fail:
            self.failed[scope] += 1
            return "failed"
        await asyncio.to_thread(self._cut, table, scope)
        return "ranging"

    def _cut(self, table: str, scope: str) -> None:
        schema = TableSchema(
            name=_LSF.name,
            primary_key=_LSF.key,
            columns=list(_LSF.columns),
            l1_eviction=TEST_L1_TABLE,
            delta_files=True,
        )
        plain = FoldedTable.of(schema, scope=_SCOPE, runs=_LSF.runs).plain()
        answer = as_the_pool(
            fold_round,
            str(self.volume),
            1,
            (plain,),
            (),
            (),
            (),
            (),
            (),
            (),
            "keep",
            None,
            (),
            (),
            (),
            ((table, (scope,)),),
        )
        assert answer[3] == "folded" and [how for _, _, how, _ in answer[4]] == ["ranged"], answer[3:5]


def _fallbacks(why: str) -> float:
    return REGISTRY.get_sample_value("copy_follower_ranged_part_fallbacks_total", {"table": "lsf", "why": why}) or 0.0


async def _swept_unranged_and_caught_up(world: _World, volume: Path, *, pause: float = 0.0) -> tuple[Any, int, int]:
    """one back fill step from the old parts, then a newer full whose lsf parts are not cut by run and the sweep of
    the old ones, then passes until the copy is caught up (``pause`` between passes). The lsf runs left to load at
    the sweep (each (state, run) the copy holds short of the full), the lsf rows the steps after the sweep staged, and
    the passes run."""
    await world.follower.catch_up()
    assert "back filling" in world.follower.status().detail, "the back fill ended before the sweep"
    now = await asyncio.to_thread(world.held)
    whole, held = _run_rows(_truth("lsf")), _run_rows(now["lsf"])
    lost = {run for run, rows in whole.items() if held.get(run, 0) < rows}
    at = len(world.steps.rows)
    await asyncio.to_thread(_swept_lsf, volume, _OLDER_ORDER)
    passes = 0
    for _ in range(4000):
        caught = await world.follower.catch_up()
        passes += 1
        if world.caught_up(caught):
            break
        await asyncio.sleep(pause)
    assert world.caught_up(caught), world.follower.status().detail
    staged = sum(rows for name, rows in world.steps.rows[at:] if name == "lsf")
    return lost, staged, passes


def _ends_holding_the_full(world: _World) -> None:
    held = world.held()
    for table in _TABLES:
        truth = _truth(table.name)
        assert _keys(held[table.name], table) == _keys(truth, table), f"{table.name}: rows missing or extra"
        order_by = [(column, "ascending") for column in table.key]
        assert held[table.name].select(truth.column_names).sort_by(order_by).equals(truth.sort_by(order_by))


async def test_a_back_fill_meeting_a_swept_unranged_part_reads_only_the_missing_runs_once_the_writer_cuts_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a back fill that meets a swept state whose current part is not cut by run loads that part whole (100%
    of the state's rows) rather than asking the writer to cut it and reading only the pieces holding its missing runs:
    the rows staged after the sweep are exactly the missing runs' rows (a piece a run here), fewer than the parts'
    rows, and the copy ends holding every row of the full."""
    # a piece a run: the state's part is small, so its pieces would otherwise be one piece of every run
    monkeypatch.setattr(volume_fulls, "TIER_BYTES", 1)
    cutter = _Cutter(_volume)
    async with _World(_volume, recreate=cutter, retry_waits=(0.01, 0.05)) as world:
        lost, staged, _passes = await _swept_unranged_and_caught_up(world, _volume, pause=0.005)
        run_rows = _run_rows(_truth("lsf"))
        missing = sum(run_rows[run] for run in lost)
        whole = sum(_lsf_rows(_STATES.index(state)).num_rows for state in {state for state, _ in lost})
        assert staged == missing, (
            f"staged {staged} rows after the sweep; the missing runs hold {missing}, the swept parts {whole}"
        )
        assert staged < whole, f"the swept states' parts hold {whole} rows: read whole"
        assert cutter.asks, "the writer was never asked to cut the part"
        assert world.l3.statements == 0
        await asyncio.to_thread(_ends_holding_the_full, world)


async def test_an_older_writer_is_asked_once_then_each_swept_state_loads_whole_and_nothing_is_missing(
    _volume: Path,
) -> None:
    """Flips if a copy beside a writer older than the ask (it answers ``present``, reading the ask as one for the
    table's full) asks it more than once, waits for a cut that never comes, or ends missing a row: exactly one ask,
    one fallback a swept state (``not_supported``), each state's part loaded whole as before."""
    cutter = _Cutter(_volume, old=True)
    before = _fallbacks("not_supported")
    async with _World(_volume, recreate=cutter, retry_waits=(0.01, 0.05)) as world:
        lost, _staged, _passes = await _swept_unranged_and_caught_up(world, _volume, pause=0.005)
        assert len(cutter.asks) == 1, f"an older writer was asked {len(cutter.asks)} times"
        states = {state for state, _ in lost}
        assert _fallbacks("not_supported") - before == len(states)
        await asyncio.to_thread(_ends_holding_the_full, world)


async def test_a_failed_ask_to_cut_a_part_waits_a_doubling_wait_and_is_asked_once_per_wait(_volume: Path) -> None:
    """Flips if a copy whose ask to cut a part fails asks again at once, at every pass or poke, or with no doubling
    wait between: asked once per wait, each wait at least double the one before from the first of ``retry_waits``,
    however many passes run meanwhile; then the cut lands and the copy ends holding every row. Each waiting state is
    asked once a wait."""
    first = 0.05
    cutter = _Cutter(_volume, fail=3)
    async with _World(_volume, recreate=cutter, retry_waits=(first, 1.0)) as world:
        lost, _staged, passes = await _swept_unranged_and_caught_up(world, _volume, pause=0.002)
        states = sorted({f"state:{state}" for state, _ in lost})
        assert states, "no state was swept with runs left to load"
        for scope in states:
            times = [at for at, _, asked in cutter.asks if asked == scope]
            assert len(times) == 4, f"{scope}: asked {len(times)} times for three failures and the cut"
            gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
            for index, gap in enumerate(gaps):
                assert gap >= first * 2**index * 0.9, f"{scope}: ask {index + 2} came {gap:.3f} s after the one before"
        assert len(cutter.asks) == 4 * len(states)
        assert passes > len(cutter.asks), f"{passes} passes ran; the asks follow the waits, not the passes"
        await asyncio.to_thread(_ends_holding_the_full, world)


# --- the hold for the writer's cut is bounded a state at a time (Pace: stale is acceptable, missing never, and nothing
# waits for ever) ------------------------------------------------------------------------------------------------------


class _NeverCuts(_Cutter):
    """a writer that never cuts a held part: every ask answered ``answer`` (``failed``: a forward that keeps timing
    out; ``ranging``: a writer whose fold rounds keep failing). ``cut_first``: the first state asked is cut at that
    many asks of it (answered ``failed`` before), every other state never."""

    def __init__(self, volume: Path, answer: str, *, cut_first: int = 0) -> None:
        super().__init__(volume)
        self.answer = answer
        self.cut_first = cut_first
        self.first: str | None = None

    async def ranged_part(self, table: str, scope: str) -> str:
        self.asks.append((time.monotonic(), table, scope))
        if self.first is None:
            self.first = scope
        if self.cut_first and scope == self.first:
            if sum(1 for _, _, asked in self.asks if asked == scope) >= self.cut_first:
                await asyncio.to_thread(self._cut, table, scope)
                return "ranging"
            return "failed"
        return self.answer


class _OldWriterRefuses(_Cutter):
    """a 0.96.5 writer whose recreator has no ``fulls`` wired: it reads the ask as one for the table's full (it ignores
    ``range``), its ``full`` refuses it, and the forward frames that back (``ForwardedHandlerError``, what ``forward``
    raises for a handler's raise), which the copy's requester hears as ``failed``, never as an older writer. Through
    the real requester and recreator; each refusal's type name kept."""

    def __init__(self, volume: Path) -> None:
        super().__init__(volume)
        self.requester = DeltaRecreateRequester(self, "deployment")
        self.writer = DeltaRecreator([_LSF], None, None)  # type: ignore[arg-type]
        self.refused: list[str] = []

    async def request_raw(self, *, subject: Any, payload: bytes, timeout: Any = None) -> bytes:
        body = json.loads(payload)
        body.pop("range", None)  # what a 0.96.5 writer decodes
        try:
            await self.writer.answer(json.dumps(body).encode())
        except ValueError as exc:
            self.refused.append(type(exc).__name__)
            raise ForwardedHandlerError(type(exc).__name__, str(exc)) from exc
        raise AssertionError("a writer with no fulls wired answered the full's ask")

    async def ranged_part(self, table: str, scope: str) -> str:
        self.asks.append((time.monotonic(), table, scope))
        return await self.requester.ranged_part(table, scope)


class _GaveUp(logging.Handler):
    """the copy's WARNINGs that it gave up on the writer's cut."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        if "within the hold's bound" in record.getMessage():
            self.records.append(record)


def _held_gauge() -> float:
    return REGISTRY.get_sample_value("copy_follower_ranged_part_held_states", {"table": "lsf"}) or 0.0


#: the test's waits: 0.01 s doubling to 0.04 s (the volume's poll is 0.01 s): asked at once and after 0.01, 0.02 and
#: 0.04 s (the first wait at the longest), so a state is given up on at its fourth ask
_SHORT_WAITS = (0.01, 0.04)
_SHORT_BOUND = 4


@pytest.mark.parametrize("writer", ["failed", "ranging", "old_writer_refuses"])
async def test_a_writer_that_never_cuts_a_held_part_is_given_up_on_at_the_bound_and_nothing_is_missing(
    _volume: Path, writer: str
) -> None:
    """Flips if a copy whose writer never cuts a swept state's part holds that state's runs, and so the log's catch-up
    of every table, for ever: a writer that answers ``failed`` every time (a forward that keeps timing out),
    ``ranging`` every time (its fold rounds keep failing), or a 0.96.5 writer with no ``fulls`` wired, whose refusal
    the forward frames as ``failed``. Each held state is asked exactly the bound's asks, then loaded whole (counted
    ``gave_up`` once a state), said in one WARNING (not one an ask) naming each state, its runs, its asks and the last
    answer; the log's catch-up runs after it (the copy is caught up only by a pass of it: a back fill pass never says
    caught up), the held gauge is back at 0, and the copy ends holding every row."""
    cutter: _Cutter = _OldWriterRefuses(_volume) if writer == "old_writer_refuses" else _NeverCuts(_volume, writer)
    said = "failed" if writer == "old_writer_refuses" else writer
    gave_up = _GaveUp()
    logger = logging.getLogger(copy_follower.__name__)
    logger.addHandler(gave_up)
    before = _fallbacks("gave_up")
    try:
        async with _World(_volume, recreate=cutter, retry_waits=_SHORT_WAITS) as world:
            lost, _staged, _passes = await _swept_unranged_and_caught_up(world, _volume, pause=0.002)
            states = sorted({f"state:{state}" for state, _ in lost})
            assert states, "no state was swept with runs left to load"
            for scope in states:
                asks = sum(1 for _, _, asked in cutter.asks if asked == scope)
                assert asks == _SHORT_BOUND, f"{scope}: asked {asks} times; the bound is {_SHORT_BOUND}"
            assert _fallbacks("gave_up") - before == len(states), "one fallback a state given up on"
            assert len(gave_up.records) == 1, f"{len(gave_up.records)} WARNINGs: one a hold, never one an ask"
            named = getattr(gave_up.records[0], "extra_data")["states"]
            assert sorted(each["scope"] for each in named) == states
            assert all(each["asks"] == _SHORT_BOUND and each["last_answer"] == said for each in named), named
            assert all(each["runs"] > 0 for each in named), named
            if isinstance(cutter, _OldWriterRefuses):
                assert set(cutter.refused) == {"_RefusedError"}, cutter.refused
            assert _held_gauge() == 0
            await asyncio.to_thread(_ends_holding_the_full, world)
    finally:
        logger.removeHandler(gave_up)


async def test_the_hold_s_bound_is_a_state_s_own_and_a_state_cut_meanwhile_is_read_by_its_pieces(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the bound is shared by the held states rather than each one's own, or a state the writer cuts before
    its bound is loaded whole: the first state asked is cut at its second ask and read by its pieces (no fallback for
    it, asked no more), every other state is given up on at its own bound, and the copy ends holding every row."""
    monkeypatch.setattr(volume_fulls, "TIER_BYTES", 1)
    cutter = _NeverCuts(_volume, "failed", cut_first=2)
    before = _fallbacks("gave_up")
    async with _World(_volume, recreate=cutter, retry_waits=_SHORT_WAITS) as world:
        lost, _staged, _passes = await _swept_unranged_and_caught_up(world, _volume, pause=0.002)
        states = sorted({f"state:{state}" for state, _ in lost})
        assert len(states) >= 2, f"two states must wait: {states}"
        assert cutter.first == states[0]
        asks = {scope: sum(1 for _, _, asked in cutter.asks if asked == scope) for scope in states}
        assert asks[states[0]] == 2, asks
        assert all(asks[scope] == _SHORT_BOUND for scope in states[1:]), asks
        assert _fallbacks("gave_up") - before == len(states) - 1, "the state cut meanwhile is read by its pieces"
        part = next(
            part
            for part in (await asyncio.to_thread(current_full_manifest, _volume)).tables["lsf"].parts  # type: ignore[union-attr]
            if part.scope == states[0]
        )
        assert part.cut_by_run
        await asyncio.to_thread(_ends_holding_the_full, world)


class _EmptiedAtBound(_NeverCuts):
    """a writer that never cuts a held part (every ask ``failed``) and, at the bound's ask of the first state asked,
    publishes a newer full holding no part of that state: L3 held no row of it at that full's version (its rows
    deleted, a reset, a rebuild without it). The state emptied is kept."""

    def __init__(self, volume: Path) -> None:
        super().__init__(volume, "failed")
        self.emptied: str | None = None

    async def ranged_part(self, table: str, scope: str) -> str:
        answer = await super().ranged_part(table, scope)
        if scope == self.first and sum(1 for _, _, asked in self.asks if asked == scope) == _SHORT_BOUND:
            await asyncio.to_thread(self._empty, table, scope)
            self.emptied = scope
        return answer

    def _empty(self, table: str, scope: str) -> None:
        manifest = current_full_manifest(self.volume)
        assert manifest is not None
        entry = manifest.tables[table]
        kept = FullTable(version=entry.version, parts=tuple(part for part in entry.parts if part.scope != scope))
        publish_full_manifest(self.volume, term=1, tables={**manifest.tables, table: kept})


class _NoPart(logging.Handler):
    """the copy's lines saying the current full holds no row of a held state, with their levels."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.levels: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        said = record.getMessage()
        if "a newer full swept" in said and (
            "holds no part of its state" in said or "holds no row of its state" in said
        ):
            self.levels.append(record.levelno)


async def test_the_give_up_warning_says_what_happened_to_each_state_when_the_current_full_holds_no_part_of_one(
    _volume: Path,
) -> None:
    """Flips if the hold's give-up WARNING says a state was loaded whole when the current full holds no part of it
    (no older run of it is owed: L3 held no row of it at that full's version), or that path is said at ERROR as data
    lost: each state given up on is named with what happened to it, ``whole`` or ``nothing_owed``; the state with no
    part is not counted a fallback; the held gauge is back at 0, and every other state ends holding every row."""
    cutter = _EmptiedAtBound(_volume)
    gave_up = _GaveUp()
    no_part = _NoPart()
    logger = logging.getLogger(copy_follower.__name__)
    logger.addHandler(gave_up)
    logger.addHandler(no_part)
    before = _fallbacks("gave_up")
    try:
        async with _World(_volume, recreate=cutter, retry_waits=_SHORT_WAITS) as world:
            lost, _staged, _passes = await _swept_unranged_and_caught_up(world, _volume, pause=0.002)
            states = sorted({f"state:{state}" for state, _ in lost})
            assert len(states) >= 2, f"two states must wait: {states}"
            assert cutter.emptied == states[0], (cutter.emptied, states)
            assert len(gave_up.records) == 1, f"{len(gave_up.records)} WARNINGs: one a hold"
            planned = {each["scope"]: each["planned"] for each in getattr(gave_up.records[0], "extra_data")["states"]}
            assert planned == {scope: "nothing_owed" if scope == states[0] else "whole" for scope in states}, planned
            assert no_part.levels == [logging.WARNING], f"the no-part line's levels: {no_part.levels}"
            assert _fallbacks("gave_up") - before == len(states) - 1, "a state with no part loads nothing: no fallback"
            assert _held_gauge() == 0
            emptied = states[0].removeprefix("state:")
            held = await asyncio.to_thread(world.held)
            for table in _TABLES:
                truth = _truth(table.name)
                keep = pc.not_equal(truth["state"], emptied)
                mine = pc.not_equal(held[table.name]["state"], emptied)
                assert _keys(held[table.name].filter(mine), table) == _keys(truth.filter(keep), table), (
                    f"{table.name}: a state other than the emptied one ends short"
                )
    finally:
        logger.removeHandler(gave_up)
        logger.removeHandler(no_part)


async def test_a_copy_stopped_while_states_wait_for_the_writer_s_cut_reads_0_on_the_held_gauge(
    _volume: Path,
) -> None:
    """Flips if a copy stopped while swept states wait for the writer's cut leaves
    ``copy_follower_ranged_part_held_states`` at the count it held: a stopped copy holds no state."""
    cutter = _NeverCuts(_volume, "failed")
    async with _World(_volume, recreate=cutter, retry_waits=(30.0, 60.0)) as world:
        await world.follower.catch_up()
        assert "back filling" in world.follower.status().detail, "the back fill ended before the sweep"
        await asyncio.to_thread(_swept_lsf, _volume, _OLDER_ORDER)
        for _ in range(200):
            await world.follower.catch_up()
            if _held_gauge() > 0:
                break
        assert _held_gauge() > 0, "no state waited for the writer's cut"
    assert _held_gauge() == 0, f"the stopped copy's gauge reads {_held_gauge()}"
