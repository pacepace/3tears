"""A located table (split by its scope column, keyed without it, each key's part found through its locator) that a
copy reloads whole from the writer's full keeps its locator part (``__located__<table>``), as a cold start from the
same full writes it, so the next keyed change merges and every keyed read finds its keys.

Found by reports (``tests/pod/test_full_after_keys_unknown_reload.py``, 2026-12-14): after a reset naming no file sent
the table to the writer's full and the copy reloaded it whole, the copy's version held no locator part; the next
change's merge raised ``MisshapenTableError: ... no locator part`` and the copy stopped following the table.

The copy is the worker backend (:class:`~threetears.core.testing.published_copy.SharedCopy`) under a real
:class:`~threetears.core.collections.copy_follower.CopyFollower` following the volume's fulls; every change comes from
its delta file; L3 answers nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pyarrow as pa
import pytest
from threetears.core.collections import CollectionRegistry
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable
from threetears.core.collections.copy_parts import LOCATED_PREFIX, PartRule
from threetears.core.collections.delta_files import TableDelta, write_delta_file
from threetears.core.collections.epoch_change import RESET_REASON, EpochChange, EpochWalk, walk_by_count
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.collections.volume_fulls import FullTable, VolumeFulls, publish_full_manifest, write_full_part
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import read_version, version_parts
from threetears.core.testing.published_copy import SharedCopy

_TABLE: Final = "results"
_KEY: Final = ("race", "candidate")
_COLUMNS: Final = (
    Column(name="race", column_type=STRING_TYPE),
    Column(name="candidate", column_type=STRING_TYPE),
    Column(name="state", column_type=STRING_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_TYPES: Final = rail_arrow_types(_COLUMNS)
_NAMES: Final = tuple(_TYPES)
_FOLLOWED: Final = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state"), delta_files=True)
#: split by state, keyed without it: each race's part is found through the locator
_RULE: Final = PartRule(_TABLE, _KEY, scope_column="state", locator="race")
_RACES: Final = ("LA-H-5", "LA-H-6")
_ROWS: Final = 6
_LATER: Final = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    yield tmp_path


class _Log:
    """the table's generation and its change records."""

    def __init__(self) -> None:
        self.count = 1
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def add(self, **fields: Any) -> str:
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(table=_TABLE, token=token, **fields)
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record: each state's epoch, nothing in progress."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs: dict[str, int] = {"state:LA": 1}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self) -> None:
        self.version += 1
        for scope in self.epochs:
            self.epochs[scope] = self.version


class _L3:
    """L3: never answers a row (the table's changes come from its files)."""

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return []


def _rows(votes: int) -> pa.Table:
    """LA's :data:`_ROWS` rows over :data:`_RACES`, each with ``votes``."""
    each = _ROWS // len(_RACES)
    return pa.table(
        {
            "race": pa.array([race for race in _RACES for _ in range(each)], _TYPES["race"]),
            "candidate": pa.array([f"c{at}" for _ in _RACES for at in range(each)], _TYPES["candidate"]),
            "state": pa.array(["LA"] * _ROWS, _TYPES["state"]),
            "votes": pa.array([votes] * _ROWS, _TYPES["votes"]),
        }
    )


class _Night:
    """the log, the writer's record, the volume, and a copy following them from the volume's fulls."""

    def __init__(self, volume: Path, workers: ProcessWorkers) -> None:
        self.volume = volume
        self.log = _Log()
        self.scopes = _Scopes()
        self.shared = SharedCopy([_FOLLOWED], rules={_TABLE: _RULE})
        registry = CollectionRegistry()
        registry.follow_generation(_TABLE)
        self.follower = CopyFollower(
            registry,
            [_FOLLOWED],
            self.shared.copy,
            _L3(),
            settled=self.scopes.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50,
            stamp_table="scope_epochs",
            drift_workers=workers,
            queries=self.shared.queries,
            fulls=VolumeFulls(volume, [_FOLLOWED], poll_seconds=0.01),
        )
        self.follower.register()
        self._files = 0

    def _delta(self) -> TableDelta:
        return TableDelta(name=_TABLE, types=_TYPES, key=_KEY, scope_column="state")

    def fileless_reset(self) -> None:
        """a whole-table reset whose record names no file: the copy waits for the writer's full."""
        delta = self._delta()
        delta.clears_table(epoch=100)
        self.log.add(whole_table=True, reason=RESET_REASON, delta_file=None)
        self.scopes.commit()

    def too_big(self, rows: pa.Table) -> str:
        """a write too big to list: keys unknown, its rows in its file."""
        delta = self._delta()
        delta.arrow(rows, list(_NAMES))
        self._files += 1
        token = self.log.add(
            keys_unknown=True,
            noted_between=(_LATER, _LATER),
            delta_file=write_delta_file(self.volume, delta, f"w{self._files}"),
            scopes=["state:LA"],
        )
        self.scopes.commit()
        return token

    def publish(self, term: int, version: str, rows: pa.Table | None) -> None:
        """the writer's full of the table at ``version``: LA's part (none: the table empty)."""
        parts: tuple[Any, ...] = ()
        if rows is not None:
            parts = (write_full_part(self.volume, _TABLE, "state:LA", rows, version, key=_KEY, scope_column="state"),)
        publish_full_manifest(self.volume, term=term, tables={_TABLE: FullTable(version=version, parts=parts)})

    async def caught_up(self) -> None:
        for _ in range(3):
            await self.follower.catch_up()

    async def waited(self) -> None:
        """until the table no longer waits for a full, catching up meanwhile."""
        for _ in range(300):
            await self.follower.catch_up()
            if _TABLE not in self.follower.status().waiting_for_full:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"never reloaded: {self.follower.status().waiting_for_full}")

    def located_parts(self) -> list[str]:
        """the locator's parts the copy's current version holds."""
        current = self.shared.store.current
        assert current is not None
        files = version_parts(str(self.shared.store.root), current.name).get(f"{LOCATED_PREFIX}{_TABLE}")
        return [] if files is None else sorted(files.parts)

    def votes(self) -> list[int]:
        """every row's votes the copy's current version holds."""
        current = self.shared.store.current
        assert current is not None
        with read_version(self.shared.store.root, current.name) as mapped:
            return sorted(mapped.tables[_TABLE].column("votes").to_pylist())

    async def by_key(self, rows: pa.Table) -> int:
        """of ``rows``' keys, how many the copy's keyed read finds, each key's part found through the locator."""
        answer = await self.shared.queries.lookup(
            _TABLE, rows.select(list(_KEY)), list(_KEY), scope="state", locator="race"
        )
        try:
            return int(answer.table.num_rows)
        finally:
            answer.close()


@asynccontextmanager
async def _night(volume: Path) -> AsyncIterator[_Night]:
    workers = ProcessWorkers(workers=1, name="test reload keeps its locator")
    night = _Night(volume, workers)
    try:
        await night.shared.started()
        night.publish(1, "inc:1", None)
        await night.follower.start()
        await night.caught_up()
        yield night
    finally:
        night.follower.stop()
        await night.shared.close()
        await workers.close()


async def test_a_located_table_reloaded_whole_from_the_writers_full_keeps_its_locator_and_applies_the_next_change(
    _volume: Path,
) -> None:
    """Flips if a whole reload of a located table from the writer's full leaves the copy's version with no locator part
    (every keyed read and the next change's merge are then refused) where a cold start from the same full writes one."""
    async with _night(_volume) as night:
        night.fileless_reset()
        await night.caught_up()
        assert _TABLE in night.follower.status().waiting_for_full
        first = _rows(votes=1)
        token = night.too_big(first)
        await night.caught_up()
        night.publish(2, token, first)
        await night.waited()
        await night.caught_up()
        assert await asyncio.to_thread(night.votes) == [1] * _ROWS
        assert await asyncio.to_thread(night.located_parts) == ["LA"], (
            "the reload wrote no locator part, as a cold start does"
        )
        assert await night.by_key(first) == _ROWS
        later = _rows(votes=2)
        night.too_big(later)
        await night.caught_up()
        assert await asyncio.to_thread(night.votes) == [2] * _ROWS
        assert await night.by_key(later) == _ROWS
