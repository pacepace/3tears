"""A copy that starts from the volume serves the full at once, then backfills only what is newer than each state's part,
in passes bounded by size, never publishing a state partly applied.

Why (reports pod restart, a prod P1, 2026-12-01): a start loaded the full, recorded no stamp, took the table's mark as
its OLDEST part's version, and readers got nothing current until the first catch-up had replayed every delta since that
oldest part, for every state: 1.21M keys replayed for an 862k-row full, one pass of 740k keys. The owner's design (Pace):
"we can't do a full load"; back fill, "loaded in segments based on size not on states"; a state is never served partial
("yes as long as the state data isn't partial"); stale is OK, missing is not.

The world: one scoped table, a part a state on the volume. ``S0``'s part is old (``inc:1``); ``S1``-``S3``'s parts are
newer, each holding every run the night committed to its state. The log holds those runs' commits (their delta files
on the volume, named by their records) after ``inc:1``, so the table's floor is ``inc:1`` and every one of them is
after it, though each state's own part already holds them. After the parts, two commits genuinely newer than every
part: one run of ``S0`` larger than a pass's bound alone, and one small run of ``S1``. The writer is then idle.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

import numpy as np  # noqa: E402

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import read_version  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_TABLE = "lsf"
_KEY = ("state", "run_id", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="run_id", column_type=BIGINT_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_FOLLOWED = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
_TYPES = rail_arrow_types(_COLUMNS)
_SCHEMA = pa.schema(list(_TYPES.items()))
_NAMES = list(_SCHEMA.names)

#: a pass's bound, scaled down with the world (as test_copy_follower does): the deferral reads the module's value
_BOUND = 1_000
_STATES = ("S0", "S1", "S2", "S3")
#: S0's part: these runs, at inc:1 (the table's floor)
_OLD_RUNS = 2
#: S1-S3's parts: the runs the night committed to each, every one also a delta after inc:1
_NIGHT_RUNS = 10
_RUN_ROWS = 300
#: the commits after every part: S0's one run past the bound alone, and a small run of S1
_BIG_ROWS = 1_500
_SMALL_ROWS = 300
_NEWER_KEYS = _BIG_ROWS + _SMALL_ROWS
_REPLAYED_HELD = 3 * _NIGHT_RUNS * _RUN_ROWS


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", _BOUND)
    yield tmp_path


def _run(state: str, run: int, rows: int, votes: int) -> Any:
    """a run's rows of a state: each key once, in key order."""
    at = np.arange(rows, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array(np.full(rows, state)),
            "run_id": pa.array(np.full(rows, run, dtype=np.int64)),
            "geo_id": pa.array(at),
            "votes": pa.array(at + votes),
        }
    ).cast(_SCHEMA)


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
    """the table's write generation and its change records."""

    def __init__(self) -> None:
        self.count = 1
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def load(self, state: str, run: int, delta_file: str) -> str:
        """a run's commit: its (state, run) prefix replaced from its delta file."""
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            whole_table=True,
            prefixes=[{"state": state, "run_id": str(run)}],
            delta_file=delta_file,
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record, settled: each scope's epoch."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {f"state:{state}": 1 for state in _STATES}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, state: str) -> None:
        self.version += 1
        self.epochs[f"state:{state}"] = self.version


def _night(volume: Path, log: _Log, lock: _Scopes) -> None:
    """the night's commits, the full the writer folded after them (S0's part from before them), then the commits
    newer than every part. Blocking: the test's setup, on a thread."""

    def committed(state: str, run: int, rows: Any) -> None:
        delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
        delta.arrow(rows, _NAMES)
        log.load(state, run, write_delta_file(volume, delta, f"{state}-{run}"))
        lock.commit(state)

    for run in range(_NIGHT_RUNS):
        for state in _STATES[1:]:
            committed(state, run, _run(state, run, _RUN_ROWS, 0))
    folded = f"inc:{log.count}"
    parts = [
        write_full_part(
            volume,
            _TABLE,
            "state:S0",
            pa.concat_tables([_run("S0", run, _RUN_ROWS, 0) for run in range(_OLD_RUNS)]),
            "inc:1",
            key=_KEY,
        )
    ]
    for state in _STATES[1:]:
        rows = pa.concat_tables([_run(state, run, _RUN_ROWS, 0) for run in range(_NIGHT_RUNS)])
        parts.append(write_full_part(volume, _TABLE, f"state:{state}", rows, folded, key=_KEY))
    publish_full_manifest(volume, term=1, tables={_TABLE: FullTable(version=folded, parts=tuple(parts))})
    committed("S0", 100, _run("S0", 100, _BIG_ROWS, 1_000_000))
    committed("S1", 100, _run("S1", 100, _SMALL_ROWS, 1_000_000))


class _Passes(logging.Handler):
    """the keys each catch-up pass staged, newly heard (the pass line's ``taken``)."""

    def __init__(self) -> None:
        super().__init__()
        self.keys: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict) and isinstance(extra.get("taken"), dict):
            self.keys.append(int(extra["taken"]["keys"]))


class _World:
    def __init__(self, volume: Path) -> None:
        self.volume = volume
        self.l3, self.log, self.lock = _L3(), _Log(), _Scopes()
        self.shared = SharedCopy([_FOLLOWED])
        registry = CollectionRegistry()
        registry.follow_generation(_TABLE)
        self.follower = CopyFollower(
            registry,
            [_FOLLOWED],
            self.shared.copy,
            self.l3,
            settled=self.lock.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50_000,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(volume, [_FOLLOWED], poll_seconds=0.01),
            drift_workers=COPY_WORKERS,
            queries=self.shared.queries,
        )
        self.passes = _Passes()
        self.logger = logging.getLogger(copy_follower.__name__)
        self.level = self.logger.level

    async def __aenter__(self) -> _World:
        await asyncio.to_thread(_night, self.volume, self.log, self.lock)
        self.logger.addHandler(self.passes)
        self.logger.setLevel(logging.INFO)
        self.follower.register()
        await self.shared.started()
        await self.follower.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.logger.removeHandler(self.passes)
        self.logger.setLevel(self.level)
        self.follower.stop()
        await self.shared.close()

    async def stamp(self) -> Any:
        """the stamp a reader takes the copy at now (None: not current)."""
        async with self.follower.current() as (_, stamp, _marks):
            return stamp

    def newer_held(self) -> dict[str, int]:
        """each state's rows of its commit newer than every part, as the copy's current version holds them."""
        current = self.shared.store.current
        assert current is not None
        with read_version(self.shared.store.root, current.name) as mapped:
            rows = mapped.tables[_TABLE]
            newer = rows.filter(pc.greater_equal(rows.column("votes"), 1_000_000))
            return {state: int(pc.sum(pc.equal(newer.column("state"), state)).as_py() or 0) for state in ("S0", "S1")}

    def caught_up(self, caught: bool) -> bool:
        status = self.follower.status()
        stamp = status.stamp
        return (
            caught
            and not isinstance(stamp, PartialStamp)
            and getattr(stamp, "epochs", None) == self.lock.epochs
            and not status.pending
            and not status.waiting_for_full
            and not status.waiting_for_file
        )


async def test_readers_take_the_copy_as_current_once_the_full_is_loaded_before_any_catch_up(_volume: Path) -> None:
    """Flips if a reader cannot take the copy as current (no stamp) once the full is loaded and before any catch-up
    pass: every key replayed in front of the first servable state is time a restarted pod serves nothing."""
    async with _World(_volume) as world:
        servable_at_start = await world.stamp() is not None
        replayed = 0
        while await world.stamp() is None and len(world.passes.keys) < 100:
            await world.follower.catch_up()
            replayed = sum(world.passes.keys)
        assert servable_at_start, (
            f"no stamp once the full was loaded: readers waited for {len(world.passes.keys)} passes and {replayed:,} "
            f"keys replayed before the copy was servable (want 0)"
        )


async def test_the_start_replays_no_key_its_states_part_already_holds(_volume: Path) -> None:
    """Flips if the catch-up after a start from the volume stages any key older than its own state's part: only the
    commits newer than each state's part version are replayed, never the history since the table's oldest part."""
    async with _World(_volume) as world:
        for _ in range(100):
            if world.caught_up(await world.follower.catch_up()):
                break
        staged = sum(world.passes.keys)
        assert world.newer_held() == {"S0": _BIG_ROWS, "S1": _SMALL_ROWS}
        assert world.l3.statements == 0
        assert staged == _NEWER_KEYS, (
            f"catch-up staged {staged:,} keys over {len(world.passes.keys)} passes; only {_NEWER_KEYS:,} are newer "
            f"than their own state's part ({_REPLAYED_HELD:,} keys the parts already hold were in reach)"
        )


async def test_a_pass_stages_at_most_its_bound_even_for_one_state_and_no_state_is_seen_partly_applied(
    _volume: Path,
) -> None:
    """Flips if a catch-up pass stages more than PASS_STAGE_KEYS keys, the first state taken and a state larger than
    the bound alone included (size bounds a pass, not state boundaries), or if a reader ever sees a state's commit
    partly applied between passes."""
    async with _World(_volume) as world:
        seen = [world.newer_held()]
        for _ in range(100):
            caught = await world.follower.catch_up()
            seen.append(world.newer_held())
            if world.caught_up(caught):
                break
        whole = {"S0": (0, _BIG_ROWS), "S1": (0, _SMALL_ROWS)}
        partial = [held for held in seen if any(held[state] not in whole[state] for state in whole)]
        largest = max(world.passes.keys, default=0)
        assert seen[-1] == {"S0": _BIG_ROWS, "S1": _SMALL_ROWS}, f"never caught up: {seen[-1]}"
        assert not partial, f"a reader saw a state's commit partly applied: {partial}"
        assert largest <= _BOUND, (
            f"a pass staged {largest:,} keys (bound {_BOUND:,}); passes staged {world.passes.keys}"
        )
