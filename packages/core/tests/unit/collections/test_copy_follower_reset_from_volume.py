"""a running copy that hears a reset or a schema change of a table that opts in to delta files never reads it from L3.

Decisions 12 and 14 of ``docs/design-pod-delta-files.md``: on a reset or a schema change the writer rebuilds that table's
full once from L3 and publishes it; copies wait for it. Election night failed with L3 on the hot path, and a reset read
back whole by every pod copy is the worst of it. The registry, the follower, the delta files and the fulls are the real
ones; L3 is a DuckDB that counts the statements it answers for each table, kept equal to what the writes leave in L3,
so "the copy equals L3" and "no statement reached L3" are both checked. The contract this pins:

- a running copy hearing a reset of an opted-in table issues no L3 statement: it says in its status that the table
  waits, keeps serving it as it held it, then reloads it alone from the full the writer publishes, applies the deltas
  newer than its parts from their files, and ends equal to L3;
- every other table keeps being followed while it waits;
- a full from before the reset (or of none of its generation) is never taken;
- a schema change of an opted-in table waits the same way;
- a table that does not opt in still reads L3 whole on a reset, as before;
- a copy that can no longer walk an opted-in table's epoch log (the log lost and replaced under a new incarnation, or a
  record of it missing) reads nothing from L3 either: it waits for the writer's recovered full (decision 28), never a
  full from before the loss, reloads the table from it without applying again a change the full already holds, and
  keeps following every other table meanwhile.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")
ipc = pytest.importorskip("pyarrow.ipc")

from prometheus_client import REGISTRY  # noqa: E402
from threetears.core.cache.duckdb import DuckDBBackend, StagedChange  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_reads as copy_reads  # noqa: E402
import threetears.core.collections.registry as registry_module  # noqa: E402
from threetears.core.collections.delta_list import (  # noqa: E402
    append_delta_list_job,
    begin_delta_list_job,
    delta_list_entry,
    delta_list_gap,
    delta_list_listed,
    thin_delta_list_job,
)
from threetears.core.collections.registry import OWED_FILE_WAIT, ListCatchUp  # noqa: E402
from threetears.core.collections.change_notes import NotedKeysPage  # noqa: E402
from threetears.core.collections.copy_checkpoint import Checkpoint, CopyCheckpoints  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS, as_the_pool  # noqa: E402
from threetears.core.collections.copy_key_work import INLINE_KEYS  # noqa: E402
from threetears.core.collections.copy_follower import (  # noqa: E402
    CopyFollower,
    FollowedTable,
    PartialStamp,
    PreparesStaged,
    is_reload_stage,
)
from threetears.core.testing.published_copy import PublishedCopy, SharedCopy, copy_rows  # noqa: E402
from threetears.core.collections.copy_queries import CopyQueries  # noqa: E402
from threetears.core.collections.delta_copy_beats import CopyBeats  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_delta_file_keys,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_recreate import DeltaRecreator  # noqa: E402
from threetears.core.coordination.lease import KVLease  # noqa: E402
from threetears.core.testing.calibrate import budget_problem  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
import threetears.core.collections.volume_fulls as volume_fulls  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    EVERY_STATE,
    EVERY_STATE_NAMED,
    LIST_NOT_STARTED,
    RECORD_DROPPED,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochWalk,
    owed_delta_file_name,
    walk_by_count,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullPart,
    FullTable,
    VolumeFulls,
    current_full_manifest,
    deletable_full_files,
    publish_full_manifest,
    write_full_part,
)

#: opted in to delta files: reset in these tests
_RESET = "results"
#: opted in too: keeps updating while ``results`` waits
_OTHER = "tallies"
#: not opted in: read from L3 as before
_PLAIN = "plain"
_OPTED = (_RESET, _OTHER)
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_TYPES = rail_arrow_types(_COLUMNS)
#: ``results`` with its rows' L3 row epoch, held by the copy (a stamped world, 2026-12-05): what the copy compares a
#: file row with its held row by. Null in the copy for a row a full loaded (no part's epoch is known exact yet)
_STAMPED_COLUMNS = (*_COLUMNS, Column(name="epoch", column_type=BIGINT_TYPE, nullable=True))
_STAMPED_TYPES = rail_arrow_types(_STAMPED_COLUMNS)

_OPENED: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    """close every DuckDB the test opened (each runs a worker thread a core; test_copy_follower has the account)."""
    yield
    while _OPENED:
        _OPENED.pop()()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files and the fulls are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _followed(name: str, *, stamped: bool = False) -> FollowedTable:
    """``stamped``: ``results`` held with its rows' row epoch (:data:`_STAMPED_COLUMNS`), L3's columns its own, so a
    full's parts in the fold's columns (the row epoch among them) are over its columns."""
    if stamped and name == _RESET:
        kinds = tuple((column.name, column.column_type) for column in _STAMPED_COLUMNS)
        return FollowedTable(
            name=name, key=_KEY, columns=_STAMPED_COLUMNS, scope=("state", "state:"), delta_files=True, l3_kinds=kinds
        )
    return FollowedTable(name=name, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=name in _OPTED)


def _metadata(*, stamped: bool = False) -> MetaData:
    metadata = MetaData()
    for name in (_RESET, _OTHER, _PLAIN):
        Table(
            name,
            metadata,
            SaColumn("state", String(8), primary_key=True),
            SaColumn("geo_id", BigInteger, primary_key=True),
            SaColumn("votes", BigInteger),
            *([SaColumn("epoch", BigInteger)] if stamped and name == _RESET else []),
            info={L1_EVICTION_INFO: TEST_L1_TABLE},
        )
    return metadata


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


def _upsert(
    db: Any, table: str, rows: Sequence[tuple[str, int, int]], key: Sequence[str], epoch: int | None = None
) -> None:
    """``rows`` (state, geo_id, votes) upserted into ``table`` in one statement, the last row of a key winning; with
    ``epoch``, each row's row epoch (a stamped table's)."""
    if not rows:
        return
    put = pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
            "at__": pa.array(range(len(rows)), pa.int64()),
            **({} if epoch is None else {"epoch": pa.array([epoch] * len(rows), pa.int64())}),
        }
    )
    names = "state, geo_id, votes" if epoch is None else "state, geo_id, votes, epoch"
    db.register("_put", put)
    try:
        db.execute(
            f"INSERT OR REPLACE INTO {table} ({names}) SELECT {names} FROM _put "  # noqa: S608
            f"QUALIFY row_number() OVER (PARTITION BY {', '.join(key)} ORDER BY at__ DESC) = 1"
        )
    finally:
        db.unregister("_put")


class _L3:
    """L3 as a DuckDB answering ``fetch``; counts the statements that read each table."""

    def __init__(self, *, stamped: bool = False) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        for name in (_RESET, _OTHER, _PLAIN):
            # stamped: ``results`` holds each row's row epoch (null for a row put with none)
            epoch = "epoch BIGINT, " if stamped and name == _RESET else ""
            self.db.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, {epoch}PRIMARY KEY (state, geo_id))"
            )
        self.statements: dict[str, int] = dict.fromkeys((_RESET, _OTHER, _PLAIN), 0)

    def put(self, table: str, rows: list[tuple[str, int, int]], epoch: int | None = None) -> None:
        # one statement over the rows as an Arrow table, the last of a key winning as row-by-row upserts left it: a
        # statement a row binds each value from Python (a failed ``import pandas`` a value, under testament a stat of
        # every path), which held the loop past the loop-stall guard's limit (threetears.core.testing.loop_stall)
        _upsert(self.db, table, rows, ("state", "geo_id"), epoch)

    def reset(self, table: str, rows: list[tuple[str, int, int]]) -> None:
        """an operator's reset: the table emptied and loaded again."""
        self.db.execute(f"DELETE FROM {table}")  # noqa: S608
        self.put(table, rows)

    def held(self, table: str) -> list[tuple[Any, ...]]:
        return sorted(self.db.execute(f"SELECT {', '.join(_NAMES)} FROM {table}").fetchall())  # noqa: S608

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        rows = run_bound(self.db.cursor(), sql, params, _dict_rows)
        for name in self.statements:
            if f'"{name}"' in sql or f" {name} " in sql or f" {name}\n" in sql or sql.rstrip().endswith(name):
                self.statements[name] += 1
        return rows


class _Log:
    """each table's write generation and its change records, as the broker's change reader answers them."""

    def __init__(self) -> None:
        self.count: dict[str, int] = dict.fromkeys((_RESET, _OTHER, _PLAIN), 1)
        self.incarnation: dict[str, str] = dict.fromkeys((_RESET, _OTHER, _PLAIN), "inc")
        self.records: dict[tuple[str, str], EpochChange] = {}
        #: each table's oldest count the log still holds (``age_out``): retention took every record before it
        self.front: dict[str, int] = {}

    def age_out(self, table: str) -> None:
        """the log's retention takes every record of ``table`` it holds: a walk from before them is ``aged_out``."""
        self.front[table] = self.count[table] + 1

    async def current(self, table: str) -> str:
        return f"{self.incarnation[table]}:{self.count[table]}"

    def _next(self, table: str) -> str:
        self.count[table] += 1
        return f"{self.incarnation[table]}:{self.count[table]}"

    def lose(self, table: str, incarnation: str) -> str:
        """the table's log lost (every replica, or past its retention): its records gone, its generation started again
        under a new incarnation."""
        self.records = {key: change for key, change in self.records.items() if key[0] != table}
        self.incarnation[table] = incarnation
        self.count[table] = 1
        return f"{incarnation}:1"

    def commit(self, table: str, keys: list[tuple[str, int]], delta_file: str | None = None) -> str:
        token = self._next(table)
        self.records[(table, token)] = EpochChange(
            table=table, token=token, rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys], delta_file=delta_file
        )
        return token

    def clear(self, table: str, prefixes: list[dict[str, str]], delta_file: str) -> str:
        """a key-prefix delete's record, naming its delta file (decision 23)."""
        token = self._next(table)
        self.records[(table, token)] = EpochChange(
            table=table, token=token, whole_table=True, prefixes=prefixes, delta_file=delta_file
        )
        return token

    def unfiled(self, table: str, prefixes: list[dict[str, str]]) -> str:
        """an older writer's record of a load's key prefixes, naming no delta file."""
        token = self._next(table)
        self.records[(table, token)] = EpochChange(table=table, token=token, whole_table=True, prefixes=prefixes)
        return token

    def reset(self, table: str) -> str:
        token = self._next(table)
        self.records[(table, token)] = EpochChange(table=table, token=token, whole_table=True, reason=RESET_REASON)
        return token

    def intent(self, table: str, prefixes: list[dict[str, str]], delta_file: str, writer: str) -> str:
        """a load's intent record: its file named unconfirmed on its prefixes before its first commit, beside the
        loading writer's beat key (``EpochChange.unconfirmed_writer``)."""
        token = self._next(table)
        self.records[(table, token)] = EpochChange(
            table=table,
            token=token,
            whole_table=True,
            prefixes=prefixes,
            delta_file=delta_file,
            delta_file_unconfirmed=True,
            unconfirmed_writer=writer,
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        if int(token.rpartition(":")[2]) < self.front.get(table_name, 0):
            return None
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        low = int(after.rpartition(":")[2])
        if after.rpartition(":")[0] == upto.rpartition(":")[0] and self.front.get(table_name, 0) > low + 1:
            incarnation = after.rpartition(":")[0]
            return EpochWalk(changes=(), complete=False, first_missing=f"{incarnation}:{low + 1}", reason="aged_out")
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record, settled: each scope's epoch. ``on_read`` (its read's number, a call) runs a call at that
    read, before it answers: a commit landing between a pass's two reads of the stamp."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {"state:VA": 1, "state:IL": 1}
        self.reads = 0
        self.on_read: tuple[int, Callable[[], None]] | None = None

    async def settled(self) -> Any:
        self.reads += 1
        if self.on_read is not None and self.on_read[0] == self.reads:
            self.on_read[1]()
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


def _part_rows(rows: list[tuple[str, int, int]], epoch: int | None = None) -> Any:
    """a part's rows; with ``epoch``, an ``epoch`` column holding it for every row, as a fold's columns carry the row
    epoch the fold held (not known exact: the first one it saw of a key, before 2026-12-05)."""
    return pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
            **({} if epoch is None else {"epoch": pa.array([epoch] * len(rows), pa.int64())}),
        }
    )


def _entry(
    volume: Path, table: str, rows: list[tuple[str, int, int]], version: str, epoch: int | None = None
) -> FullTable:
    """the table's entry in a full: a part a state, each at ``version``; with ``epoch``, each part in a fold's columns
    carrying it as every row's row epoch."""
    parts = tuple(
        write_full_part(volume, table, f"state:{state}", _part_rows([r for r in rows if r[0] == state], epoch), version)
        for state in sorted({r[0] for r in rows})
    )
    return FullTable(version=version, parts=parts)


class _World:
    def __init__(
        self,
        volume: Path,
        *,
        beats: CopyBeats | None = None,
        fulls: VolumeFulls | None = None,
        recreate: Any = None,
        shared: bool = False,
        stamped: bool = False,
    ) -> None:
        """``shared``: the copy is the copy's worker backend (``copy_stages.SharedCopyStages``: each change applied in
        its apply worker, a reload staged in its reload worker), not the in-process DuckDB published as shared Arrow.
        ``stamped``: ``results`` is held with its rows' row epoch, each write of it stamping its rows in L3 and in its
        delta file with a rising epoch (:attr:`stamps`), as a versioned table's writer does."""
        self.volume = volume
        self.stamped = stamped
        #: the row epoch of the last write of ``results`` (a stamped world's)
        self.stamps = 1000
        self.l3, self.log, self.lock = _L3(stamped=stamped), _Log(), _Scopes()
        tables = [_followed(_RESET, stamped=stamped), _followed(_OTHER), _followed(_PLAIN)]
        self.shared: SharedCopy | None = None
        self.backend: Any
        self.published: Any
        if shared:
            self.shared = SharedCopy(tables)
            self.backend = self.published = self.shared.copy
            queries = self.shared.queries
        else:
            self.backend = DuckDBBackend()
            _OPENED.append(self.backend.reset)
            self.backend.initialize(_metadata(stamped=stamped))
            self.published = PublishedCopy(self.backend)
            queries = self.published.queries
        self.registry = CollectionRegistry()
        for name in (_RESET, _OTHER, _PLAIN):
            self.registry.follow_generation(name)
        self.follower = CopyFollower(
            self.registry,
            tables,
            self.published,
            self.l3,
            settled=self.lock.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50,
            stamp_table="scope_epochs",
            fulls=fulls
            or VolumeFulls(volume, [_followed(_RESET, stamped=stamped), _followed(_OTHER)], poll_seconds=0.01),
            beats=beats,
            recreate=recreate,
            file_poll_seconds=0.01 if recreate is not None else None,
            drift_workers=COPY_WORKERS,
            queries=queries,
        )
        self.writes = 0

    async def started(self) -> None:
        """L3 and the writer's first full at inc:1; the copy starts from it (``plain`` read whole, a cold start)."""
        rows = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
        for name in (_RESET, _OTHER, _PLAIN):
            self.l3.put(name, rows, 3 if self.stamped and name == _RESET else None)
        # stamped: ``results``' parts in the fold's columns, the row epoch the fold held among them (3)
        publish_full_manifest(
            self.volume,
            term=1,
            tables={
                name: _entry(self.volume, name, rows, "inc:1", 3 if self.stamped and name == _RESET else None)
                for name in _OPTED
            },
        )
        await self.follower.start()
        assert await self.follower.catch_up()
        assert self.same()
        self.l3.statements = dict.fromkeys(self.l3.statements, 0)

    def write(self, table: str, rows: list[tuple[str, int, int]]) -> None:
        """a commit: L3 changed, and for an opted-in table its delta file saved before the record names it. In a
        stamped world a write of ``results`` stamps its rows with the next row epoch, in L3 and in the file's rows,
        never in the columns its write sets (the row epoch is immutable on a versioned table: no write's set names it)."""
        epoch = None
        if self.stamped and table == _RESET:
            self.stamps += 1
            epoch = self.stamps
        self.l3.put(table, rows, epoch)
        delta_file = None
        if table in _OPTED:
            self.writes += 1
            types = _STAMPED_TYPES if epoch is not None else _TYPES
            delta = TableDelta(name=table, types=types, key=_KEY)
            stamp = {} if epoch is None else {"epoch": epoch}
            delta.rows([{**dict(zip(_NAMES, row, strict=True)), **stamp} for row in rows], list(_NAMES))
            delta_file = write_delta_file(self.volume, delta, f"w{self.writes}")
        self.log.commit(table, [(r[0], r[1]) for r in rows], delta_file=delta_file)
        self.lock.commit(*{f"state:{r[0]}" for r in rows})

    def clear(self, table: str, state: str) -> str:
        """a delete of one state's rows (a key prefix): L3's rows of it gone, its delta file saved before the record
        names it; the record's epoch."""
        self.writes += 1
        delta = TableDelta(name=table, types=_TYPES, key=_KEY)
        delta.clears([{"state": state}])
        delta_file = write_delta_file(self.volume, delta, f"w{self.writes}")
        self.l3.db.execute(f"DELETE FROM {table} WHERE state = ?", [state])  # noqa: S608
        token = self.log.clear(table, [{"state": state}], delta_file)
        self.lock.commit(f"state:{state}")
        return token

    def copy(self, table: str) -> list[tuple[Any, ...]]:
        if self.shared is not None:
            return copy_rows(self.shared.store, table, _NAMES)
        with self.backend.read_snapshot() as cursor:
            return sorted(cursor.execute(f"SELECT {', '.join(_NAMES)} FROM {table}").fetchall())  # noqa: S608

    def same(self, *tables: str) -> bool:
        return all(self.copy(name) == self.l3.held(name) for name in tables or (_RESET, _OTHER, _PLAIN))

    def epochs(self) -> dict[tuple[str, int], int | None]:
        """each key of ``results`` the copy holds and the row epoch it holds it at (a stamped world's)."""
        if self.shared is not None:
            held = copy_rows(self.shared.store, _RESET, ("state", "geo_id", "epoch"))
        else:
            with self.backend.read_snapshot() as cursor:
                held = cursor.execute(f"SELECT state, geo_id, epoch FROM {_RESET}").fetchall()  # noqa: S608
        return {(state, geo): epoch for state, geo, epoch in held}

    async def reloaded(self, table: str) -> None:
        for _ in range(500):
            if table not in self.follower.status().waiting_for_full:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"{table} was never reloaded: {self.follower.status().waiting_for_full}")


def _too_big(
    world: _World, table: str, rows: list[tuple[str, int, int]], gone: list[tuple[str, int]], scopes: Any
) -> str:
    """a commit too big to list (decision 21): L3 changed, its record keys unknown naming its delta file, which is not
    on the volume (a fold that deletes took it, or it was lost), and the scopes its writer named; its epoch."""
    world.l3.put(table, rows)
    for key in gone:
        world.l3.db.execute(f"DELETE FROM {table} WHERE state = ? AND geo_id = ?", list(key))  # noqa: S608
    world.log.count[table] += 1
    token = f"{world.log.incarnation[table]}:{world.log.count[table]}"
    world.log.records[(table, token)] = EpochChange(
        table=table,
        token=token,
        keys_unknown=True,
        noted_between=(datetime.now(UTC), datetime.now(UTC)),
        delta_file=f"{table}/gone{world.log.count[table]}.arrow",
        scopes=scopes,
    )
    world.lock.commit(*{f"state:{row[0]}" for row in rows}, *{f"state:{key[0]}" for key in gone})
    return token


def _parts_read(monkeypatch: pytest.MonkeyPatch, world: _World) -> list[str | None]:
    """the state of every full's part a reload or start loads off the volume, in order: read in the serving process
    (the in-process copy), or handed by its file to the apply worker, which reads it there (the worker backend, 0.96.2:
    as ``VolumeFulls.stage`` asks of it), its state named by the part's own metadata."""
    read: list[str | None] = []
    real = volume_fulls.read_full_part

    def reading(root: Path, part: FullPart) -> Any:
        read.append(part.scope)
        return real(root, part)

    monkeypatch.setattr(volume_fulls, "read_full_part", reading)
    if hasattr(world.backend, "stage_part_file"):
        stage_part_file = world.backend.stage_part_file

        def handing(stage: str, table: str, path: Path, **kwargs: Any) -> int:
            metadata = read_volume_file(path).schema.metadata or {}
            read.append(metadata[b"threetears.full.scope"].decode())
            return int(stage_part_file(stage, table, path, **kwargs))

        monkeypatch.setattr(world.backend, "stage_part_file", handing)
    return read


async def _covered(table: str, file: str, epoch: str) -> str:
    """the writer's answer for a file a fold that deletes took: the current full covers it (decision 54)."""
    return "covered"


async def _held_past_a_gone_file(
    world: _World, scopes: Any, read: list[str | None]
) -> tuple[str, list[tuple[str, int, int]]]:
    """the copy started; a commit too big to list changes VA and IL keeps, its file gone; then, while the table waits,
    a VA write the full will hold, an IL write and a VA write it will not. The writer's full at the first VA write:
    VA as L3 held it then, IL as at the start (its later write is not in it), every part at that version. Returns the
    lost commit's epoch and the full's VA rows. ``read`` (:func:`_parts_read`) is emptied once the copy started."""
    await world.started()
    read.clear()
    epoch = _too_big(world, _RESET, [("VA", 0, 300), ("VA", 1, 301), ("VA", 9, 309)], [("VA", 3)], scopes)
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    world.write(_RESET, [("VA", 2, 302)])
    assert await world.follower.catch_up()
    covered_at = f"inc:{world.log.count[_RESET]}"
    va = [row for row in world.l3.held(_RESET) if row[0] == "VA"]
    il = [row for row in world.l3.held(_RESET) if row[0] == "IL"]
    world.write(_RESET, [("IL", 2, 402)])
    world.write(_RESET, [("VA", 1, 501)])
    assert await world.follower.catch_up()
    parts = tuple(
        write_full_part(world.volume, _RESET, f"state:{state}", _part_rows(rows), covered_at)
        for state, rows in (("IL", il), ("VA", va))
    )
    publish_full_manifest(
        world.volume,
        term=2,
        tables={
            _RESET: FullTable(version=covered_at, parts=parts),
            _OTHER: _entry(world.volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    return epoch, va


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_gone_covered_file_reloads_only_its_commits_states_from_the_full_and_reads_no_l3(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if a copy finding a covered delta file gone (the writer answers ``covered``: a fold that deletes took it,
    decision 54) reloads the whole table from the full, reads L3, or stops serving: its commit's record named every
    state it wrote (VA, marked complete), so only VA's part is loaded (decision 54 (c)). VA's rows the copy held and
    the full does not leave; the VA change heard while it waited that the part holds is not applied over it, while
    the later VA change and the IL change apply from their files, ending equal to L3 with no file still waited for."""
    world = _World(_volume, recreate=_covered, shared=shared)
    read = _parts_read(monkeypatch, world)
    await _held_past_a_gone_file(world, ["state:VA", EVERY_STATE_NAMED], read)

    await world.reloaded(_RESET)
    assert await world.follower.catch_up()

    assert read == ["state:VA"], "only the commit's state's part is read off the volume"
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    status = world.follower.status()
    assert _RESET not in status.waiting_for_file and _RESET not in status.waiting_for_full
    assert status.full_reach == {}
    world.follower.stop()


async def test_a_lost_file_of_a_commit_too_big_to_list_reloads_only_its_named_states_from_the_recovered_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy whose commit too big to list lost its file (the writer recovers it, decision 28) reloads the
    whole table from the writer's full: the record named VA complete, so VA's part alone is loaded."""
    world = _World(_volume)
    read = _parts_read(monkeypatch, world)
    await _held_past_a_gone_file(world, ["state:VA", EVERY_STATE_NAMED], read)

    await world.reloaded(_RESET)
    assert await world.follower.catch_up()

    assert read == ["state:VA"]
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert _RESET not in world.follower.status().waiting_for_file
    world.follower.stop()


async def test_a_gone_files_record_whose_states_are_not_known_complete_reloads_the_whole_table(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy reloads only the states a record names when the record does not mark them every state its
    commit wrote: such a record (an older writer's, a table declaring no state scope) may name a strict subset, and
    the copy would keep the old rows of a state it missed. Every part is loaded, and the copy ends equal to L3."""
    world = _World(_volume, recreate=_covered)
    read = _parts_read(monkeypatch, world)
    await _held_past_a_gone_file(world, ["state:VA"], read)

    await world.reloaded(_RESET)
    assert await world.follower.catch_up()

    assert sorted(read, key=str) == ["state:IL", "state:VA"]
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_failed_swap_of_some_states_leaves_the_copy_as_it_was_and_drops_both_its_stages(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reload of some states whose swap fails changes the copy, or leaves either of its stages behind: the
    keys it staged (the copy's keys of the states, which leave) as well as its rows (once only the rows were dropped).
    Looked for again, the reload then applies."""
    world = _World(_volume, recreate=_covered)
    await _held_past_a_gone_file(world, ["state:VA", EVERY_STATE_NAMED], [])
    held = world.copy(_RESET)
    real_apply, real_drop = world.backend.apply_staged, world.backend.drop_stage
    failed: list[Any] = []
    dropped: list[str] = []
    release = threading.Event()

    def apply(changes: Any, **kwargs: Any) -> int:
        if any(is_reload_stage(change.rows) for change in changes):
            if not failed:
                failed.append(list(changes))
                raise RuntimeError("the swap failed")
            release.wait(5)
        return int(real_apply(changes, **kwargs))

    def drop(*stages: str) -> None:
        if failed and not dropped:
            # the first drop after the failed swap: its own, before the reload is looked for again
            dropped.extend(stages)
        real_drop(*stages)

    monkeypatch.setattr(world.backend, "apply_staged", apply)
    monkeypatch.setattr(world.backend, "drop_stage", drop)
    for _ in range(500):
        if failed and dropped:
            break
        await asyncio.sleep(0.01)
    try:
        assert failed, "the reload never swapped"
        change = failed[0][0]
        assert change.keys is not None and not change.whole, "a reload of some states stages the keys that leave"
        assert {change.keys, change.rows} <= set(dropped), "both of the failed swap's stages are dropped"
        assert world.copy(_RESET) == held
        assert _RESET in world.follower.status().waiting_for_full
    finally:
        release.set()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    world.follower.stop()


async def test_a_table_whose_full_is_not_split_by_state_is_reloaded_whole(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy whose wait names a covered file's states complete fails, or loads nothing, when the full holds
    the table as one part of no state (StatesNotSplitError): it reloads the table whole, as before, and ends equal to
    L3."""
    world = _World(_volume, recreate=_covered)
    await world.started()
    _too_big(world, _RESET, [("VA", 0, 300)], [], ["state:VA", EVERY_STATE_NAMED])
    await world.follower.catch_up()
    version = f"inc:{world.log.count[_RESET]}"
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: FullTable(
                version=version,
                parts=(write_full_part(_volume, _RESET, None, _part_rows(world.l3.held(_RESET)), version),),
            ),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    read = _parts_read(monkeypatch, world)

    await world.reloaded(_RESET)
    assert await world.follower.catch_up()

    assert read == [None]
    assert world.same()
    assert _RESET not in world.follower.status().waiting_for_file
    world.follower.stop()


class _BeatSeenFulls(VolumeFulls):
    """the volume's fulls, reading the copies' beats as the copy stages its first: what the fold sees while it loads."""

    def __init__(self, volume: Path, reader: CopyBeats) -> None:
        super().__init__(volume, [_followed(_RESET), _followed(_OTHER)], poll_seconds=0.01)
        self.reader = reader
        self.seen: list[str] = []

    async def stage(self, *args: Any, **kwargs: Any) -> Any:
        if not self.seen:
            self.seen.append((await self.reader.positions()).judge(_OTHER, "inc:1"))
        return await super().stage(*args, **kwargs)


async def test_a_copy_with_a_beat_says_starting_while_it_loads_then_beats_its_marks_and_deletes_it_when_it_ends(
    _volume: Path,
) -> None:
    """Flips if a copy given a beat (a writer whose fold deletes its delta files, decision 54) loads anything before it
    registers ``starting`` (the fold would delete files the loading copy needs), does not beat the marks it holds once
    started and again after a change it applies, or leaves its beat behind when its run ends (the fold would keep
    every file until the recovery's stale time)."""
    nats = FakeNatsClient()
    reader = CopyBeats(KVLease(nats, pod_id="reports"))
    fulls = _BeatSeenFulls(_volume, reader)
    world = _World(_volume, beats=CopyBeats(KVLease(nats, pod_id="reports"), copy_id="copy-a"), fulls=fulls)

    async def beat_of(table: str, epoch: str) -> None:
        for _ in range(500):
            beats = (await reader.positions()).beats
            if beats and not beats[0].starting and beats[0].epochs.get(table) == epoch:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"no beat of {table} at {epoch}: {(await reader.positions()).beats}")

    await world.started()
    assert fulls.seen == ["starting"], "the copy loaded its full before its starting beat was put"
    await beat_of(_OTHER, "inc:1")
    run = asyncio.create_task(world.follower.run())
    world.write(_OTHER, [("VA", 0, 77)])
    world.follower.poke()
    await beat_of(_OTHER, f"inc:{world.log.count[_OTHER]}")
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    assert (await reader.positions()).beats == (), "a copy's run ended and its beat is still there"


_AFTER_RESET = [("VA", i, 100 + i) for i in range(3)] + [("TX", 1, 500)]


@pytest.mark.parametrize("stamped", [False, True], ids=["no_epoch", "holding_the_row_epoch"])
@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_running_copy_hearing_a_reset_of_an_opted_in_table_reads_no_l3_and_reloads_it_from_the_full(
    _volume: Path, shared: bool, stamped: bool
) -> None:
    """Flips if a running copy reads an opted-in table from L3 when it hears the table reset (the old ``_on_reset``
    read it whole from L3: decisions 12 and 14 say the writer rebuilds it once and copies wait); if it takes the full
    from before the reset; if it stops following the other tables while it waits; or if, once the writer publishes the
    reset table's full, it does not reload that table alone from it and apply the later deltas from their files,
    ending equal to L3. On the worker backend the reload stages in its reload worker and publishes through its apply
    lane (``SharedCopyStages.prepare_staged``).

    A copy holding the row epoch (2026-12-05): a full whose parts carry the fold's row epoch (the fold's columns)
    loads every row's epoch null, at the start and at the reload, because the fold's epoch is not known exact (it kept
    a key's first one until 2026-12-05, and a part carries it forward); a key a later file wrote holds that file's
    epoch. A part with no ``epoch`` column at all (a store piece written before the copy held it) is
    ``test_volume_full_store_schema.py``'s."""
    world = _World(_volume, shared=shared, stamped=stamped)
    await world.started()
    if stamped:
        assert set(world.epochs().values()) == {None}, "a part's fold epoch loaded as if it were exact"
    old = world.copy(_RESET)
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    await world.follower.catch_up()
    # the reset heard: nothing read L3, the table waits for its full, and the copy serves it as it held it
    assert world.l3.statements[_RESET] == 0
    assert _RESET in world.follower.status().waiting_for_full
    assert world.copy(_RESET) == old
    await asyncio.sleep(0.05)  # several looks at the volume: the full from before the reset is not taken
    assert "from before the reset at " + reset_at in world.follower.status().waiting_for_full[_RESET]
    assert world.copy(_RESET) == old
    # writes go on: the other table is followed, and the reset table's change waits for its full
    world.write(_OTHER, [("VA", 0, 77), ("IL", 9, 9)])
    world.write(_RESET, [("VA", 1, 222)])
    assert await world.follower.catch_up()
    assert world.same(_OTHER, _PLAIN)
    assert world.copy(_RESET) == old
    # the writer's rebuild, at the reset: L3 as the reset left it, before the later write; stamped, its parts in the
    # fold's columns carrying an epoch the fold held (7, below the later write's)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at, 7 if stamped else None),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert ("VA", 1, 222) in world.copy(_RESET)
    if stamped:
        # the later write's file row carries its own epoch; every row the full loaded is of an unknown epoch
        expected = {(state, geo): None for state, geo, _ in _AFTER_RESET}
        assert world.epochs() == {**expected, ("VA", 1): world.stamps}
    assert world.l3.statements[_RESET] == 0
    assert world.l3.statements[_OTHER] == 0
    assert world.registry.generation_marks.recorded(_RESET) == f"inc:{world.log.count[_RESET]}"
    if world.shared is not None:
        # the reload staged in the reload worker and published through the apply lane, once
        assert world.shared.copy.reloads.status().reloads == 1


async def test_a_table_waiting_for_a_file_holds_changes_up_to_its_cap_then_waits_for_the_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table waiting for a delta file holds every change heard meanwhile with no bound (each about 400 bytes,
    with no end if the file never comes), if the held count is not on its gauge, or if past the cap it reads anything
    from L3 rather than waiting for the writer's next full: past the cap it forgets what it held and the file, reloads
    from the full at or past the newest epoch heard, and ends equal to L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 6)
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    (_volume / lost).unlink()
    await world.follower.catch_up()
    assert lost in world.follower.status().waiting_for_file[_RESET]

    def held() -> float:
        return REGISTRY.get_sample_value("copy_follower_held_while_waiting_changes", {"table": _RESET}) or 0.0

    for geo in range(1, 7):
        world.write(_RESET, [("VA", geo, 900 + geo)])
        await world.follower.catch_up()
    assert held() == 6
    assert _RESET in world.follower.status().waiting_for_file

    world.write(_RESET, [("VA", 7, 907)])
    await world.follower.catch_up()
    assert held() == 0, "past the cap nothing is held"
    assert _RESET not in world.follower.status().waiting_for_file
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET]

    newest = f"inc:{world.log.count[_RESET]}"
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(
                _volume, _RESET, [(state, geo, votes) for state, geo, votes in world.l3.held(_RESET)], newest
            )
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_a_full_holding_the_table_from_before_the_reset_is_not_taken(_volume: Path) -> None:
    """Flips if a waiting copy takes a full that holds the reset table at a generation before the reset (it would load
    the table the reset replaced): a newer manifest naming an older version of the table is waited past."""
    world = _World(_volume)
    await world.started()
    old = world.copy(_RESET)
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    # a newer manifest (term 2), the reset table in it still at the version before the reset
    publish_full_manifest(
        _volume, term=2, tables={name: _entry(_volume, name, world.l3.held(_OTHER), "inc:1") for name in _OPTED}
    )
    await asyncio.sleep(0.05)
    assert "from before the reset" in world.follower.status().waiting_for_full[_RESET]
    assert world.copy(_RESET) == old
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), "inc:1"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_a_schema_change_of_an_opted_in_table_waits_for_its_full_and_reads_no_l3(_volume: Path) -> None:
    """Flips if a schema change of an opted-in table reads it whole from L3 instead of waiting for the writer's
    rebuild, as a reset does; or if, told no generation for it, the copy takes a full holding the table at a
    generation it had already heard (from before the change)."""
    world = _World(_volume)
    await world.started()
    old = world.copy(_RESET)
    world.l3.reset(_RESET, _AFTER_RESET)
    world.follower.schema_changed(_RESET)
    assert await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    await asyncio.sleep(0.05)  # several looks: the full at inc:1, heard before the change, is not taken
    assert world.copy(_RESET) == old
    # the recreated table's first write, then the writer's rebuild of it
    world.write(_RESET, [("VA", 1, 222)])
    assert await world.follower.catch_up()
    assert world.copy(_RESET) == old
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), f"inc:{world.log.count[_RESET]}"),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), "inc:1"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0


async def test_a_table_not_opted_in_still_reads_l3_whole_on_a_reset(_volume: Path) -> None:
    """Flips if a table that does not opt in to delta files stops being read again whole from L3 on a reset (its one
    way back), or waits for a full it never has."""
    world = _World(_volume)
    await world.started()
    world.l3.reset(_PLAIN, _AFTER_RESET)
    world.log.reset(_PLAIN)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    assert await world.follower.catch_up()
    assert _PLAIN not in world.follower.status().waiting_for_full
    assert world.same(_PLAIN)
    assert world.l3.statements[_PLAIN] >= 1
    assert world.l3.statements[_RESET] == 0


async def test_a_cleared_prefix_heard_while_a_reset_table_waits_is_held_for_its_full(_volume: Path) -> None:
    """Flips if a cleared prefix of an opted-in table (a slice delete's file) queued before a reset survives it (its
    keys would be named over the full, clearing the reset table's rows of that state), or if one heard while the table
    waits for its full is lost instead of held and applied over the full once it is reloaded: either way the copy then
    differs from L3."""
    world = _World(_volume)
    await world.started()
    world.clear(_RESET, "IL")
    reset_rows = [("VA", 0, 100), ("VA", 1, 101), ("IL", 7, 700)]
    world.l3.reset(_RESET, reset_rows)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    # a delete of VA while the table waits: held, never named against the old copy
    world.clear(_RESET, "VA")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, reset_rows, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(_RESET), "a clear from before the reset was applied over the full, or the later one was lost"
    assert world.l3.statements[_RESET] == 0


async def test_a_copy_whose_log_was_replaced_reads_no_l3_and_reloads_the_table_from_the_recovered_full(
    _volume: Path,
) -> None:
    """Flips if a copy that finds an opted-in table's epoch log replaced under a new incarnation (every NATS replica
    lost) stops following the other tables, reads the table from L3 (by the change notes or whole), takes a full from
    before the loss, or does not reload the table from the writer's recovered full and walk the new log from it, ending
    equal to L3 (decision 28 of the delta-files design)."""
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    held = world.copy(_RESET)
    # the log is lost while a commit lands: L3 changed, its delta file left on the volume, no record of it anywhere
    world.l3.put(_RESET, [("IL", 2, 222)])
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    # nothing read L3; the table waits for the writer's recovery and is served as it was held
    assert world.l3.statements[_RESET] == 0
    assert _RESET in world.follower.status().waiting_for_full
    assert _RESET not in world.follower.status().behind
    assert world.copy(_RESET) == held
    await asyncio.sleep(0.05)  # several looks: the full from before the loss is never taken
    assert "incarnation new" in world.follower.status().waiting_for_full[_RESET]
    assert world.copy(_RESET) == held
    # every other table keeps being followed meanwhile
    world.write(_OTHER, [("VA", 0, 77), ("IL", 9, 9)])
    assert await world.follower.catch_up()
    assert world.same(_OTHER, _PLAIN)
    # the writer's recovery: the kept full and one recovery delta, published at the new log's generation; then a commit
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), recovered_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    world.write(_RESET, [("VA", 3, 333)])
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert world.l3.statements[_OTHER] == 0
    assert world.registry.generation_marks.recorded(_RESET) == f"new:{world.log.count[_RESET]}"


class _FullAsks:
    """the writer's side as a copy asks it: each ask for a table's full recorded and answered ``present``."""

    def __init__(self) -> None:
        self.fulls: list[str] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        return "pending"

    async def full(self, table: str) -> str:
        self.fulls.append(table)
        return "present"


async def test_a_copy_that_cannot_walk_a_tables_log_asks_the_writer_once_to_recover_it(_volume: Path) -> None:
    """Flips if a copy waiting for the writer's recovered full of a table whose epoch log it cannot walk (aged_out, a
    record missing, the log replaced) never asks the writer, so the recovery waits for the writer's quiet pass (dev
    2026-12-02: ~19 min), or asks at every look rather than once a wait. Nothing read from L3."""
    asks = _FullAsks()
    world = _World(_volume, recreate=asks)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    for _ in range(500):
        if asks.fulls:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)  # several more looks
    assert asks.fulls == [_RESET], "asked once a wait"
    assert world.l3.statements[_RESET] == 0


class _UnknownFullAnswers(_FullAsks):
    """a copy's ask for a table's full answered in words this version does not know (a newer writer's, or a product's
    requester's own), detail after them."""

    async def full(self, table: str) -> str:
        self.fulls.append(table)
        return "rebuilding from L3: 1 of 2 tables read"


async def test_a_full_ask_is_counted_by_its_typed_outcome_never_by_the_answers_text(_volume: Path) -> None:
    """Flips if ``copy_follower_full_requests_total`` is labelled by the answer's text before its first colon (a
    label set as open as the words a requester may answer) rather than by its typed outcome
    (``recreate_answers.RecreateOutcome``): an answer this version does not know is ``unrecognised``, never a label of
    its own."""

    def counted(outcome: str) -> float:
        sample = REGISTRY.get_sample_value("copy_follower_full_requests_total", {"table": _RESET, "outcome": outcome})
        return sample or 0.0

    unrecognised, made_up = counted("unrecognised"), counted("rebuilding from L3")
    asks = _UnknownFullAnswers()
    world = _World(_volume, recreate=asks)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    for _ in range(500):
        if asks.fulls:
            break
        await asyncio.sleep(0.01)
    assert asks.fulls == [_RESET]
    assert counted("unrecognised") - unrecognised == 1, "an answer this version does not know was not unrecognised"
    assert counted("rebuilding from L3") - made_up == 0, "the answer's text was made a label"


async def test_a_copy_missing_a_record_waits_for_the_recovered_full_and_applies_no_change_it_holds(
    _volume: Path,
) -> None:
    """Flips if a copy whose walk of an opted-in table meets a record the log no longer holds reads L3 or stops
    following the other tables; takes a full no newer than its mark; or, reloading from the recovered full, applies
    again a change it heard before the loss that the full already holds (an older value over the full's newer one)."""
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    # a second commit to the same row, its record lost: the walk applies the first and stops at the hole
    world.write(_RESET, [("VA", 1, 112)])
    lost = f"inc:{world.log.count[_RESET]}"
    del world.log.records[(_RESET, lost)]
    await world.follower.catch_up()
    assert world.l3.statements[_RESET] == 0
    assert _RESET in world.follower.status().waiting_for_full
    publish_full_manifest(  # a full at the mark, from before the hole: never taken
        _volume,
        term=2,
        tables={name: _entry(_volume, name, world.l3.held(name), "inc:1") for name in _OPTED},
    )
    world.write(_OTHER, [("IL", 9, 9)])
    assert await world.follower.catch_up()
    assert world.same(_OTHER, _PLAIN)
    await asyncio.sleep(0.05)
    assert _RESET in world.follower.status().waiting_for_full
    # the writer's recovery, at the generation past the hole
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), lost),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    world.write(_RESET, [("IL", 3, 333)])
    assert await world.follower.catch_up()
    assert world.same()
    assert ("VA", 1, 112) in world.copy(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_a_copy_waiting_after_a_missing_record_whose_log_is_then_replaced_takes_the_new_logs_recovered_full(
    _volume: Path,
) -> None:
    """Flips if a table waiting for the writer's recovered full after its walk met a missing record keeps waiting for a
    full under the lost log's incarnation once that log is replaced: the wait went on under the old incarnation, so the
    writer's recovered full under the new one was "not yet under incarnation inc" for ever and the copy served its old
    rows (seen 2026-12-05). The recovered full of the new log ends the wait, and the copy ends equal to L3, reading
    nothing from L3."""
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    world.write(_RESET, [("VA", 1, 112)])
    del world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")]
    await world.follower.catch_up()
    assert world.registry.behind_reason(_RESET) == "record_missing"
    await _says_waiting(world, "from before the lost epoch log at inc:2")
    # the log then lost for good: replaced under a new incarnation
    world.l3.put(_RESET, [("IL", 2, 222)])
    world.lock.commit("state:IL")
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert world.registry.behind_reason(_RESET) == "replaced"
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), recovered_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert _RESET not in world.follower.status().waiting_for_full
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_reset_table_waiting_for_its_full_whose_log_is_then_replaced_takes_the_new_logs_recovered_full(
    _volume: Path,
) -> None:
    """Flips if a reset table waiting for its full at the reset keeps that bar once its log is replaced: every full
    the writer then publishes is under the new incarnation, "of another incarnation than the reset", so the table
    waited for ever (seen 2026-12-05). The recovered full of the new log ends the wait, reading nothing from L3."""
    world = _World(_volume)
    await world.started()
    world.l3.reset(_RESET, _AFTER_RESET)
    world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL")
    await world.follower.catch_up()
    await _says_waiting(world, "reset")
    world.l3.put(_RESET, [("IL", 2, 222)])
    world.lock.commit("state:IL")
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), recovered_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_table_waiting_for_some_states_whose_log_is_then_replaced_reloads_the_whole_table_once(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table waiting for some states' parts (a lost file of a commit too big to list, VA named complete)
    keeps that wait once its log is replaced: its bar under the old incarnation is never met by a full of the new one,
    and the lost log's records it never walked may touch any state (here IL). It waits for the writer's recovered full
    of the whole table, loads every state's part from it once, and ends equal to L3, reading nothing from L3."""
    world = _World(_volume)
    await world.started()
    _too_big(world, _RESET, [("VA", 0, 300)], [], ["state:VA", EVERY_STATE_NAMED])
    await world.follower.catch_up()
    assert world.follower.status().full_reach.get(_RESET) == ("state:VA",)
    # an IL change of the lost log, never walked
    world.l3.put(_RESET, [("IL", 2, 222)])
    world.lock.commit("state:IL")
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert _RESET not in world.follower.status().full_reach
    read = _parts_read(monkeypatch, world)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), recovered_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert sorted(read, key=str) == ["state:IL", "state:VA"]
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_copy_whose_walk_says_a_record_was_dropped_for_good_waits_for_the_recovered_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy whose walk of an opted-in table answers 3tears' ``record_dropped`` (the epoch log's own walk, for
    a record gone for good; ``record_missing`` now means the log moved) is not taken as a lost log: it then went to the
    change notes or stayed behind, rather than waiting for the writer's recovered full as it did when the same walk said
    ``record_missing``. Nothing read from L3."""
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    world.write(_RESET, [("VA", 1, 112)])
    del world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")]
    counted = world.log.changes_after

    async def dropped(table_name: str, after: str, upto: str) -> EpochWalk:
        walk = await counted(table_name, after, upto)
        if walk.complete:
            return walk
        return EpochWalk(changes=walk.changes, complete=False, first_missing=walk.first_missing, reason=RECORD_DROPPED)

    monkeypatch.setattr(world.log, "changes_after", dropped)
    await world.follower.catch_up()
    assert world.registry.behind_reason(_RESET) == RECORD_DROPPED
    assert _RESET in world.follower.status().waiting_for_full
    assert world.l3.statements[_RESET] == 0


# --- a waiting table whose reach is not named never blanks the site (Pace, 2026-12-01) --------------------------------
#
# 0.96.1 held every scope of the label while a table waited for a full it could not name the states of (a reset, a
# lost log): the reports site's label held all 1,261 scopes and every report answered empty (cobalt prod 09:23-09:43
# 2026-12-01, ``result_snapshots_by_id`` waiting). Pace's standing rule: stale is OK, missing is a P0. Such a wait now
# keeps the copy serving the table's rows as it holds them, its own mark where it was, and every other table's scopes
# labelled current.


def _current_with(world: _World, rows: list[tuple[Any, ...]]) -> None:
    """the copy's label is the writer's stamp, no scope held, and the waiting table answers ``rows``: its last rows."""
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp), f"labelled {stamp!r}: a waiting table of unnamed reach held scopes"
    assert stamp.epochs == world.lock.epochs
    assert world.copy(_RESET) == rows


async def test_a_table_waiting_for_its_full_after_a_reset_keeps_serving_its_rows_and_holds_no_scope(
    _volume: Path,
) -> None:
    """Flips if, while a reset table waits for its full (its reach not named), the copy's label holds every scope
    (0.96.1: the site blank) or the table's rows stop answering: the copy serves them as it held them, every other
    table's scopes current. Once the full is reloaded the table is the writer's again."""
    world = _World(_volume)
    await world.started()
    before = world.copy(_RESET)
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL")
    await world.follower.catch_up()
    world.write(_OTHER, [("IL", 9, 9)])
    assert await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    assert world.same(_OTHER, _PLAIN)
    _current_with(world, before)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    world.lock.commit("state:IL")
    assert await world.follower.catch_up()
    assert world.same()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) and stamp.epochs == world.lock.epochs


async def test_a_table_waiting_for_the_writers_recovery_of_a_lost_log_keeps_serving_its_rows_and_holds_no_scope(
    _volume: Path,
) -> None:
    """Flips if, while a table whose log was lost waits for the writer's recovered full (decision 28; its reach not
    named), the copy's label holds every scope or the table's last rows stop answering."""
    world = _World(_volume)
    await world.started()
    before = world.copy(_RESET)
    world.l3.put(_RESET, [("IL", 2, 222)])
    world.lock.commit("state:IL")
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    world.write(_OTHER, [("VA", 0, 77)])
    assert await world.follower.catch_up()
    assert world.same(_OTHER, _PLAIN)
    _current_with(world, before)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), recovered_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) and stamp.epochs == world.lock.epochs


class _AnswersByFile:
    """the writer's side as a copy asks it for a file: :attr:`answers` names each file's answer, ``pending`` for any
    other; its ask for a table's full answered ``recovering``."""

    def __init__(self) -> None:
        self.answers: dict[str, str] = {}

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        return self.answers.get(file, "pending")

    async def full(self, table: str) -> str:
        return "recovering"


async def _heard_ahead_of_the_mark(world: _World, rows: list[tuple[str, int, int]]) -> None:
    """a commit to ``results`` the copy hears as pushed (``CollectionRegistry.apply_epoch_change``), ahead of the walk
    that moves the table's mark."""
    world.write(_RESET, rows)
    token = f"{world.log.incarnation[_RESET]}:{world.log.count[_RESET]}"
    await world.registry.apply_epoch_change(world.log.records[(_RESET, token)])


async def _gone_load_heard_ahead_of_the_mark(world: _World, state: str, rows: list[tuple[str, int, int]]) -> str:
    """a load replacing ``state`` of ``results`` with ``rows``: L3 changed, its record names its delta file, which is
    not on the volume; heard as pushed, ahead of the walk, so the copy's next pass waits for the file. Returns the
    file."""
    world.l3.db.execute(f"DELETE FROM {_RESET} WHERE state = ?", [state])  # noqa: S608
    world.l3.put(_RESET, rows)
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": state}])
    delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
    gone = write_delta_file(world.volume, delta, f"w{world.writes}")
    (world.volume / gone).unlink()
    token = world.log.clear(_RESET, [{"state": state}], gone)
    world.lock.commit(f"state:{state}")
    await world.registry.apply_epoch_change(world.log.records[(_RESET, token)])
    return gone


async def _says_waiting(world: _World, words: str) -> None:
    """until the status says ``results`` waits for its full in ``words``."""
    for _ in range(500):
        if words in world.follower.status().waiting_for_full.get(_RESET, ""):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never said {words!r}: {world.follower.status().waiting_for_full}")


async def _lost_log_after_a_gone_file(world: _World) -> str:
    """the copy started; a load of ``results`` heard as pushed, its delta file gone; then the log lost before the copy
    walked to the load's epoch, so its pass waits for the file (the writer answers ``pending``) and for the writer's
    recovered full under the new incarnation, its mark from before the gone file's epoch. Returns the gone file."""
    await world.started()
    gone = await _gone_load_heard_ahead_of_the_mark(world, "VA", [("VA", 1, 111)])
    world.l3.put(_RESET, [("IL", 2, 222)])
    world.lock.commit("state:IL")
    world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    await _says_waiting(world, "incarnation new")
    assert gone in world.follower.status().waiting_for_file[_RESET]
    assert world.registry.generation_marks.recorded(_RESET) == "inc:1"
    return gone


def _recovered_full(world: _World, at: str) -> None:
    """the writer's recovered full: ``results`` as L3 holds it at ``at``, under the new log."""
    publish_full_manifest(
        world.volume,
        term=2,
        tables={
            _RESET: _entry(world.volume, _RESET, world.l3.held(_RESET), at),
            _OTHER: _entry(world.volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )


async def test_a_lost_logs_wait_merged_with_an_older_files_recovering_answer_still_ends_at_the_recovered_full(
    _volume: Path,
) -> None:
    """Flips if a table waiting for the writer's recovered full after its epoch log was lost (decision 28), whose wait
    for a delta file of the lost log, at an epoch past the table's mark, is then answered ``recovering``, never takes
    the recovered full: the merged wait lost the new incarnation, so every full was judged of another incarnation than
    the file's epoch and the table waited for ever, serving its old rows (diagnosed 2026-12-05). The recovered full is
    taken, the file wait ends with it, and the copy ends equal to L3, reading nothing from L3."""
    writer = _AnswersByFile()
    world = _World(_volume, recreate=writer)
    gone = await _lost_log_after_a_gone_file(world)
    writer.answers[gone] = "recovering"
    await _says_waiting(world, "file_lost")
    _recovered_full(world, "new:1")
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    status = world.follower.status()
    assert _RESET not in status.waiting_for_full and _RESET not in status.waiting_for_file
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_lost_logs_wait_merged_with_a_new_logs_lost_file_applies_no_key_of_the_old_log_over_the_full(
    _volume: Path,
) -> None:
    """Flips if a table waiting for the writer's recovered full after its epoch log was lost, whose wait for a delta file
    of the new log is answered ``recovering``, then applies over the recovered full a change it heard at an epoch of the
    lost log (an older value over the full's newer one), or keeps waiting for a file of the lost log the full holds:
    the merged wait lost the new incarnation, so no epoch of the lost log was judged held by the full (diagnosed
    2026-12-05). The copy ends equal to L3 with no wait, reading nothing from L3."""
    writer = _AnswersByFile()
    world = _World(_volume, recreate=writer)
    await world.started()
    gone = await _gone_load_heard_ahead_of_the_mark(world, "VA", [("VA", 1, 111)])
    # a change heard after it, held while the table waits for that file: of the lost log
    await _heard_ahead_of_the_mark(world, [("VA", 2, 50)])
    world.l3.put(_RESET, [("VA", 2, 60)])
    world.lock.commit("state:VA")
    world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    await _says_waiting(world, "incarnation new")
    assert gone in world.follower.status().waiting_for_file[_RESET]
    # a load of the new log, its file gone too: the writer answers it recovering
    lost = await _gone_load_heard_ahead_of_the_mark(world, "IL", [("IL", 3, 333)])
    writer.answers[lost] = "recovering"
    await world.follower.catch_up()
    await _says_waiting(world, "file_lost")
    _recovered_full(world, f"new:{world.log.count[_RESET]}")
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert ("VA", 2, 60) in world.copy(_RESET), "a change of the lost log was applied over the full's newer value"
    assert world.same()
    status = world.follower.status()
    assert _RESET not in status.waiting_for_full and _RESET not in status.waiting_for_file
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


# --- the owner's races (decision 37) -------------------------------------------------------------------------------
#
# Each test below injects a message at an await of the work it names: a reset of the table heard while the owner
# awaits a thread, a file read or a record. Before decision 37 every such message changed the follower's state there
# and then, under the work that was still using it; now each is a message the owner judges once its work hands back.


def _reset_now(world: _World, rows: list[tuple[str, int, int]]) -> str:
    """an operator's reset of ``results``, told to the registry as its record tells it (``on_table_reset``)."""
    world.l3.reset(_RESET, rows)
    token = world.log.reset(_RESET)
    world.registry.drop_table(_RESET, reason="the test's reset", why="reset", token=token)
    return token


def _on_the_loop(call: Callable[[], Any]) -> Callable[[], Any]:
    """``call`` run on the event loop from a worker thread, the thread waiting until it ran: a message heard on the
    loop while the owner's work runs on a thread. Made on the loop."""
    loop = asyncio.get_running_loop()

    def run() -> Any:
        async def on_loop() -> Any:
            return call()

        return asyncio.run_coroutine_threadsafe(on_loop(), loop).result()

    return run


async def test_a_second_reset_heard_while_the_full_stages_raises_the_bar_and_never_leaves_the_older_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset heard while a waiting table's full stages is lost: the old reload applied the full it had
    judged, then forgot the newer reset's bar and its held changes, so the table stayed on the full from before the
    second reset for good. Now the owner judges the second reset before the apply: the staged full is dropped, the
    table waits for a full at or past the second reset, and reloads from that one, equal to L3."""
    world = _World(_volume)
    await world.started()
    first = [("VA", i, 300 + i) for i in range(3)]
    second = [("VA", i, 700 + i) for i in range(2)] + [("IL", 5, 55)]
    world.l3.reset(_RESET, first)
    first_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    stage = VolumeFulls.stage
    reset: list[str] = []

    async def staged(self: VolumeFulls, *args: Any, **kwargs: Any) -> Any:
        found = await stage(self, *args, **kwargs)
        if not reset:
            reset.append(_reset_now(world, second))  # heard while the full of the first reset staged
        return found

    monkeypatch.setattr(VolumeFulls, "stage", staged)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, first, first_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    for _ in range(500):
        if reset:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert reset, "the full was never staged"
    assert _RESET in world.follower.status().waiting_for_full, "the second reset's bar was lost"
    assert world.copy(_RESET) != first, "the full from before the second reset was applied"
    publish_full_manifest(
        _volume,
        term=3,
        tables={
            _RESET: _entry(_volume, _RESET, second, reset[0]),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0


class _SlowFull:
    """the backend's staging of ``results``' rows held on a worker thread until released: a big table's full staging.
    The loop is free meanwhile (the hold is on the staging thread), so a pass may run while it stages."""

    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        stage_rows = world.backend.stage_rows

        def staged(stage: str, table: str, rows: Any, key: Any, **kwargs: Any) -> int:
            if table == _RESET and rows.num_rows:
                self.entered.set()
                self.release.wait(timeout=30)
            return int(stage_rows(stage, table, rows, key, **kwargs))

        monkeypatch.setattr(world.backend, "stage_rows", staged)
        if hasattr(world.backend, "stage_part_file"):
            # the worker backend stages a full's part by its file (as VolumeFulls.stage asks of it, 0.96.2): held alike
            stage_part_file = world.backend.stage_part_file

            def staged_file(stage: str, table: str, path: Path, **kwargs: Any) -> int:
                if table == _RESET and kwargs.get("rows"):
                    self.entered.set()
                    self.release.wait(timeout=30)
                return int(stage_part_file(stage, table, path, **kwargs))

            monkeypatch.setattr(world.backend, "stage_part_file", staged_file)

    async def staging(self) -> None:
        for _ in range(1000):
            if self.entered.is_set():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the reset table's full never began to stage")


async def _waiting_for_full(world: _World) -> list[tuple[Any, ...]]:
    """``results`` reset and waiting for its full; the copy it serves meanwhile."""
    old = world.copy(_RESET)
    world.l3.reset(_RESET, _AFTER_RESET)
    world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    return old


def _publish_reset_full(world: _World, term: int) -> None:
    reset_at = f"inc:{world.log.count[_RESET]}"
    publish_full_manifest(
        world.volume,
        term=term,
        tables={
            _RESET: _entry(world.volume, _RESET, world.l3.held(_RESET), reset_at),
            _OTHER: _entry(world.volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )


async def test_another_tables_change_applies_while_a_reset_table_stages_its_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reload holds the pass lock while it stages its table's full (decision 52): the old reload staged
    and applied under the lock, so every other table's ready change waited for the whole reload (a local burst
    replay: commit to publish a median 9.4 s, up to 45 s, behind one). Now the full stages outside the lock: while it
    stages, another table's change is applied and published within the bound, and the reload then swaps in alone."""
    world = _World(_volume)
    await world.started()
    old = await _waiting_for_full(world)
    slow = _SlowFull(world, monkeypatch)
    published: list[Any] = []
    world.follower.on_change(published.append)
    _publish_reset_full(world, term=2)
    try:
        await slow.staging()
        world.write(_OTHER, [("VA", 0, 4242), ("IL", 7, 77)])
        began = time.monotonic()
        applied = await asyncio.wait_for(world.follower.catch_up(), timeout=5.0)
        took = time.monotonic() - began
        assert applied, "the other table's pass did not apply while the reset table's full staged"
        assert took < 2.0, f"the other table's change waited {took:.2f} s for the reload"
        assert world.same(_OTHER), "the other table's change was not applied while the full staged"
        assert published, "the other table's change was not published while the full staged"
        assert world.copy(_RESET) == old, "the reset table changed before its full swapped in"
        assert _RESET in world.follower.status().waiting_for_full
    finally:
        slow.release.set()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_change_to_the_reset_table_heard_while_its_full_stages_is_applied_after_the_swap(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if a change to the reloading table heard while its full stages is lost, applied to the table the reset
    replaced, or waits with every other table for the reload (decision 52). While the full stages a pass runs (within
    the bound) and applies the other table's change, never the reset table's: its change stays held, in order, and
    once the full swaps in it is applied over it, none lost."""
    world = _World(_volume, shared=shared)
    await world.started()
    old = await _waiting_for_full(world)
    slow = _SlowFull(world, monkeypatch)
    _publish_reset_full(world, term=2)
    try:
        await slow.staging()
        world.write(_RESET, [("VA", 1, 9191), ("IL", 3, 33)])
        world.write(_OTHER, [("VA", 2, 5151)])
        world.write(_RESET, [("VA", 1, 9292)])
        assert await asyncio.wait_for(world.follower.catch_up(), timeout=5.0)
        assert world.same(_OTHER)
        assert world.copy(_RESET) == old, "a change heard while the full staged was applied to the replaced table"
    finally:
        slow.release.set()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(), "a change heard while the full staged was lost or applied out of order"
    assert ("VA", 1, 9292) in world.copy(_RESET)
    assert ("IL", 3, 33) in world.copy(_RESET)
    assert world.l3.statements[_RESET] == 0
    if world.shared is not None:
        assert world.shared.copy.reloads.status().reloads == 1


async def test_a_backend_that_prepares_a_reload_does_it_outside_the_pass_lock_on_the_reload_s_own_stage(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a backend's heavy work for a reload (``PreparesStaged.prepare_staged``: the pod's rewrite of the
    table's parts in a worker process) runs under the pass lock, or is handed anything but the reload's own stage
    (decision 52): while it prepares, another table's change applies; then the reload swaps in."""
    world = _World(_volume)
    await world.started()
    old = await _waiting_for_full(world)
    entered, release = threading.Event(), threading.Event()
    prepared: list[list[str | None]] = []

    async def prepare_staged(changes: Any) -> None:
        prepared.append([change.rows for change in changes])
        entered.set()
        await asyncio.to_thread(release.wait, 30)

    monkeypatch.setattr(world.published, "prepare_staged", prepare_staged, raising=False)
    assert isinstance(world.published, PreparesStaged)
    _publish_reset_full(world, term=2)
    try:
        for _ in range(1000):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set(), "the backend was never asked to prepare the reload"
        assert len(prepared) == 1 and len(prepared[0]) == 1, "one reload, one stage"
        (stage,) = prepared[0]
        assert stage is not None and is_reload_stage(stage) and _RESET in stage
        world.write(_OTHER, [("VA", 3, 3131)])
        assert await asyncio.wait_for(world.follower.catch_up(), timeout=5.0)
        assert world.same(_OTHER)
        assert world.copy(_RESET) == old
    finally:
        release.set()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()


async def test_a_reset_heard_while_a_pass_leaves_scopes_out_applies_every_other_table(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset heard while a pass takes the keys of a moved scope out of a stage fails the pass (the old
    ``_leave_out`` found the reset table's bookkeeping gone: a KeyError, read as the stages lost, so every table's stage
    was dropped and read again). Now the reset is judged before the apply: the reset table's stage is forgotten and
    it waits for its full, and every other table's change applies."""
    world = _World(_volume)
    await world.started()
    old = world.copy(_RESET)
    world.write(_RESET, [("VA", 0, 900), ("IL", 0, 901)])
    world.write(_OTHER, [("VA", 1, 902)])
    # IL commits again between the pass's two reads of the stamp: its keys leave the stage
    world.lock.on_read = (world.lock.reads + 2, lambda: world.lock.commit("state:IL"))
    unstage = world.backend.unstage_keys
    reset = _on_the_loop(lambda: _reset_now(world, _AFTER_RESET))

    def unstaged(stages: Any, table: str, key: Any, keys: Any) -> int:
        left = int(unstage(stages, table, key, keys))
        if table == _RESET:
            reset()
        return left

    monkeypatch.setattr(world.backend, "unstage_keys", unstaged)
    await world.follower.catch_up()
    assert world.same(_OTHER), "the other table's change was not applied"
    assert _RESET in world.follower.status().waiting_for_full
    assert world.copy(_RESET) == old, "the reset table was applied from its stage of the table the reset replaced"
    assert world.l3.statements[_RESET] == 0


async def test_a_reset_heard_while_a_pass_stages_the_table_never_applies_its_stage(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset heard while a pass stages a table lets the stage be applied (the old pass forgot the table's
    stage at the reset, then wrote it back once its read returned: rows of the table the reset replaced applied over
    the copy). Now the reset is judged before the apply: the stage is forgotten, never applied, and the table waits
    for its full; the other table's change applies."""
    world = _World(_volume)
    await world.started()
    old = world.copy(_RESET)
    world.write(_RESET, [("VA", 0, 900)])
    world.write(_OTHER, [("VA", 1, 902)])
    stage_rows = world.backend.stage_rows
    reset = _on_the_loop(lambda: _reset_now(world, _AFTER_RESET))

    def staged(stage: str, table: str, rows: Any, key: Any) -> int:
        count = int(stage_rows(stage, table, rows, key))
        if table == _RESET:
            reset()
        return count

    monkeypatch.setattr(world.backend, "stage_rows", staged)
    await world.follower.catch_up()
    assert world.copy(_RESET) == old, "the stage of the table the reset replaced was applied"
    assert _RESET in world.follower.status().waiting_for_full
    assert world.same(_OTHER)
    assert world.l3.statements[_RESET] == 0


async def test_a_reset_heard_while_a_pass_reads_a_missing_file_leaves_no_wait_on_the_replaced_table(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset heard while a pass looks up a change's record leaves the table waiting for a delta file of the
    table the reset replaced (the old pass judged the missing file after the reset had ended the table's waits). Now
    the reset is judged after the pass's look: the reset ends every wait for a file of the replaced table, and the
    table waits for its full alone."""
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    (_volume / lost).unlink()
    change = world.log.change
    told: list[str] = []
    looked: list[str] = []

    async def looked_up(table_name: str, token: str) -> Any:
        record = await change(table_name, token)
        if record is not None and record.delta_file == lost:
            looked.append(token)
            # the registry's walk looks the record up first; the follower's own look-up as it stages the table second
            if len(looked) == 2 and not told:
                told.append(_reset_now(world, _AFTER_RESET))
        return record

    monkeypatch.setattr(world.log, "change", looked_up)
    await world.follower.catch_up()
    assert told
    assert _RESET in world.follower.status().waiting_for_full
    assert _RESET not in world.follower.status().waiting_for_file, "a wait for a file of the replaced table was left"
    assert world.l3.statements[_RESET] == 0


#: keys of one commit past the old snapshot's run (2,000 a turn): its run let the loop answer a reset mid-snapshot
_PAST_A_RUN = 2_500


async def test_a_reset_heard_while_a_pass_takes_its_keys_epochs_reads_nothing_from_l3(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset heard while a pass snapshots its keys' epochs leaves the rest of them with no epoch (the old
    pass read each key's epochs from the live map in runs, letting the loop run between; the reset emptied the map, so
    every later key was read from L3 by key, ``no_epoch``). Now the pass works on the owner's immutable batches: the
    reset is judged before the apply, nothing reads L3, and the table waits for its full."""
    world = _World(_volume)
    await world.started()
    old = world.copy(_RESET)
    world.write(_RESET, [("VA", 100 + i, i) for i in range(_PAST_A_RUN)])
    real = asyncio
    told: list[str] = []

    class _Asyncio:
        """asyncio, but the first yield or thread of the pass's merge first hears the reset."""

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        async def sleep(self, delay: float, *args: Any) -> Any:
            if delay == 0 and not told:
                told.append(_reset_now(world, _AFTER_RESET))
            return await real.sleep(delay, *args)

        async def to_thread(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            if getattr(call, "__name__", "") == "_plan_ipc" and not told:
                told.append(_reset_now(world, _AFTER_RESET))
            return await real.to_thread(call, *args, **kwargs)

    monkeypatch.setattr(copy_follower, "asyncio", _Asyncio())
    await world.follower.catch_up()
    assert told
    assert world.l3.statements[_RESET] == 0, "keys of the reset table were read from L3 by key"
    assert world.copy(_RESET) == old
    assert _RESET in world.follower.status().waiting_for_full


async def test_a_reset_heard_while_a_cleared_prefix_is_named_puts_no_key_of_the_old_table_back(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset heard while a pass names the keys a cleared prefix reaches writes the old table's keys back
    as pending (the old pass held the live map across its read of the copy, and filled it after the reset emptied it),
    so a table waiting for its full held keys of the table the reset replaced, and the pass applied them to it. Now the
    reset is judged after the naming, and forgets every key heard of the replaced table: the copy serves the table as
    it held it until the full is reloaded."""
    world = _World(_volume)
    await world.started()
    old = world.copy(_RESET)
    world.clear(_RESET, "IL")
    looked_up = CopyQueries.lookup
    told: list[str] = []

    async def reading(self: CopyQueries, *args: Any, **kwargs: Any) -> Any:
        # the pass's first read of the copy (a lookup, in a query worker) is the one naming the cleared prefix's keys:
        # the reset heard on the loop while it reads
        if not told:
            told.append(_reset_now(world, _AFTER_RESET))
        return await looked_up(self, *args, **kwargs)

    monkeypatch.setattr(CopyQueries, "lookup", reading)
    await world.follower.catch_up()
    monkeypatch.setattr(CopyQueries, "lookup", looked_up)
    assert told
    assert _RESET in world.follower.status().waiting_for_full
    assert _RESET not in world.follower.status().pending, "keys of the replaced table were put back pending"
    assert world.copy(_RESET) == old, "keys of the replaced table were applied to the copy while it waits"
    assert world.l3.statements[_RESET] == 0


# --- an epoch taken from the change notes makes a checkpoint due only for a table no full on the volume holds --------


class _Notes:
    """the change notes as the broker's l3.noted_keys door answers them: one page of the keys given, for any table."""

    def __init__(self, keys: Sequence[tuple[str, ...]]) -> None:
        self.keys = tuple(keys)

    async def noted_keys(self, table: str, **_: Any) -> NotedKeysPage:
        return NotedKeysPage(keys=self.keys, whole_table=False, next=None)


class _Store:
    """an Object Store in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put(self, name: str, data: bytes) -> None:
        self.objects[name] = data

    async def get(self, name: str) -> bytes:
        return self.objects[name]

    async def require_room(self, objects: Sequence[tuple[str, int]]) -> int:
        return sum(size for _, size in objects)

    async def list_names(self, *, prefix: str = "") -> list[str]:
        return [n for n in self.objects if n.startswith(prefix)]

    async def retire(self, names: list[str]) -> None:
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


class _Checkpointed(_World):
    """the world, its follower also keeping a checkpoint of ``plain`` (the opted-in tables' full is on the volume
    alone) and reading the change notes."""

    def __init__(self, volume: Path) -> None:
        super().__init__(volume)
        self.store, self.pointers = _Store(), _Pointers()
        self.checkpoints = CopyCheckpoints(
            name="noted",
            tables=[_followed(_PLAIN)],
            backend=self.backend,
            store=self.store,
            pointers=self.pointers,
            retire=self.store.retire,
            owner="a",
            encode_stamp=lambda stamp: {"version": stamp.version, "epochs": stamp.epochs},
            decode_stamp=lambda data: SimpleNamespace(**data, pending=frozenset()),
        )
        self.registry.set_noted_keys_reader(_Notes([("VA", "1")]))
        self.published = published = PublishedCopy(self.backend)
        self.follower = CopyFollower(
            self.registry,
            [_followed(_RESET), _followed(_OTHER), _followed(_PLAIN)],
            published,
            self.l3,
            settled=self.lock.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50,
            stamp_table="scope_epochs",
            checkpoints=self.checkpoints,
            fulls=VolumeFulls(volume, [_followed(_RESET), _followed(_OTHER)], poll_seconds=0.01),
            drift_workers=COPY_WORKERS,
            queries=published.queries,
        )

    def seq(self) -> int:
        return Checkpoint.decode(next(iter(self.pointers.entries.values()))[0]).seq

    def too_large(self, table: str, since: datetime) -> None:
        """a commit too large to record its keys, its record naming no delta file: its keys are in the change notes,
        bracketed from ``since``."""
        self.l3.put(table, [("VA", 1, 999)])
        self.log.count[table] += 1
        token = f"{self.log.incarnation[table]}:{self.log.count[table]}"
        self.log.records[(table, token)] = EpochChange(
            table=table, token=token, keys_unknown=True, noted_between=(since, since + timedelta(seconds=1))
        )
        self.lock.commit("state:VA")


async def _checkpointed_world(volume: Path) -> _Checkpointed:
    world = _Checkpointed(volume)
    await world.started()
    await world.follower.checkpointed()
    assert world.seq() == 1, "the first warm of plain made one due"
    return world


async def test_an_epoch_from_the_notes_on_a_table_the_copy_loads_from_the_volume_makes_no_checkpoint_due(
    _volume: Path,
) -> None:
    """Flips if an epoch taken from a keys-unknown bracket on a table whose full is on the volume makes a checkpoint
    due: no checkpoint holds that table, and a start loads it from the volume."""
    world = await _checkpointed_world(_volume)
    world.too_large(_RESET, datetime.now(UTC) - timedelta(minutes=3))  # past a quarter of the 10-minute fence

    assert await world.follower.catch_up()
    await world.follower.checkpointed()

    assert world.seq() == 1, "a notes epoch on a table loaded from the volume made a checkpoint due"
    world.follower.stop()


async def test_no_epoch_from_a_keys_unknown_bracket_makes_a_checkpoint_due_of_either_kind_of_table(
    _volume: Path,
) -> None:
    """Flips if an epoch taken from a keys-unknown bracket makes a checkpoint due by its age (the change-note ring's
    quarter-fence rule, until 0.95): the bracket is paged from the table's own versions, which cleanup keeps while the
    change log holds a record from then, so a start from an older checkpoint pages it again (append-only L3 chunk 7)."""
    world = await _checkpointed_world(_volume)
    world.too_large(_RESET, datetime.now(UTC) - timedelta(minutes=3))
    world.too_large(_PLAIN, datetime.now(UTC) - timedelta(minutes=3))

    assert await world.follower.catch_up()
    await world.follower.checkpointed()

    assert world.seq() == 1, "an epoch from a bracket three minutes old made a checkpoint due"
    world.follower.stop()


async def test_a_reset_tables_reload_and_its_next_large_pass_judge_their_keys_in_the_worker_process(
    _volume: Path,
) -> None:
    """Flips if a reload's keys heard while the table waited are judged against the full's version (``_past_floor``),
    or the next large pass of the reloaded table plans its epochs, merges its files, cuts its stage or finds each
    state's newest epoch, in the serving process: on a thread they took 27 ms, 7.8 ms, 98 ms, 6.3 ms and 51 ms of its
    CPU at 100,000 keys, and 396 ms, 77 ms, 64 ms and 649 ms at 1,000,000 (the merge 210 ms at 200,000; 2026-11-25).
    The copy still ends equal to L3, reading none of it from L3."""
    world = _World(_volume)
    await world.started()
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    count = INLINE_KEYS
    # heard while it waits: past the full, so applied from their files once it is reloaded
    await asyncio.to_thread(world.write, _RESET, [("VA", 1_000 + i, i) for i in range(count)])
    assert await world.follower.catch_up()
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    COPY_WORKERS.jobs.clear()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert await asyncio.to_thread(world.same)
    assert "past_floor_job" in COPY_WORKERS.jobs, f"judged in the serving process: {COPY_WORKERS.jobs}"
    COPY_WORKERS.jobs.clear()
    await asyncio.to_thread(world.write, _RESET, [("IL", 2_000 + i, i) for i in range(count)])
    assert await world.follower.catch_up()
    assert await asyncio.to_thread(world.same)
    assert {"epoch_plan_job", "merged_job", "staged_scopes_job", "newest_by_scope_job"} <= set(COPY_WORKERS.jobs), (
        f"judged in the serving process: {COPY_WORKERS.jobs}"
    )
    assert world.l3.statements[_RESET] == 0


async def test_a_reload_of_some_states_judges_the_keys_heard_meanwhile_in_the_worker_process(_volume: Path) -> None:
    """Flips if a reload of some states (decision 54 (c)) judges the keys heard while the table waited against each
    state's part in the serving process: on a thread it took 77 ms of its CPU at 100,000 keys, 878 ms at 1,000,000 and
    3.0 ms at 2,000 with 25 states (a pass over the keys a state, 2026-11-25), so it runs in the worker at any size.
    Only the commit's state's part is loaded, and the copy ends equal to L3."""
    world = _World(_volume, recreate=_covered)
    await _held_past_a_gone_file(world, ["state:VA", EVERY_STATE_NAMED], [])
    COPY_WORKERS.jobs.clear()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert "past_states_job" in COPY_WORKERS.jobs, f"judged in the serving process: {COPY_WORKERS.jobs}"
    world.follower.stop()


async def test_the_scopes_a_waiting_tables_many_keys_heard_name_are_found_in_the_worker_process(
    _volume: Path,
) -> None:
    """Flips if the scopes a table waiting for a delta file holds back, read off its keys heard meanwhile, are found on
    the event loop past the bound: there they took 8.6-9.3 ms at 100,000 keys heard and 41-91 ms at 1,000,000
    (2026-11-25). The label still keeps each such scope held, the one the lost file named and the one heard since."""
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    (_volume / lost).unlink()
    await world.follower.catch_up()
    assert lost in world.follower.status().waiting_for_file[_RESET]
    await asyncio.to_thread(world.write, _RESET, [("TX", i, i) for i in range(INLINE_KEYS)])
    COPY_WORKERS.jobs.clear()
    await world.follower.catch_up()
    assert "heard_scopes_job" in COPY_WORKERS.jobs, f"found in the serving process: {COPY_WORKERS.jobs}"
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp), f"labelled {stamp!r} while a table waits"
    assert {"state:VA", "state:TX"} <= stamp.held


# --- every whole reload counted by why, a recovery said at WARNING (Pace, 2026-11-26) --------------------------------

#: every why ``collection_whole_reloads_total`` counts
_RELOAD_WHYS = (
    "cold_start",
    "reset",
    "schema_change",
    "lost_log",
    "lost_file",
    "lost_writes",
    "held_past_cap",
    "partition_refused",
)


def _reloads(table: str = _RESET) -> dict[str, float]:
    """``collection_whole_reloads_total`` of ``table``, by why."""
    return {
        why: REGISTRY.get_sample_value("collection_whole_reloads_total", {"table": table, "why": why}) or 0.0
        for why in _RELOAD_WHYS
    }


def _counted(before: dict[str, float], table: str = _RESET) -> dict[str, float]:
    """what ``collection_whole_reloads_total`` of ``table`` counted since ``before``, by why (none left out)."""
    return {why: n - before[why] for why, n in _reloads(table).items() if n != before[why]}


def _said_at_warning(caplog: pytest.LogCaptureFixture, why: str) -> list[str]:
    """the tables each WARNING line of a whole reload for ``why`` names."""
    return [
        record.extra_data["table"]  # type: ignore[attr-defined]
        for record in caplog.records
        if record.levelname == "WARNING"
        and getattr(record, "extra_data", {}).get("metric") == "collection_whole_reloads_total"
        and record.extra_data.get("why") == why  # type: ignore[attr-defined]
    ]


async def test_a_copys_start_from_the_volume_counts_each_opted_in_table_as_a_cold_start_reload(_volume: Path) -> None:
    """Flips if a copy's start from the writer's full on the volume does not count each opted-in table it loads under
    ``collection_whole_reloads_total{why="cold_start"}``, counts one that is not opted in (read from L3 instead), or
    counts it under any other why."""
    before = {name: _reloads(name) for name in (_RESET, _OTHER, _PLAIN)}
    world = _World(_volume)
    await world.started()
    assert _counted(before[_RESET], _RESET) == {"cold_start": 1}
    assert _counted(before[_OTHER], _OTHER) == {"cold_start": 1}
    assert _counted(before[_PLAIN], _PLAIN) == {}
    world.follower.stop()


async def test_a_reset_and_a_schema_change_of_an_opted_in_table_are_each_counted_once_by_their_own_why(
    _volume: Path,
) -> None:
    """Flips if a reset or a schema change of an opted-in table (reloaded from the writer's full, never L3) is not
    counted under its own why, is counted as a recovery, or a second reset while the first waits counts a second
    reload (one full answers both)."""
    world = _World(_volume)
    await world.started()
    before = _reloads()
    world.l3.reset(_RESET, _AFTER_RESET)
    world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    await world.follower.catch_up()
    world.log.reset(_RESET)
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    assert _counted(before) == {"reset": 1}

    other = _reloads(_OTHER)
    world.follower.schema_changed(_OTHER)
    assert await world.follower.catch_up()
    assert _OTHER in world.follower.status().waiting_for_full
    assert _counted(other, _OTHER) == {"schema_change": 1}
    world.follower.stop()


async def test_a_lost_epoch_log_is_counted_as_a_lost_log_reload_and_said_at_warning(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a copy that can no longer walk an opted-in table's epoch log (replaced under a new incarnation, or a
    record gone) waits for the writer's recovered full without counting it under ``why="lost_log"`` or saying so at
    WARNING with the table: a recovery reload is never silent, and a replay fails on one."""
    world = _World(_volume)
    await world.started()
    before, other = _reloads(), _reloads(_OTHER)
    world.l3.put(_RESET, [("IL", 2, 222)])
    world.log.lose(_RESET, "new")
    with caplog.at_level("WARNING"):
        await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    assert _counted(before) == {"lost_log": 1}
    assert _said_at_warning(caplog, "lost_log") == [_RESET]

    world.write(_OTHER, [("VA", 1, 111)])
    world.write(_OTHER, [("VA", 1, 112)])
    del world.log.records[(_OTHER, f"inc:{world.log.count[_OTHER]}")]
    await world.follower.catch_up()
    assert _OTHER in world.follower.status().waiting_for_full
    assert _counted(other, _OTHER) == {"lost_log": 1}
    world.follower.stop()


@pytest.mark.parametrize("answer", [None, "covered"], ids=["lost", "covered"])
async def test_a_lost_delta_file_is_counted_once_as_a_lost_file_reload_and_said_at_warning(
    _volume: Path, caplog: pytest.LogCaptureFixture, answer: str | None
) -> None:
    """Flips if a copy whose delta file of a commit too big to list never comes (lost, or swept by a fold because the
    full covers it: the writer answers ``covered``) waits for the full without counting it under ``why="lost_file"``
    exactly once or saying so at WARNING with the table."""

    async def answered(table: str, file: str, epoch: str) -> str:
        return "covered"

    world = _World(_volume, recreate=answered if answer == "covered" else None)
    await world.started()
    before = _reloads()
    with caplog.at_level("WARNING"):
        _too_big(world, _RESET, [("VA", 0, 300)], [], ["state:VA", EVERY_STATE_NAMED])
        await world.follower.catch_up()
        await asyncio.sleep(0.05)  # several looks at the file, and the writer's answer
    assert _RESET in world.follower.status().waiting_for_full
    assert _counted(before) == {"lost_file": 1}
    assert _said_at_warning(caplog, "lost_file") == [_RESET]
    world.follower.stop()


async def test_a_table_holding_past_its_cap_while_a_file_waits_is_counted_as_a_held_past_cap_reload(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table that stops holding changes past its cap while waiting for a delta file, and waits for the
    writer's next full instead, is not counted under ``why="held_past_cap"``."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 2)
    world = _World(_volume)
    await world.started()
    before = _reloads()
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    (_volume / lost).unlink()
    await world.follower.catch_up()
    for geo in range(1, 4):
        world.write(_RESET, [("VA", geo, 900 + geo)])
        await world.follower.catch_up()
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET]
    assert _counted(before) == {"held_past_cap": 1}
    world.follower.stop()


async def test_a_refused_prefix_record_naming_no_file_is_counted_as_a_partition_refused_reload(_volume: Path) -> None:
    """Flips if a copy refusing an opted-in table's prefix record naming no delta file (an older writer's), waiting
    for the writer's full instead, does not count it under ``why="partition_refused"``."""
    world = _World(_volume)
    await world.started()
    before = _reloads()
    world.log.unfiled(_RESET, [{"state": "VA"}])
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    assert _counted(before) == {"partition_refused": 1}
    world.follower.stop()


# --- the reload from the volume: reached only while a table waits, within its budget (Pace 2026-11-26) --------------


async def test_a_reload_from_the_volume_is_reached_only_while_a_table_waits_for_its_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the reload from the volume (CopyFollower._reload_when_published's looked, calling ``_reload_from_volume``: a
    reset, a schema change, or a recovery from a lost epoch log or delta file) is reached only while a table waits for
    the writer's full, never on a normal pass, however many changes apply from their files; and its whole apply
    (DuckDBBackend.apply_staged, emptying the copy's table under kind recovery) is the reload's alone. Flips if a pass
    reloads a table that waits for nothing, a wait is not answered by a reload, or a whole change of kind recovery is
    applied by anything but the reload."""
    world = _World(_volume)
    await world.started()
    # each whole change the copy's apply_staged is handed from here on, as its table and kind: a reload's whole apply
    # is the one of kind recovery, the front door the reload ends at
    applied: list[tuple[str, str | None]] = []
    real_apply = world.backend.apply_staged

    def apply_staged(changes: Sequence[StagedChange], *, mark: int | None = None) -> Any:
        applied.extend((change.table, change.whole_kind) for change in changes if change.whole)
        return real_apply(changes, mark=mark)

    monkeypatch.setattr(world.backend, "apply_staged", apply_staged)
    for geo in range(5):
        world.write(_RESET, [("VA", geo, 500 + geo)])
        world.write(_OTHER, [("IL", geo, 600 + geo)])
        assert await world.follower.catch_up()
    await asyncio.sleep(0.05)  # several polls of the volume's own pace
    assert not world.follower.status().waiting_for_full, "a normal pass left a table waiting for a full"
    assert applied == [], "a normal pass reloaded a table from the volume, or applied anything whole"
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    await world.follower.catch_up()
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert applied == [(_RESET, "recovery")], applied  # the reload's whole apply, and nothing else whole
    world.follower.stop()


async def test_a_reload_from_the_volume_keeps_its_budget(_volume: Path) -> None:
    """the reload from the volume (CopyFollower._reload_when_published's looked) at size: a reset table's reload
    of 100,000 rows from the writer's full on the volume (_reload_from_volume: its parts read and staged, the swap
    under the pass lock, the publish) within 2x of staging, applying and publishing the same full straight into a copy
    of its own that holds the table already (VolumeFulls.stage and apply_staged, the work a reload must do), plus the wait's own fixed cost (the volume's poll
    and the status look), measured on its own as a one-row reload."""
    states = [f"S{n:02d}" for n in range(50)]
    big = [(state, geo, geo) for state in states for geo in range(2000)]
    world = _World(_volume)
    await world.started()
    term = 1

    async def reload_of(rows: list[tuple[str, int, int]]) -> float:
        nonlocal term
        term += 1
        reset_at = world.log.reset(_RESET)
        world.lock.commit("state:VA")
        await world.follower.catch_up()
        # the writer's full written off the loop: building 100,000 rows' parts from Python is the test's, not the copy's
        tables = {
            _RESET: await asyncio.to_thread(_entry, _volume, _RESET, rows, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        }
        began = time.perf_counter()
        publish_full_manifest(_volume, term=term, tables=tables)
        await world.reloaded(_RESET)
        return time.perf_counter() - began

    async def bare() -> float:
        backend = DuckDBBackend()
        _OPENED.append(backend.reset)
        backend.initialize(_metadata())
        copy = PublishedCopy(backend)
        fulls = VolumeFulls(_volume, [_followed(_RESET)], poll_seconds=0.01)
        # it holds the table already, as the reloading copy does: the timed apply replaces its rows, never fills
        filled = await fulls.stage(copy)
        assert not isinstance(filled, volume_fulls.FullAbsent), filled
        await copy.apply_staged(filled.changes, mark=1)
        began = time.perf_counter()
        found = await fulls.stage(copy)
        assert not isinstance(found, volume_fulls.FullAbsent), found
        await copy.apply_staged(found.changes, mark=2)  # its apply, and the publish of the state it holds
        return time.perf_counter() - began

    fixed = min([await reload_of([("VA", 0, 1)]) for _ in range(3)])
    took, baseline = [], []
    for _ in range(3):
        took.append(await reload_of(big))
        baseline.append(await bare())
    assert len(await asyncio.to_thread(world.copy, _RESET)) == len(big)
    problem = budget_problem(
        f"a reset table's reload of {len(big)} rows from the volume", min(took), min(baseline), plus=fixed
    )
    world.follower.stop()
    assert problem is None, problem


async def test_a_reset_told_again_with_no_token_after_its_record_still_takes_the_full_at_the_reset(
    _volume: Path,
) -> None:
    """Flips if a second report of the same reset replaces the wait the first set. A writer that follows its own copy
    hears one reset twice: the commit's record naming the reset's token (a full at it holds the reset table), and the
    in-process notice naming none, which bars at the newest generation heard. When the record lands first, that newest
    generation is the reset's own, and a wait past it (not at it) is never met by the full the writer publishes at the
    reset: the copy serves the table it held before the reset forever (replay of 2026-11-03, run 2026-11-27:
    ``latest_results_candidates_by_id`` waited for a full "from before the reset" that held it at the reset's own
    generation)."""
    world = _World(_volume)
    await world.started()
    old = world.copy(_RESET)
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    # the same reset told again, as the writer's own process tells it: no token, the bar the newest heard
    world.registry.drop_table(_RESET, reason="the writer's own reset", why="reset")
    await world.follower.catch_up()
    assert world.copy(_RESET) == old
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), "inc:1"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


# --- a load's wait holds only its own states; past the held cap only those states wait (0.96.1) ----------------------
#
# Cobalt prod, 2026-12-01: every LSF load names its file unconfirmed in an intent record before its first commit.
# Each such wait held every scope of the reports site and every change of its table, so back-to-back loads held
# lsf_county_projections until it passed the cap (539,090 held changes at 03:54:39); the whole table's full it then
# waited for never came, and the site's version never moved again.

#: the loading writer's beat key an intent record names
_LOADER = "hub-loader"


def _intent(world: _World, table: str, state: str, rows: list[tuple[str, int, int]]) -> str:
    """a load's intent record (``EpochChange.unconfirmed_writer``): its file saved and named unconfirmed on the
    state's key prefix before the load's first commit, beside the loading writer's beat key; L3 not yet changed. Its
    epoch."""
    world.writes += 1
    delta = TableDelta(name=table, types=_TYPES, key=_KEY)
    delta.clears([{"state": state}])
    delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
    delta_file = write_delta_file(world.volume, delta, f"w{world.writes}")
    token = world.log.intent(table, [{"state": state}], delta_file, _LOADER)
    world.lock.commit(f"state:{state}")
    return token


async def test_a_loads_intent_wait_holds_only_the_states_its_record_names(_volume: Path) -> None:
    """Flips if a load's wait for its unconfirmed file holds every scope of the label rather than the states its record
    names: a state no load touches would stay at its old epoch for as long as any load of any state is in flight
    (the reports site's 1,261 scopes, cobalt prod 2026-12-01)."""
    world = _World(_volume)
    await world.started()
    _intent(world, _RESET, "VA", [("VA", 50, 5)])
    await world.follower.catch_up()
    assert "file_unconfirmed" in world.follower.status().waiting_for_file[_RESET]

    world.write(_OTHER, [("IL", 9, 9)])
    await world.follower.catch_up()

    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp), f"labelled {stamp!r} while a load's file is unconfirmed"
    assert "state:VA" in stamp.held, "the load's own state stays at the epoch the copy holds"
    assert "state:IL" not in stamp.held, f"a state the load does not write is held: {sorted(stamp.held)}"
    assert stamp.epoch("state:IL") == world.lock.epochs["state:IL"]
    assert world.same(_OTHER)


async def test_a_table_waiting_for_a_loads_file_keeps_applying_its_other_states(_volume: Path) -> None:
    """Flips if a table waiting for a load's unconfirmed file holds every change of itself: a change of a state the
    load does not write is never ordered against it, and held it grows with every load in flight until the held cap
    (lsf_county_projections, 539,090 changes, cobalt prod 2026-12-01). The load's own state's changes stay held behind
    its file, counted as the only ones held."""
    world = _World(_volume)
    await world.started()
    _intent(world, _RESET, "VA", [("VA", 50, 5)])
    await world.follower.catch_up()
    world.write(_RESET, [("IL", 1, 777)])
    world.write(_RESET, [("VA", 2, 888)])
    await world.follower.catch_up()

    copy = world.copy(_RESET)
    assert ("IL", 1, 777) in copy, "a change of another state applies while the load's file waits"
    assert ("VA", 2, 888) not in copy and ("VA", 2, 12) in copy, "a later change of the load's state stays held"
    assert "file_unconfirmed" in world.follower.status().waiting_for_file[_RESET]
    held = REGISTRY.get_sample_value("copy_follower_held_while_waiting_changes", {"table": _RESET})
    assert held == 1, f"only the load's state's change is held: {held}"
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp)
    assert "state:VA" in stamp.held and "state:IL" not in stamp.held
    assert world.l3.statements[_RESET] == 0


class _StatesAsks:
    """the writer's side as a copy asks it: a load's intent answered ``pending`` (its loader alive), and each ask for
    some states of a table's full recorded and answered ``recovering``."""

    def __init__(self) -> None:
        self.states: list[tuple[str, frozenset[str], str]] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        return "pending"

    async def full_of_states(self, table: str, states: frozenset[str], at: str) -> str:
        self.states.append((table, states, at))
        return "recovering"


async def test_a_table_past_its_held_cap_waits_for_and_asks_for_only_the_states_it_held(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table past its held cap waits for the whole table's full at or past the newest change heard: the
    fold moves only the parts it folds, so a state nothing wrote since kept the table's oldest version below that bar
    and the wait never ended (lsf_county_projections from 03:54:39 on, cobalt prod 2026-12-01). It must wait for only
    the states the changes it forgot touched, judge the full by those states' parts, ask the writer to fold them, and
    once reloaded hold what L3 holds, reading nothing from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _StatesAsks()
    world = _World(_volume, recreate=asks)
    await world.started()
    _intent(world, _RESET, "VA", [("VA", 50, 5)])
    await world.follower.catch_up()
    world.write(_RESET, [("IL", 1, 777)])
    await world.follower.catch_up()
    for geo in range(1, 5):
        world.write(_RESET, [("VA", geo, 900 + geo)])
        await world.follower.catch_up()
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET]
    newest = f"inc:{world.log.count[_RESET]}"

    for _ in range(500):
        if world.follower.status().full_reach.get(_RESET) == ("state:VA",) and asks.states:
            break
        await asyncio.sleep(0.01)
    assert world.follower.status().full_reach.get(_RESET) == ("state:VA",), world.follower.status().full_reach
    assert asks.states[-1] == (_RESET, frozenset({"state:VA"}), newest), asks.states

    # the writer folded VA past the newest change heard; IL's part stays at the version it was folded at
    held = world.l3.held(_RESET)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: FullTable(
                version=newest,
                parts=(
                    write_full_part(_volume, _RESET, "state:VA", _part_rows([r for r in held if r[0] == "VA"]), newest),
                    write_full_part(
                        _volume, _RESET, "state:IL", _part_rows([("IL", i, 20 + i) for i in range(4)]), "inc:1"
                    ),
                ),
            )
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


# --- a start from the full stages and applies a table at a time (0.96.1) ----------------------------------------------


async def test_a_start_from_the_full_stages_and_applies_one_table_at_a_time(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a start from the volume's full stages every table beside the copy and applies them as one change: a
    replacement reports pod held its whole full so (19 tables, 11,212,963 rows, lsf_projections 6,829,491) and was
    OOMKilled at 16 GiB about 40 s after "full staged from the volume" (cobalt prod, 2026-12-01). The rows staged and
    not yet applied must never pass the largest table's, and the copy still ends equal to L3, reading none of the
    opted-in tables from L3."""
    world = _World(_volume)
    staged_now = 0
    peak = 0
    stage_rows, apply_staged = world.published.stage_rows, world.published.apply_staged

    def counted_stage(stage: str, table: str, rows: Any, key: Sequence[str], **kwargs: Any) -> int:
        nonlocal staged_now
        staged_now += rows.num_rows
        return int(stage_rows(stage, table, rows, key, **kwargs))

    async def counted_apply(changes: Any, *, mark: int | None = None) -> int:
        nonlocal staged_now, peak
        peak = max(peak, staged_now)
        applied = int(await apply_staged(changes, mark=mark))
        staged_now = 0
        return applied

    monkeypatch.setattr(world.published, "stage_rows", counted_stage)
    monkeypatch.setattr(world.published, "apply_staged", counted_apply)
    reset_rows = [("VA", i, 10 + i) for i in range(30)] + [("IL", i, 20 + i) for i in range(30)]
    other_rows = [("VA", i, 30 + i) for i in range(20)] + [("IL", i, 40 + i) for i in range(20)]
    world.l3.put(_RESET, reset_rows)
    world.l3.put(_OTHER, other_rows)
    world.l3.put(_PLAIN, other_rows)
    publish_full_manifest(
        _volume,
        term=1,
        tables={
            _RESET: _entry(_volume, _RESET, reset_rows, "inc:1"),
            _OTHER: _entry(_volume, _OTHER, other_rows, "inc:1"),
        },
    )
    await world.follower.start()
    assert await world.follower.catch_up()

    assert world.same()
    assert world.l3.statements[_RESET] == 0 and world.l3.statements[_OTHER] == 0
    assert peak == len(reset_rows), f"{peak} rows staged at once; the largest table is {len(reset_rows)}"


# --- a load's unconfirmed file with no writer to ask (0.96.2) ---------------------------------------------------------


class _NoWriter:
    """the copy's ask to recreate a file while no writer holds the lease (data updates frozen): every ask answered
    ``no_writer``, each kept."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        self.asked.append((table, file, epoch))
        return "no_writer"


def _committed_load(world: _World, state: str, rows: list[tuple[str, int, int]]) -> str:
    """a load that committed: its intent record (:func:`_intent`), L3 changed as its file says (the state's rows
    replaced), then the hub's confirmed record naming the same file. Its file."""
    _intent(world, _RESET, state, rows)
    file = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert file is not None
    world.l3.db.execute(f"DELETE FROM {_RESET} WHERE state = ?", [state])  # noqa: S608
    world.l3.put(_RESET, rows)
    world.log.clear(_RESET, [{"state": state}], file)
    world.lock.commit(f"state:{state}")
    return file


async def _no_file_waits(world: _World) -> None:
    for _ in range(500):
        if not world.follower.status().waiting_for_file:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"still waiting: {world.follower.status().waiting_for_file}")


async def test_a_start_with_no_writer_applies_committed_loads_from_their_later_records_with_no_ask_and_no_cap(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a start's catch-up waits for the writer to confirm a load's intent whose file a later record of the
    same walk names. Cobalt prod 2026-12-01: a reports pod started while data updates were frozen (no lease holder)
    asked 6,761 times over 1,627 such files, every answer no_writer, until 500,000 held changes tripped the cap: 17.5
    minutes to Ready. The later record applies the file alone: no ask, no wait, no cap, nothing from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _NoWriter()
    world = _World(_volume, recreate=asks)
    rows = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
    for name in (_RESET, _OTHER, _PLAIN):
        world.l3.put(name, rows)
    publish_full_manifest(_volume, term=1, tables={name: _entry(_volume, name, rows, "inc:1") for name in _OPTED})
    for load in range(6):
        state = ("VA", "IL")[load % 2]
        _committed_load(world, state, [(state, 100 + load, load), (state, 200 + load, load)])

    await world.follower.start()
    assert await world.follower.catch_up(), world.follower.status()

    assert asks.asked == [], f"asked a writer that is not there: {asks.asked[:3]}"
    assert not world.follower.status().waiting_for_file
    assert _RESET not in world.follower.status().waiting_for_full, "the held cap tripped"
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_a_copy_waiting_on_a_loads_intent_with_no_writer_ends_the_wait_once_a_later_record_names_its_file(
    _volume: Path,
) -> None:
    """Flips if a copy waiting for a load's unconfirmed file waits for a writer's ``superseded`` when none answers:
    the log it follows names the file in a later record, which applies it alone (the writer's own rule, judged here
    from the log, never L3). Waits otherwise until the held cap (cobalt prod 2026-12-01)."""
    asks = _NoWriter()
    world = _World(_volume, recreate=asks)
    await world.started()
    loaded = [("VA", 300, 3), ("VA", 301, 4)]
    _intent(world, _RESET, "VA", loaded)
    file = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert file is not None
    await world.follower.catch_up()
    for _ in range(500):
        if asks.asked:
            break
        await asyncio.sleep(0.01)
    assert "file_unconfirmed" in world.follower.status().waiting_for_file[_RESET], "a load in flight is waited for"

    world.l3.db.execute(f"DELETE FROM {_RESET} WHERE state = 'VA'")  # noqa: S608
    world.l3.put(_RESET, loaded)
    world.log.clear(_RESET, [{"state": "VA"}], file)
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    await _no_file_waits(world)
    assert await world.follower.catch_up()

    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_a_start_waits_for_no_load_intent_the_full_it_loaded_covers(_volume: Path) -> None:
    """Flips if a start waits for the writer to confirm a load's file the full it loaded already covers by name
    (decision 53): the change is in the copy, and with no writer the wait never ends but at the held cap."""
    asks = _NoWriter()
    world = _World(_volume, recreate=asks)
    rows = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
    for name in (_RESET, _OTHER, _PLAIN):
        world.l3.put(name, rows)
    loaded = [("VA", 400, 1), ("VA", 401, 2)]
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": "VA"}])
    delta.rows([dict(zip(_NAMES, row, strict=True)) for row in loaded], list(_NAMES))
    file = write_delta_file(_volume, delta, "v5-load")
    intent = world.log.intent(_RESET, [{"state": "VA"}], file, _LOADER)
    world.lock.commit("state:VA")
    world.l3.db.execute(f"DELETE FROM {_RESET} WHERE state = 'VA'")  # noqa: S608
    world.l3.put(_RESET, loaded)
    held = [r for r in rows if r[0] == "IL"]
    # VA's part folded the load (at its epoch), IL's is older: the copy catches up from IL's and walks the intent
    entry = FullTable(
        version=intent,
        parts=(
            write_full_part(_volume, _RESET, "state:IL", _part_rows(held), "inc:1"),
            write_full_part(_volume, _RESET, "state:VA", _part_rows(loaded), intent),
        ),
        folded_below=6,
    )
    publish_full_manifest(_volume, term=1, tables={_RESET: entry, _OTHER: _entry(_volume, _OTHER, rows, "inc:1")})

    await world.follower.start()
    assert await world.follower.catch_up(), world.follower.status()

    assert asks.asked == []
    assert not world.follower.status().waiting_for_file
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


# --- a pass over a backlog stages a bounded part of it at a time (0.96.2) ---------------------------------------------


async def test_a_pass_over_a_large_backlog_never_stages_more_than_its_bound_at_once(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if one pass stages a whole backlog beside the copy: cobalt prod 2026-12-01, a start's catch-up staged
    1,276,014 rows (2,229,178 keys) at once, the serving process peaked at 10.0 GB and the pod hit its 24 GiB limit.
    A pass takes whole states up to its bound and holds the rest at the epoch the copy holds them at (a reader is never
    told a held state is current); the next pass takes the next, and the copy ends equal to L3, reading nothing of the
    opted-in table from L3."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5, raising=False)
    world = _World(_volume)
    await world.started()
    staged_now = 0
    peak = 0
    stage_rows, apply_staged = world.published.stage_rows, world.published.apply_staged

    def counted_stage(stage: str, table: str, rows: Any, key: Sequence[str], **kwargs: Any) -> int:
        nonlocal staged_now
        staged_now += rows.num_rows
        return int(stage_rows(stage, table, rows, key, **kwargs))

    async def counted_apply(changes: Any, *, mark: int | None = None) -> int:
        nonlocal staged_now, peak
        peak = max(peak, staged_now)
        applied = int(await apply_staged(changes, mark=mark))
        staged_now = 0
        return applied

    monkeypatch.setattr(world.published, "stage_rows", counted_stage)
    monkeypatch.setattr(world.published, "apply_staged", counted_apply)
    for state in ("IL", "TX", "VA"):
        world.write(_RESET, [(state, 100 + geo, geo) for geo in range(4)])

    passes = 0
    while passes < 10:
        passes += 1
        assert await world.follower.catch_up()
        stamp = world.follower.status().stamp
        if not isinstance(stamp, PartialStamp):
            break
        assert stamp.held, "a pass that held nothing back is the writer's stamp itself"
    assert peak <= 5, f"{peak} rows staged at once; the bound is 5"
    assert passes >= 3, f"one state a pass: {passes} passes"
    assert world.same()
    assert world.l3.statements[_RESET] == 0


# --- a start that meets a part a newer full swept applies each table once (0.96.2) ------------------------------------


async def test_a_start_whose_full_is_swept_part_way_applies_each_table_once(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a start that meets a part a newer full swept begins the whole full again: cobalt prod 2026-12-01, the
    restarted reports pod applied the same tables three times (lsf_projections' 9,040,089 rows each, 30-72 s and 6 GiB
    of the apply worker a time) while the writer's folds published fulls and swept the parts it read. The next look
    applies only the tables not yet applied; the one applied stays at the full it was loaded from, and the copy ends
    equal to L3, reading nothing of the opted-in tables from L3."""
    world = _World(_volume)
    rows = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
    for name in (_RESET, _OTHER, _PLAIN):
        world.l3.put(name, rows)
    publish_full_manifest(_volume, term=1, tables={name: _entry(_volume, name, rows, "inc:1") for name in _OPTED})
    applied: list[str] = []
    apply_staged = world.published.apply_staged

    async def counted_apply(changes: Any, *, mark: int | None = None) -> int:
        done = int(await apply_staged(changes, mark=mark))
        applied.extend(change.table for change in changes if change.whole)
        if applied == [_RESET]:
            # the writer folds twice while the start applies: two fulls of the same rows, the first one's parts swept
            for _ in range(2):
                publish_full_manifest(
                    _volume, term=1, tables={name: _entry(_volume, name, rows, "inc:1") for name in _OPTED}
                )
            for file in volume_fulls.deletable_full_files(_volume):
                (_volume / file).unlink()
        return done

    monkeypatch.setattr(world.published, "apply_staged", counted_apply)
    await world.follower.start()
    assert await world.follower.catch_up()
    assert sorted(name for name in applied if name in _OPTED) == sorted(_OPTED), f"applied whole: {applied}"
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert world.l3.statements[_OTHER] == 0


async def test_a_table_past_its_held_cap_whose_states_are_not_known_asks_the_writer_for_every_state(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table past its held cap whose states the copy cannot name (cobalt prod 2026-12-01 09:23:
    result_snapshots_by_id, its key naming no state, after a 1,076,850-row load) waits for the whole table's full and
    asks the writer for nothing: the writer's loads had nothing new to write, its fold never published the table, and
    every report answered empty for over ten minutes. The copy asks the writer to fold every state of it now
    (``EVERY_STATE``), and ends equal to L3 once that full is published, with no restart and no L3 read.

    Here the states go unnamed as the wait's own record leaves them: a load's intent whose key prefix names no state,
    so the wait it holds the table for reaches every state (the same unnamed reach as a key naming none)."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _StatesAsks()
    world = _World(_volume, recreate=asks)
    await world.started()
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.rows([{"state": "VA", "geo_id": 50, "votes": 5}], list(_NAMES))
    world.log.intent(_RESET, [{"geo_id": "50"}], write_delta_file(_volume, delta, f"w{world.writes}"), _LOADER)
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    for geo in range(1, 5):
        world.write(_RESET, [("VA", geo, 900 + geo)])
        await world.follower.catch_up()
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET]
    newest = f"inc:{world.log.count[_RESET]}"
    for _ in range(500):
        if asks.states:
            break
        await asyncio.sleep(0.01)
    assert asks.states, "the copy asked the writer for nothing: no fold publishes the table's full"
    assert asks.states[-1] == (_RESET, frozenset({EVERY_STATE}), newest), asks.states

    # the writer folded every state of the table past the newest change heard
    publish_full_manifest(
        _volume, term=2, tables={_RESET: _entry(_volume, _RESET, list(world.l3.held(_RESET)), newest)}
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


# --- a start applies only each state's open tail past its part (0.96.4) -----------------------------------------------


async def test_a_start_takes_no_key_of_a_state_its_part_already_holds(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a start's first catch-up takes every key since the table's floor (its oldest part) for every state:
    local start on 0.96.3 (2026-12-02), 1.21M keys for an 862k-row full. VA's part is at inc:10, IL's at inc:2, and
    inc:3..inc:10 touch both: the start takes none of VA's keys and only IL's of inc:3..inc:10, and the copy ends
    equal to L3, reading nothing of the opted-in table from L3."""
    world = _World(_volume)
    base = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
    for name in (_RESET, _OTHER, _PLAIN):
        world.l3.put(name, base)
    for step in range(2, 11):  # inc:2 .. inc:10, each touching both states
        world.write(_RESET, [("VA", 100 + step, step), ("IL", 100 + step, step)])
    assert await world.log.current(_RESET) == "inc:10"
    held = world.l3.held(_RESET)
    va = [r for r in held if r[0] == "VA"]
    il = [r for r in base if r[0] == "IL"] + [("IL", 102, 2)]
    entry = FullTable(
        version="inc:2",
        parts=(
            write_full_part(_volume, _RESET, "state:IL", _part_rows(il), "inc:2"),
            write_full_part(_volume, _RESET, "state:VA", _part_rows(va), "inc:10"),
        ),
    )
    publish_full_manifest(_volume, term=1, tables={_RESET: entry, _OTHER: _entry(_volume, _OTHER, base, "inc:1")})
    staged: dict[str, int] = {"VA": 0, "IL": 0}
    stage_rows = world.published.stage_rows

    def counted_stage(stage: str, table: str, rows: Any, key: Sequence[str], **kwargs: Any) -> int:
        if table == _RESET:
            for state in rows.column("state").to_pylist():
                staged[state] += 1
        return int(stage_rows(stage, table, rows, key, **kwargs))

    await world.follower.start()
    monkeypatch.setattr(world.published, "stage_rows", counted_stage)
    assert await world.follower.catch_up(), world.follower.status()

    assert staged == {"VA": 0, "IL": 8}, f"keys staged by state: {staged}"
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_a_pass_past_its_bound_says_the_rest_waits_for_the_next_pass_not_a_write(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass at a settled stamp that holds scopes back for PASS_STAGE_KEYS says they are held by a write in
    progress (local start on 0.96.3, 2026-12-02: "42 held by a write in progress" with no write running)."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5, raising=False)
    world = _World(_volume)
    await world.started()
    for state in ("IL", "TX", "VA"):
        world.write(_RESET, [(state, 100 + geo, geo) for geo in range(4)])

    assert await world.follower.catch_up()
    status = world.follower.status()
    assert isinstance(status.stamp, PartialStamp), "a pass past its bound holds scopes back"
    assert "write in progress" not in status.detail, status.detail
    assert "left for the next pass (backlog bound)" in status.detail, status.detail


async def test_a_reload_pins_its_full_so_a_writer_publishing_past_it_sweeps_no_part_it_reads_until_it_is_done(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy's reload from the volume reads a full the writer's sweep may delete under it: its beat must name
    the manifest it took (``CopyBeat.fulls``) from before its first part is read until its swap is done. Cobalt prod
    2026-12-02 10:50-10:52 UTC: during an LSF back fill the writer published a manifest every ~5 s and kept only the
    current one and the one before it, while ggvbk's reload of lsf_feed_why read its parts for ~25 s; three reloads
    failed on ``FileNotFoundError`` of a part swept under them, the fourth won by 0.4 s. Here the writer publishes three
    fulls past the one taken, sweeping after each as its fold rounds do, while the reload stages: no part it reads goes,
    and once it is done the next sweep deletes them."""
    nats = FakeNatsClient()
    reader = CopyBeats(KVLease(nats, pod_id="reports"))
    world = _World(_volume, beats=CopyBeats(KVLease(nats, pod_id="reports"), copy_id="copy-a"))
    await world.started()
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL", "state:TX")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full

    def full(term: int) -> None:
        publish_full_manifest(
            _volume,
            term=term,
            tables={
                _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at),
                _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
            },
        )

    published: list[int] = []
    missed: list[str] = []
    real = volume_fulls.VolumeFulls.stage

    async def staging(self: VolumeFulls, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("whole_kind") == "recovery" and not published:
            # the writer's back fill: a fold round publishes past the full the reload took, then sweeps with the pins
            # it read, three times before the reload reads its first part
            for term in (3, 4, 5):
                full(term)
                pins = (await reader.positions()).pinned_fulls()
                for file in deletable_full_files(_volume, pinned=pins):
                    (_volume / file).unlink(missing_ok=True)
                published.append(term)
        try:
            return await real(self, *args, **kwargs)
        except FileNotFoundError as exc:
            missed.append(str(exc))
            raise

    full(2)
    taken = current_full_manifest(_volume)
    assert taken is not None
    monkeypatch.setattr(volume_fulls.VolumeFulls, "stage", staging)
    await world.reloaded(_RESET)
    assert published == [3, 4, 5]
    assert missed == [], f"a part of the full the reload took was swept under it: {missed}"
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0

    pins = (await reader.positions()).pinned_fulls()
    assert pins == (), f"the reload is done and its pin is still in the beat: {pins}"
    listed = deletable_full_files(_volume, pinned=pins)
    assert f".fulls/manifests/{taken.name}" in listed, "the reload is done and the sweep still keeps its full"
    assert {part.file for part in taken.tables[_RESET].parts} <= set(listed)
    world.follower.stop()


async def test_a_later_record_applying_a_loads_intent_file_ends_its_wait_before_its_changes_count_toward_the_cap(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table waiting for a load's intent file counts the changes of the later record that applies that same
    file, and of the records after it, as held behind the file: the cap trips and the states are reloaded whole from
    the full though the wait was over. Cobalt prod 2026-12-02 10:49:14-16 UTC: lsf_feed_why waited 2 s for an intent
    the writer answered ``superseded``; the walk between applied the hub's later record naming the file and the back
    fill's next loads, 510,720 held past the 500,000 cap, and 46 states were reloaded whole. The later record ends the
    wait as it is heard, before its keys: nothing is held, nothing read from L3 or the full."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    world = _World(_volume)
    await world.started()
    loaded = [("VA", 50 + geo, geo) for geo in range(4)]
    _intent(world, _RESET, "VA", loaded)
    file = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert file is not None
    await world.follower.catch_up()
    assert "file_unconfirmed" in world.follower.status().waiting_for_file[_RESET]

    # one walk: the hub's confirmed record naming the same file, then the back fill's next load of the state
    world.l3.db.execute(f"DELETE FROM {_RESET} WHERE state = ?", ["VA"])  # noqa: S608
    world.l3.put(_RESET, loaded)
    world.log.clear(_RESET, [{"state": "VA"}], file)
    world.lock.commit("state:VA")
    world.write(_RESET, [("VA", 60 + geo, 9) for geo in range(4)])
    assert await world.follower.catch_up()

    assert _RESET not in world.follower.status().waiting_for_full, "the cap tripped on a wait a later record ended"
    assert not world.follower.status().waiting_for_file
    assert not REGISTRY.get_sample_value("copy_follower_held_while_waiting_changes", {"table": _RESET})
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_a_loads_intent_wait_no_later_record_ends_still_stops_holding_at_its_cap(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the held cap's memory bound gives way for a load's intent wait that never ends (no later record names
    its file, the writer never answers): past the cap it must stop holding and wait for the writer's full, as every
    wait does (the bound the cap exists for: each held change is kept in memory until the file reads, with no end if it
    never does)."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    world = _World(_volume)
    await world.started()
    _intent(world, _RESET, "VA", [("VA", 50, 5)])
    await world.follower.catch_up()
    assert "file_unconfirmed" in world.follower.status().waiting_for_file[_RESET]
    for geo in range(4):
        world.write(_RESET, [("VA", 60 + geo, 9)])
        await world.follower.catch_up()
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET], world.follower.status()
    assert world.l3.statements[_RESET] == 0


async def test_a_busy_copys_pins_only_beat_is_renewed_each_interval_so_a_quiet_replicas_recovery_never_takes_its_pin(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy's beat is renewed only when a whole interval passes with no change: in the prod state of a back
    fill (a change every few seconds, a pins-only beat, ``CopyBeats(marks=False)``, which puts nothing on a change) a
    busy copy never put, so after the stale time a quieter replica's recovery removed its beat and the pin of the full
    its reload was reading, and the busy copy never ran the recovery itself. Flips too if the beat is put once a change
    rather than about once an interval, busy or quiet. Scaled: an interval of 0.2 s, a stale time of 1 s, a change
    every 0.05 s."""
    nats = FakeNatsClient()
    beats = CopyBeats(
        KVLease(nats, pod_id="reports"), copy_id="copy-a", stale_seconds=1.0, beat_seconds=0.2, marks=False
    )
    quiet = CopyBeats(
        KVLease(nats, pod_id="reports"), copy_id="copy-b", stale_seconds=1.0, beat_seconds=0.2, marks=False
    )
    reader = CopyBeats(KVLease(nats, pod_id="reports"), stale_seconds=1.0, beat_seconds=0.2)
    puts: list[float] = []
    recoveries: list[float] = []
    lease = KVLease(nats, pod_id="reports")
    bucket = await lease.bucket()
    own = lease.stored_key("delta-copies.copy-a")
    put, recover = bucket.put, beats.recover_pass

    async def counted_put(*, key: str, value: bytes, **kwargs: Any) -> Any:
        if key == own:
            puts.append(time.monotonic())
        return await put(key=key, value=value, **kwargs)

    async def counted_recover() -> tuple[str, ...]:
        recoveries.append(time.monotonic())
        return await recover()

    monkeypatch.setattr(bucket, "put", counted_put)
    monkeypatch.setattr(beats, "recover_pass", counted_recover)
    world = _World(_volume, beats=beats)
    await world.started()
    run = asyncio.create_task(world.follower.run())
    await quiet.register()

    async def quiet_replica() -> None:
        # the other replica, idle: its beat renewed and the recovery run each interval
        while True:
            await quiet.beat({}, renew=True)
            await quiet.recover_pass()
            await asyncio.sleep(0.2)

    other = asyncio.create_task(quiet_replica())
    await beats.pin_full("full-00000000000000000009-00000000000000000001.json")
    changes = 0
    began = time.monotonic()
    try:
        while time.monotonic() - began < 2.5:
            changes += 1
            world.write(_OTHER, [("VA", changes % 4, changes)])
            world.follower.poke()
            await asyncio.sleep(0.05)
        busy = [at for at in puts if at >= began]
        assert (await reader.positions()).pinned_fulls() == ("full-00000000000000000009-00000000000000000001.json",), (
            "a quiet replica's recovery took a busy copy's beat and the pin of the full its reload reads"
        )
        assert changes >= 30
        # about one put an interval (12.5 in 2.5 s), never one a change
        assert 8 <= len(busy) <= 18, f"{len(busy)} puts in 2.5 s busy for {changes} changes"
        assert len([at for at in recoveries if at >= began]) >= 8, "the busy copy never ran the recovery"
        quiet_from = time.monotonic()
        await asyncio.sleep(1.0)
        idle = [at for at in puts if at >= quiet_from]
        assert 3 <= len(idle) <= 7, f"{len(idle)} puts in 1 s quiet"
    finally:
        other.cancel()
        run.cancel()
        await asyncio.gather(other, run, return_exceptions=True)


#: ``results``' totals by state, derived by the copy's hooks (``copy_hooks.TotalsOf``) and kept in its checkpoint
_TOTALS = FollowedTable(
    name=copy_hooks.VOTE_TOTALS,
    key=("state",),
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
        Column(name="how", column_type=STRING_TYPE),
    ),
    scope=("state", "state:"),
)


async def _derived_replica(
    volume: Path, l3: _L3, log: _Log, lock: _Scopes, store: _Store, pointers: _Pointers, owner: str
) -> tuple[SharedCopy, CopyFollower, CopyCheckpoints]:
    """a replica starting from the volume whose copy derives :data:`_TOTALS` from ``results`` and whose checkpoint
    holds ``plain`` and the derived table (the opted-in tables' full is on the volume alone)."""
    tables = [_followed(_RESET), _followed(_OTHER), _followed(_PLAIN)]
    totals = (copy_hooks.VOTE_TOTALS_SCHEMA, PartRule(copy_hooks.VOTE_TOTALS, ("state",), scope_column="state"))
    shared = await SharedCopy(
        tables,
        derived={copy_hooks.VOTE_TOTALS: totals},
        hooks=copy_hooks.TotalsOf(_RESET),
        preload=(copy_hooks.__name__,),
    ).started()
    checkpoints = CopyCheckpoints(
        name="derived",
        tables=[_followed(_PLAIN), _TOTALS],
        backend=shared.copy,
        store=store,
        pointers=pointers,
        retire=store.retire,
        owner=owner,
        encode_stamp=lambda stamp: {"version": stamp.version, "epochs": stamp.epochs},
        decode_stamp=lambda data: SimpleNamespace(**data, pending=frozenset()),
    )
    registry = CollectionRegistry()
    for name in (_RESET, _OTHER, _PLAIN):
        registry.follow_generation(name)
    follower = CopyFollower(
        registry,
        tables,
        shared.copy,
        l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=50,
        stamp_table="scope_epochs",
        checkpoints=checkpoints,
        fulls=VolumeFulls(volume, [_followed(_RESET), _followed(_OTHER)], poll_seconds=0.01),
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    return shared, follower, checkpoints


def _totals_part(store: _Store, checkpoint: Checkpoint, state: str) -> list[tuple[Any, ...]]:
    """the derived table's rows a checkpoint holds of one state."""
    rows: list[tuple[Any, ...]] = []
    for name, scope, _ in checkpoint.tables[copy_hooks.VOTE_TOTALS].parts:
        if scope == f"state:{state}":
            part = ipc.open_stream(store.objects[name]).read_all()
            rows.extend(zip(*(part.column(c).to_pylist() for c in ("state", "votes", "how")), strict=True))
    return sorted(rows)


async def test_a_start_from_the_volume_serves_every_derived_row_whatever_its_checkpoint_held(_volume: Path) -> None:
    """a copy starting from the volume whose checkpoint holds its derived tables: its start loads them from the
    checkpoint, then settles every state whole from the volume's full, so it serves every derived row as the full and
    the log hold them, whatever the checkpoint held; and it is never a start wholly from the checkpoint (False), so a
    checkpoint's derived rows are never served as they are."""
    l3, log, lock, store, pointers = _L3(), _Log(), _Scopes(), _Store(), _Pointers()
    rows = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
    for name in (_RESET, _OTHER, _PLAIN):
        l3.put(name, rows)
    publish_full_manifest(_volume, term=1, tables={name: _entry(_volume, name, rows, "inc:1") for name in _OPTED})
    first, writer, checkpoints = await _derived_replica(_volume, l3, log, lock, store, pointers, "a")
    assert not await writer.start()
    assert await writer.catch_up()
    await writer.checkpointed()
    newest = Checkpoint.decode(next(iter(pointers.entries.values()))[0])
    assert _totals_part(store, newest, "VA") == [("VA", 46, "whole")]
    # VA's results move; the writer derives VA again as it applies, and no checkpoint is due (one row of many)
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.rows([dict(zip(_NAMES, ("VA", 0, 1000), strict=True))], list(_NAMES))
    l3.put(_RESET, [("VA", 0, 1000)])
    log.commit(_RESET, [("VA", 0)], delta_file=write_delta_file(_volume, delta, "w1"))
    lock.commit("state:VA")
    assert await writer.catch_up()
    assert first.rows(copy_hooks.VOTE_TOTALS) == [("IL", 86, "whole"), ("VA", 1036, "change")]
    # the writer folds VA's change into a new full; a second replica starts from it and the checkpoint
    moved = [("VA", 0, 1000)] + [r for r in rows if r != ("VA", 0, 10)]
    publish_full_manifest(_volume, term=1, tables={name: _entry(_volume, name, moved, "inc:2") for name in _OPTED})
    second, follower, _ = await _derived_replica(_volume, l3, log, lock, store, pointers, "b")
    assert not await follower.start()  # never wholly from the checkpoint: a start from the volume settles whole
    assert await follower.catch_up()
    assert second.rows(copy_hooks.VOTE_TOTALS) == [("IL", 86, "whole"), ("VA", 1036, "whole")]


# --- an aged-out copy catches up from the durable list (owner's ruling 2026-12-04) ----------------------------------
#
# A copy whose mark the epoch log's retention passed used to wait for the writer's recovered full and reload the table
# whole off the volume. The list of the table's records, kept as long as the files, names every file it missed: it is
# read from the mark and each file applied in the list's order, then the log is followed from where the list ends. Only
# a list that cannot answer (typed) still recovers, decided before anything is applied.


def _list(world: _World, tokens: Sequence[str], *, starts_after: str = "inc:1", table: str = _RESET) -> None:
    """the writer's durable list of ``table``: an entry a record, in log order, from position 1."""
    entries = tuple(delta_list_entry(k, world.log.records[(table, token)]) for k, token in enumerate(tokens, 1))
    as_the_pool(append_delta_list_job, str(world.volume), table, "inc", starts_after, entries)


def _wrote(world: _World, rows: list[tuple[str, int, int]], table: str = _RESET) -> str:
    """a commit of ``rows`` (:meth:`_World.write`); its epoch."""
    world.write(table, rows)
    return f"inc:{world.log.count[table]}"


def _from_list_answers(monkeypatch: pytest.MonkeyPatch, world: _World) -> list[ListCatchUp]:
    """every answer the registry's catch-up from the list gives, in order."""
    answers: list[ListCatchUp] = []
    real = world.registry.catch_up_from_list

    async def recorded(*args: Any, **kwargs: Any) -> ListCatchUp:
        answer = await real(*args, **kwargs)
        answers.append(answer)
        return answer

    monkeypatch.setattr(world.registry, "catch_up_from_list", recorded)
    return answers


@pytest.mark.parametrize("stamped", [False, True], ids=["no_epoch", "holding_the_row_epoch"])
async def test_an_aged_out_copy_catches_up_from_the_list_with_no_whole_reload_and_no_part_of_the_full_read(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, stamped: bool
) -> None:
    """Flips if a copy whose mark the log's retention passed, with the table's list holding every record since,
    waits for the writer's full, reloads the table whole (``collection_whole_reloads_total``), opens any part of the
    full, reads L3, or does not end equal to L3 and following the log on from the list's end. A copy holding the row
    epoch (2026-12-05) holds each listed file row's epoch, the last write's of a key, and its other rows' unknown (null,
    as its start's full loaded them)."""
    world = _World(_volume, stamped=stamped)
    await world.started()
    read = _parts_read(monkeypatch, world)
    before = _reloads()
    tokens = [
        _wrote(world, [("VA", 1, 111), ("IL", 2, 222)]),
        _wrote(world, [("VA", 3, 333)]),
        _wrote(world, [("IL", 0, 1), ("VA", 0, 2)]),
    ]
    _list(world, tokens)
    world.log.age_out(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert _RESET not in world.follower.status().waiting_for_full
    assert world.registry.behind_reason(_RESET) is None
    assert _counted(before) == {}, "a whole reload"
    assert read == [], "a part of the full was opened"
    assert world.l3.statements[_RESET] == 0
    # the log is followed on from the list's end
    world.write(_RESET, [("VA", 2, 999)])
    assert await world.follower.catch_up()
    assert world.same()
    assert _counted(before) == {} and read == [] and world.l3.statements[_RESET] == 0
    if stamped:
        written = {("VA", 1): 1001, ("IL", 2): 1001, ("VA", 3): 1002, ("IL", 0): 1003, ("VA", 0): 1003, ("VA", 2): 1004}
        assert world.epochs() == {**dict.fromkeys(world.epochs(), None), **written}
    world.follower.stop()


async def test_a_catch_up_from_the_list_keeps_each_entry_s_range_of_row_stamps_beside_its_file(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a catch-up from the list does not answer each applied entry's range of row stamps as the entry says it
    (``s_min``, ``s_max``; None for an entry from a writer before ``s_max``), beside its file: the copy keeps it with
    the epoch's file for the as-it-is check's range rule (fast-path order 2, 2026-12-05), the log no longer holding
    the record."""
    world = _World(_volume)
    await world.started()
    tokens = [_wrote(world, [("VA", 1, 111)]), _wrote(world, [("VA", 2, 222)])]
    said = {tokens[0]: (5_000, 5_004), tokens[1]: (6_000, None)}
    for token, (low, high) in said.items():
        record = world.log.records[(_RESET, token)]
        world.log.records[(_RESET, token)] = record.model_copy(update={"s_min": low, "s_max": high})
    _list(world, tokens)
    world.log.age_out(_RESET)
    answers = _from_list_answers(monkeypatch, world)
    assert await world.follower.catch_up()
    (answer,) = answers
    assert [epoch for epoch, _, _ in answer.files] == tokens
    assert answer.ranges == tuple((token, *said[token]) for token in tokens), answer
    assert world.same()
    world.follower.stop()


async def test_the_list_s_files_are_applied_in_its_order_so_the_later_write_and_the_write_after_a_clear_win(
    _volume: Path,
) -> None:
    """Flips if the files a catch-up from the list applies are applied in any order but the list's (the log's): every
    applier lets the last file win, so the same key written by two listed commits must end at the later one's value,
    and a clear followed by a write must leave only the write."""
    world = _World(_volume)
    await world.started()
    tokens = [_wrote(world, [("VA", 1, 111)]), _wrote(world, [("VA", 1, 222)])]
    tokens.append(world.clear(_RESET, "IL"))
    tokens.append(_wrote(world, [("IL", 1, 5)]))
    _list(world, tokens)
    world.log.age_out(_RESET)
    assert await world.follower.catch_up()
    assert ("VA", 1, 222) in world.copy(_RESET) and ("VA", 1, 111) not in world.copy(_RESET)
    assert [row for row in world.copy(_RESET) if row[0] == "IL"] == [("IL", 1, 5)]
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_listed_reset_is_applied_from_its_file_between_the_writes_before_and_after_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset the list names, whose file says the clear, is not applied from that file in its place in the
    list (a write before it left standing, the reset's own rows or a write after it lost), or sends the copy to wait
    for a full or reload the table whole."""
    world = _World(_volume)
    await world.started()
    before = _reloads()
    tokens = [_wrote(world, [("VA", 1, 111)])]
    world.writes += 1
    cleared = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    cleared.clears_table()
    cleared.rows([dict(zip(_NAMES, ("OH", 1, 50), strict=True))], list(_NAMES))
    reset_file = write_delta_file(_volume, cleared, f"w{world.writes}")
    world.l3.reset(_RESET, [("OH", 1, 50)])
    world.log.count[_RESET] += 1
    reset = f"inc:{world.log.count[_RESET]}"
    world.log.records[(_RESET, reset)] = EpochChange(
        table=_RESET, token=reset, whole_table=True, reason=RESET_REASON, delta_file=reset_file
    )
    world.lock.commit("state:VA", "state:IL", "state:OH")
    tokens.append(reset)
    tokens.append(_wrote(world, [("OH", 2, 60)]))
    _list(world, tokens)
    read: list[str] = []
    real_keys = read_delta_file_keys

    def counted_keys(path: Path, **kwargs: Any) -> Any:
        read.append(path.relative_to(_volume).as_posix())
        return real_keys(path, **kwargs)

    monkeypatch.setattr(registry_module, "read_delta_file_keys", counted_keys)
    world.log.age_out(_RESET)
    assert await world.follower.catch_up()
    assert world.copy(_RESET) == [("OH", 1, 50), ("OH", 2, 60)]
    assert world.same()
    assert _RESET not in world.follower.status().waiting_for_full
    assert _counted(before) == {}
    assert world.l3.statements[_RESET] == 0
    # each listed file's keys read once: the read that found the reset's file says the clear is the one it is applied
    # from, never a second read between that check and the drop
    assert read.count(reset_file) == 1, read
    assert sorted(read) == sorted(str(world.log.records[(_RESET, token)].delta_file) for token in tokens), read
    world.follower.stop()


@pytest.mark.parametrize(
    "case", ["no_list", "before_list", "list_gap", "list_behind_log", "no_file_named", "file_missing"]
)
async def test_an_aged_out_copy_whose_list_cannot_answer_still_waits_for_the_full_and_applies_nothing(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Flips if an aged-out copy whose list cannot give every record since its mark (no list, a mark before the list's
    start, a gap, the log let go past the list's end, a record naming no file, a file not on the volume) applies any of
    the list's files, reads L3, or does anything but wait for the writer's recovered full as before; or if the list's
    answer is not the typed reason, decided with nothing applied."""
    world = _World(_volume)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    held = world.copy(_RESET)
    tokens = [_wrote(world, [("VA", 1, 111)]), _wrote(world, [("IL", 2, 222)])]
    if case == "no_file_named":
        tokens.append(world.log.unfiled(_RESET, [{"state": "VA"}]))
    else:
        tokens.append(_wrote(world, [("VA", 3, 333)]))
    if case == "before_list":
        as_the_pool(
            append_delta_list_job,
            str(_volume),
            _RESET,
            "inc",
            tokens[0],
            tuple(delta_list_entry(k, world.log.records[(_RESET, t)]) for k, t in enumerate(tokens[1:], 1)),
        )
    elif case == "list_gap":
        gap = (delta_list_gap(1, "inc:1", tokens[1]), delta_list_entry(2, world.log.records[(_RESET, tokens[2])]))
        as_the_pool(append_delta_list_job, str(_volume), _RESET, "inc", "inc:1", gap)
    elif case == "list_behind_log":
        _list(world, tokens[:1])
    elif case != "no_list":
        _list(world, tokens)
    if case == "file_missing":
        file = world.log.records[(_RESET, tokens[1])].delta_file
        assert file is not None
        (_volume / file).unlink()
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    assert world.copy(_RESET) == held, "a file was applied before the list's answer was known"
    assert world.l3.statements[_RESET] == 0
    assert [(a.reason, a.recover, a.files) for a in answers] == [(case, True, ())]
    world.follower.stop()


async def test_an_aged_out_copy_whose_list_is_not_begun_waits_reads_no_notes_and_catches_up_once_it_is(
    _volume: Path,
) -> None:
    """Flips if an aged-out copy whose writer has begun the table's list but not this log's (``list_not_started``)
    waits for a full, turns to the change notes, or applies anything, rather than waiting and reading the list again
    next pass; or does not catch up from the list once the writer writes it."""
    world = _World(_volume)
    await world.started()
    held = world.copy(_RESET)
    tokens = [_wrote(world, [("VA", 1, 111)]), _wrote(world, [("IL", 2, 222)])]
    begin_delta_list_job(str(_volume), [_RESET])
    world.log.age_out(_RESET)
    assert not await world.follower.catch_up()
    status = world.follower.status()
    assert status.behind.get(_RESET) == LIST_NOT_STARTED, status.behind
    assert _RESET not in status.waiting_for_full
    assert world.copy(_RESET) == held
    _list(world, tokens)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_an_aged_out_copy_meeting_an_unconfirmed_listed_file_waits_for_it_as_the_walk_does(
    _volume: Path,
) -> None:
    """Flips if a listed failed load request's file, not confirmed by the writer, is applied from the list, or sends
    the copy to wait for a full, rather than the wait for that file the log's walk gives it."""
    world = _World(_volume)
    await world.started()
    tokens = [_wrote(world, [("VA", 1, 111)])]
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": "IL"}])
    delta.rows([dict(zip(_NAMES, ("IL", 7, 7), strict=True))], list(_NAMES))
    unconfirmed = write_delta_file(_volume, delta, f"w{world.writes}")
    tokens.append(world.log.intent(_RESET, [{"state": "IL"}], unconfirmed, "loader"))
    _list(world, tokens)
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    status = world.follower.status()
    assert _RESET in status.waiting_for_file, status
    assert _RESET not in status.waiting_for_full
    assert ("IL", 7, 7) not in world.copy(_RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_an_aged_out_copys_wait_for_an_unconfirmed_listed_file_holds_none_of_its_copy_only_drops_states(
    _volume: Path,
) -> None:
    """Flips if an aged-out copy waiting for a listed failed load request's unconfirmed file holds the states of the
    copy-only drops the file carries (the load's last request names its drops in its file) as well as the states it
    clears: a failed request's drops never apply (the writer's confirm leaves them out), and the log's walk holds only
    the record's prefixes, so VA stayed held until the confirm for nothing (seen 2026-12-05). The wait holds IL alone."""
    world = _World(_volume)
    await world.started()
    tokens = [_wrote(world, [("VA", 1, 111)])]
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": "IL"}])
    delta.rows([dict(zip(_NAMES, ("IL", 7, 7), strict=True))], list(_NAMES))
    delta.copy_clears([{"state": "VA", "geo_id": 3}])
    unconfirmed = write_delta_file(_volume, delta, f"w{world.writes}")
    assert read_delta_file_keys(_volume / unconfirmed, table=_RESET).copy_only == (1,), "the drop is in the file"
    tokens.append(world.log.intent(_RESET, [{"state": "IL"}], unconfirmed, "loader"))
    world.lock.commit("state:IL")
    _list(world, tokens)
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    assert unconfirmed in world.follower.status().waiting_for_file.get(_RESET, "")

    world.write(_OTHER, [("IL", 9, 9)])
    await world.follower.catch_up()

    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp), f"labelled {stamp!r} while a load's file is unconfirmed"
    assert "state:IL" in stamp.held, "the load's own state stays at the epoch the copy holds"
    assert "state:VA" not in stamp.held, f"a failed request's copy-only drop's state is held: {sorted(stamp.held)}"
    assert ("VA", 3, 13) in world.copy(_RESET), "a failed request's drop was applied"
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_an_aged_out_copy_applies_a_confirmed_listed_files_copy_only_drops(_volume: Path) -> None:
    """Flips if an aged-out copy catching up from the list leaves out a confirmed listed file's copy-only drops: a
    successful load's drops are meant for every copy, so the dropped key leaves the copy while L3 keeps it, as the log's
    walk applies them."""
    world = _World(_volume)
    await world.started()
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.rows([dict(zip(_NAMES, ("VA", 5, 555), strict=True))], list(_NAMES))
    delta.copy_clears([{"state": "VA", "geo_id": 3}])
    file = write_delta_file(_volume, delta, f"w{world.writes}")
    world.l3.put(_RESET, [("VA", 5, 555)])
    token = world.log.commit(_RESET, [("VA", 5)], delta_file=file)
    world.lock.commit("state:VA")
    _list(world, [token])
    world.log.age_out(_RESET)
    assert await world.follower.catch_up()
    copy = world.copy(_RESET)
    assert ("VA", 5, 555) in copy
    assert ("VA", 3, 13) not in copy, "a successful load's copy-only drop was not applied"
    assert ("VA", 3, 13) in world.l3.held(_RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


@pytest.mark.parametrize("why", ["file_missing", "file_unreadable"])
async def test_an_aged_out_copy_meeting_an_unconfirmed_listed_file_missing_or_unreadable_waits_for_it_as_the_walk_does(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Flips if a listed failed load request's file, not confirmed by the writer and missing from the volume or
    unreadable there, sends the copy to wait for a full (a recovery, ``file_missing``) rather than the wait for that
    file the log's walk gives it (the writer writes an unconfirmed file again from L3, so it comes back); or if
    anything of it is applied, or L3 is read."""
    world = _World(_volume)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    before = _reloads()
    tokens = [_wrote(world, [("VA", 1, 111)])]
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": "IL"}])
    delta.rows([dict(zip(_NAMES, ("IL", 7, 7), strict=True))], list(_NAMES))
    unconfirmed = write_delta_file(_volume, delta, f"w{world.writes}")
    tokens.append(world.log.intent(_RESET, [{"state": "IL"}], unconfirmed, "loader"))
    _list(world, tokens)
    if why == "file_missing":
        (_volume / unconfirmed).unlink()
    else:
        (_volume / unconfirmed).write_bytes(b"not a delta file")
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    status = world.follower.status()
    assert _RESET not in status.waiting_for_full, status.waiting_for_full
    assert unconfirmed in status.waiting_for_file.get(_RESET, ""), status.waiting_for_file
    assert why in status.waiting_for_file[_RESET], status.waiting_for_file
    assert [(a.reason, a.recover) for a in answers] == [(None, False)], answers
    assert ("IL", 7, 7) not in world.copy(_RESET)
    assert _counted(before) == {}, "a whole reload"
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_an_aged_out_catch_up_from_the_list_reads_only_the_rows_that_changed_on_a_million_row_table(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if catching a million-row table up from the list, 5 rows changed over 3 commits since the copy's mark,
    reads more than those 5 rows from the delta files, opens more than ceil(3 / 128) + 1 list blocks for the range
    beyond the position lookup's (at most 2 on a one-block list), opens any part of the full, reloads the table whole
    or reads L3."""
    world = _World(_volume)

    def set_up() -> None:
        # off the loop: a million rows put and written is seconds of CPU the loop-stall guard would see
        big = [("VA", i, i) for i in range(1_000_000)]
        small = [("IL", i, 20 + i) for i in range(4)]
        world.l3.put(_RESET, big + small)
        for name in (_OTHER, _PLAIN):
            world.l3.put(name, small)
        publish_full_manifest(
            _volume,
            term=1,
            tables={
                _RESET: _entry(_volume, _RESET, big + small, "inc:1"),
                _OTHER: _entry(_volume, _OTHER, small, "inc:1"),
            },
        )

    await asyncio.to_thread(set_up)
    await world.follower.start()
    assert await world.follower.catch_up()
    world.l3.statements = dict.fromkeys(world.l3.statements, 0)
    read = _parts_read(monkeypatch, world)
    before = _reloads()
    answers = _from_list_answers(monkeypatch, world)
    keys_read: list[int] = []
    real_keys = read_delta_file_keys

    def counted_keys(path: Path, **kwargs: Any) -> Any:
        reach = real_keys(path, **kwargs)
        keys_read.append(reach.keys.num_rows)
        return reach

    monkeypatch.setattr(registry_module, "read_delta_file_keys", counted_keys)
    tokens = [
        _wrote(world, [("VA", 10, -1), ("VA", 20, -2)]),
        _wrote(world, [("IL", 1, -3)]),
        _wrote(world, [("VA", 999_999, -4), ("IL", 3, -5)]),
    ]
    _list(world, tokens)
    world.log.age_out(_RESET)
    assert await world.follower.catch_up()
    (answer,) = answers
    assert answer.reason is None and not answer.recover
    assert [epoch for epoch, _, _ in answer.files] == tokens
    files_rows = sum(read_volume_file(_volume / file).num_rows for _, file, _ in answer.files)
    assert files_rows == 5 and sum(keys_read) <= 5, (files_rows, keys_read)
    assert answer.range_blocks <= math.ceil(3 / 128) + 1, answer
    assert answer.position_blocks <= 2, answer
    assert read == [] and _counted(before) == {} and world.l3.statements[_RESET] == 0
    with world.backend.read_snapshot() as cursor:
        held = {
            (state, geo): votes
            for state, geo, votes in cursor.execute(
                f"SELECT state, geo_id, votes FROM {_RESET} WHERE geo_id IN (1, 3, 10, 11, 20, 999999)"  # noqa: S608
            ).fetchall()
        }
    assert held == {
        ("IL", 1): -3,
        ("IL", 3): -5,
        ("VA", 1): 1,
        ("VA", 3): 3,
        ("VA", 10): -1,
        ("VA", 11): 11,
        ("VA", 20): -2,
        ("VA", 999_999): -4,
    }
    world.follower.stop()


@pytest.mark.parametrize("case", ["thinned", "incarnation", "list_mismatch"])
async def test_an_aged_out_copy_whose_list_is_thinned_of_another_log_or_disagrees_waits_for_the_full_applying_nothing(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Flips if an aged-out copy whose list was thinned past its mark (the fold deleted the files of the list's oldest
    block and removed it), whose list answers for another log than the one the copy reads, or whose list's blocks
    disagree with themselves, applies any of the list's files, reads L3, or does anything but wait for the writer's
    recovered full as before; or if the list's answer is not that typed reason, decided with nothing applied."""
    world = _World(_volume)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    held = world.copy(_RESET)
    if case == "thinned":
        # 128 records: block 0 (positions 1 to 127) full, block 1 holding the newest; the fold took block 0's files
        tokens = [world.log.commit(_RESET, [("VA", n)], delta_file=f"{_RESET}/gone{n}.arrow") for n in range(1, 129)]
        _list(world, tokens)
        assert as_the_pool(thin_delta_list_job, str(_volume), _RESET, "inc") == (1, 1)
    else:
        tokens = [_wrote(world, [("VA", 1, 111)]), _wrote(world, [("IL", 2, 222)]), _wrote(world, [("VA", 3, 333)])]
        _list(world, tokens)
    if case == "incarnation":
        # the list read answers where it ends under another log than the generation the copy read
        real = delta_list_listed

        async def another_log(*args: Any, **kwargs: Any) -> Any:
            listed = await real(*args, **kwargs)
            assert listed.reached is not None
            count = listed.reached.token.rpartition(":")[2]
            return dataclasses.replace(listed, reached=dataclasses.replace(listed.reached, token=f"other:{count}"))

        monkeypatch.setattr(registry_module, "delta_list_listed", another_log)
    elif case == "list_mismatch":
        # the block's entries out of their places: the list is never read past
        block = _volume / _RESET / "records" / "inc" / "0.json"
        body = json.loads(block.read_bytes())
        body["entries"].reverse()
        block.write_text(json.dumps(body))
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    assert world.copy(_RESET) == held, "a file was applied before the list's answer was known"
    assert world.l3.statements[_RESET] == 0
    assert [(a.reason, a.recover, a.files) for a in answers] == [(case, True, ())]
    world.follower.stop()


async def test_an_aged_out_copy_meeting_an_owed_listed_file_waits_applying_nothing_then_catches_up_once_it_is_written(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a listed reset whose file its table's owner still owes (not yet written) sends the copy to wait for a
    full, reloads the table whole, applies any of the list's files (the write before the reset included), or reads L3,
    rather than waiting on the owed file as the log's walk does (``owed_file``); or if, once the owner has written the
    file, the copy does not catch up from the list to equal L3 with no whole reload."""
    world = _World(_volume)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    before = _reloads()
    held = world.copy(_RESET)
    tokens = [_wrote(world, [("VA", 1, 111)])]
    owed = owed_delta_file_name(_RESET)
    world.l3.reset(_RESET, [])
    world.log.count[_RESET] += 1
    reset = f"inc:{world.log.count[_RESET]}"
    world.log.records[(_RESET, reset)] = EpochChange(
        table=_RESET,
        token=reset,
        whole_table=True,
        reason=RESET_REASON,
        delta_file=owed,
        delta_file_unconfirmed=True,
        delta_file_owed="cleared",
    )
    world.lock.commit("state:VA", "state:IL")
    tokens.append(reset)
    tokens.append(_wrote(world, [("OH", 2, 60)]))
    _list(world, tokens)
    world.log.age_out(_RESET)
    assert not await world.follower.catch_up()
    status = world.follower.status()
    assert status.behind.get(_RESET) == OWED_FILE_WAIT, status.behind
    assert _RESET not in status.waiting_for_full
    assert world.copy(_RESET) == held, "a file was applied while one the list names is owed"
    assert [(a.reason, a.recover, a.files) for a in answers] == [(OWED_FILE_WAIT, False, ())]
    # the owner writes the clear it owes, marked confirmed
    cleared = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    cleared.clears_table()
    write_delta_file(_volume, cleared, owed.rpartition("/")[2].removesuffix(".arrow"), confirmed=True)
    assert await world.follower.catch_up()
    assert world.copy(_RESET) == [("OH", 2, 60)]
    assert world.same()
    assert _RESET not in world.follower.status().waiting_for_full
    assert [(a.reason, a.recover) for a in answers[1:]] == [(None, False)]
    assert _counted(before) == {}, "a whole reload"
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_listed_file_gone_between_its_check_and_its_read_applies_nothing_and_recovers_as_one_missing_at_the_check(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a listed file present when the list's files are checked on the volume, then deleted (a fold that
    deletes, after the check and before its keys are read), leaves anything of the catch-up applied, is told to the copy as a lost
    file of unknown keys (a ``lost_file`` whole reload), or ends anywhere but where a file missing at the check ends:
    the typed ``file_missing``, nothing applied, the wait for the writer's recovered full."""
    world = _World(_volume)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    before = _reloads()
    held = world.copy(_RESET)
    tokens = [_wrote(world, [("VA", 1, 111)]), _wrote(world, [("IL", 2, 222)]), _wrote(world, [("VA", 3, 333)])]
    _list(world, tokens)
    gone = world.log.records[(_RESET, tokens[1])].delta_file
    assert gone is not None
    real_keys = read_delta_file_keys

    def deleted_after_the_check(path: Path, **kwargs: Any) -> Any:
        # every file was on the volume at the existence check; a fold deletes this one before its keys are read
        (_volume / gone).unlink(missing_ok=True)
        return real_keys(path, **kwargs)

    monkeypatch.setattr(registry_module, "read_delta_file_keys", deleted_after_the_check)
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    assert world.copy(_RESET) == held, "a file was applied by a catch-up that could not finish"
    assert [(a.reason, a.recover, a.files) for a in answers] == [("file_missing", True, ())]
    assert _RESET in world.follower.status().waiting_for_full
    assert _counted(before) == {"lost_log": 1.0}, "not the recovery a file missing at the check makes"
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


class _RecoversAnAgedRecord:
    """the writer's side as a copy asks it for a file whose epoch's record the log no longer holds: it recovers the
    table (``DeltaRecreator._recover``, decision 28) and answers ``recovering``; each ask recorded."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.fulls: list[str] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        self.asked.append((file, epoch))
        return "recovering"

    async def full(self, table: str) -> str:
        self.fulls.append(table)
        return "recovering"


async def test_a_listed_file_gone_after_its_keys_were_read_and_before_the_merge_waits_for_the_full_keeping_nothing_current(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a listed file present when the catch-up from the list read its keys, then deleted before the copy's
    merge reads its rows (a fold that deletes, in between), leaves any row of the catch-up applied (the files before
    or after it), labels the table current while its rows were never merged, hangs on the file once the writer has
    answered, or ends anywhere but the copy's typed wait for that file (``file_missing``) turned, on the writer's
    answer, into the wait for its full, keeping what was heard and applying it over the full: ending equal to L3 with
    one whole reload and nothing read from L3."""
    writer = _RecoversAnAgedRecord()
    world = _World(_volume, recreate=writer)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    before = _reloads()
    labels = {"table": _RESET, "why": "file_missing"}
    waits = REGISTRY.get_sample_value("copy_follower_delta_file_waits_total", labels) or 0.0
    held = world.copy(_RESET)
    tokens = [_wrote(world, [("VA", 1, 111)]), _wrote(world, [("IL", 2, 222)]), _wrote(world, [("VA", 3, 333)])]
    _list(world, tokens)
    gone = world.log.records[(_RESET, tokens[1])].delta_file
    assert gone is not None
    real = world.registry.catch_up_from_list

    async def then_deleted(*args: Any, **kwargs: Any) -> ListCatchUp:
        answer = await real(*args, **kwargs)
        (_volume / gone).unlink()
        return answer

    monkeypatch.setattr(world.registry, "catch_up_from_list", then_deleted)
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    # the list caught the registry up; the merge found the file gone and the copy waits for it, applying nothing
    assert [(a.reason, a.recover) for a in answers] == [(None, False)], answers
    assert world.copy(_RESET) == held, "a file of the catch-up was applied while another of it was never merged"
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and {"state:VA", "state:IL"} <= stamp.held, stamp
    for _ in range(500):
        if _RESET in world.follower.status().waiting_for_full:
            break
        await asyncio.sleep(0.01)
    status = world.follower.status()
    assert writer.asked == [(gone, tokens[1])], writer.asked
    assert (REGISTRY.get_sample_value("copy_follower_delta_file_waits_total", labels) or 0.0) - waits == 1
    assert status.waiting_for_full[_RESET].startswith("file_lost"), status.waiting_for_full
    assert world.copy(_RESET) == held
    assert _counted(before) == {"lost_file": 1.0}, "not one whole reload"
    # the writer's recovered full, at the head: the copy reloads from it and applies over it what it kept
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), tokens[-1]),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    world.write(_RESET, [("IL", 3, 444)])
    assert await world.follower.catch_up()
    assert world.same()
    assert not world.follower.status().waiting_for_file
    assert _counted(before) == {"lost_file": 1.0}, "more than one whole reload"
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


class _WriterOverTheLog:
    """the writer's own answer to a copy's ask (``DeltaRecreator``, over the copy's log, L3 and volume), each ask and
    each hand-over of the table to the recovery (a rebuild of the whole table from L3, decision 28) recorded. Wired to
    the world (:meth:`over`) once it is made, as the copy is made with it."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []
        self.recovered: list[tuple[str, str, str]] = []
        self.fulls: list[str] = []
        self.recreator: DeltaRecreator | None = None

    def over(self, world: _World) -> None:
        self.recreator = DeltaRecreator(
            [_followed(_RESET), _followed(_OTHER)], world.l3, world.log, recovery=self, root=world.volume
        )

    async def recover_table(self, table: str, *, epoch: str, file: str) -> None:
        self.recovered.append((table, epoch, file))

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        assert self.recreator is not None
        answer = await self.recreator.recreate(table, file, epoch)
        self.asked.append((file, epoch, answer))
        return answer

    async def full(self, table: str) -> str:
        self.fulls.append(table)
        return "recovering"


class _WriterOwnL3(_WriterOverTheLog):
    """:class:`_WriterOverTheLog` reading its own L3: the same rows as the copy's, its statements counted apart."""

    def over(self, world: _World) -> None:
        self.l3 = _L3.__new__(_L3)
        self.l3.db = world.l3.db
        self.l3.statements = dict.fromkeys(world.l3.statements, 0)
        self.recreator = DeltaRecreator(
            [_followed(_RESET), _followed(_OTHER)], self.l3, world.log, recovery=self, root=world.volume
        )


@pytest.mark.parametrize("why", ["file_missing", "file_unreadable"])
async def test_a_listed_failed_loads_lost_file_is_rebuilt_from_its_prefix_and_the_copy_ends_equal_with_no_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Flips if a copy catching up from the list, meeting a failed load request's unconfirmed file missing or
    unreadable (the route the list gives it since it waits as the log's walk does), ends anywhere but equal to L3 once
    the writer has rebuilt that file from the load's prefix: a wait for a full, the writer's whole-table recovery, a
    whole reload, or the copy reading L3 itself. The writer reads the load's prefix alone (IL), by the prefix."""
    writer = _WriterOwnL3()
    world = _World(_volume, recreate=writer)
    writer.over(world)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    before = _reloads()
    tokens = [_wrote(world, [("VA", 1, 111)])]
    # the load replaced IL and failed part way: its clear and IL 7 committed, IL 8 never did
    world.l3.db.execute(f"DELETE FROM {_RESET} WHERE state = 'IL'")  # noqa: S608
    world.l3.put(_RESET, [("IL", 7, 7)])
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": "IL"}])
    delta.rows([dict(zip(_NAMES, row, strict=True)) for row in (("IL", 7, 7), ("IL", 8, 8))], list(_NAMES))
    unconfirmed = write_delta_file(_volume, delta, f"w{world.writes}")
    world.log.count[_RESET] += 1
    failed = f"inc:{world.log.count[_RESET]}"
    world.log.records[(_RESET, failed)] = EpochChange(
        table=_RESET,
        token=failed,
        whole_table=True,
        prefixes=[{"state": "IL"}],
        delta_file=unconfirmed,
        delta_file_unconfirmed=True,
    )
    tokens.append(failed)
    world.lock.commit("state:IL")
    _list(world, tokens)
    if why == "file_missing":
        (_volume / unconfirmed).unlink()
    else:
        (_volume / unconfirmed).write_bytes(b"not a delta file")
    # the copy's mark is past the log's front; the failed load's own record is still in the log
    world.log.front[_RESET] = world.log.count[_RESET]
    await world.follower.catch_up()
    assert [(a.reason, a.recover) for a in answers] == [(None, False)], answers
    for _ in range(500):
        if _RESET not in world.follower.status().waiting_for_file:
            break
        await asyncio.sleep(0.01)
    assert await world.follower.catch_up()
    assert writer.asked == [(unconfirmed, failed, "recreated")], writer.asked
    assert writer.recovered == [] and writer.fulls == []
    assert world.same()
    assert ("IL", 8, 8) not in world.copy(_RESET) and ("IL", 0, 20) not in world.copy(_RESET)
    status = world.follower.status()
    assert _RESET not in status.waiting_for_file and _RESET not in status.waiting_for_full
    assert _counted(before) == {}, "a whole reload"
    assert world.l3.statements[_RESET] == 0, "the copy read L3"
    assert writer.l3.statements[_RESET] == 1, "the writer read more than the load's prefix, once"
    world.follower.stop()


async def test_a_listed_file_a_fold_took_after_its_keys_were_read_reloads_from_the_full_that_covers_it_with_no_rebuild(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a listed file present when the catch-up from the list read its keys, then folded into a published full
    and deleted by the fold (decision 54) before the copy's merge reads it, its record gone from the log, makes the
    writer rebuild the table from L3 (the recovery) rather than answer ``covered``; or if the copy then does anything but
    reload the table once from that full, each of its parts read once, reading nothing from L3, and end equal to L3."""
    writer = _WriterOverTheLog()
    world = _World(_volume, recreate=writer)
    writer.over(world)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    read = _parts_read(monkeypatch, world)
    before = _reloads()
    held = world.copy(_RESET)

    def versioned(rows: list[tuple[str, int, int]]) -> str:
        # a commit whose file is named by its write's version (decision 53), so a full can cover it by its name
        world.l3.put(_RESET, rows)
        world.writes += 1
        delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
        delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
        file = write_delta_file(_volume, delta, versioned_write_id(world.writes, f"w{world.writes}"))
        world.log.commit(_RESET, [(r[0], r[1]) for r in rows], delta_file=file)
        world.lock.commit(*{f"state:{r[0]}" for r in rows})
        return f"inc:{world.log.count[_RESET]}"

    tokens = [versioned([("VA", 1, 111)]), versioned([("IL", 2, 222)]), versioned([("VA", 3, 333)])]
    _list(world, tokens)
    gone = world.log.records[(_RESET, tokens[1])].delta_file
    assert gone is not None
    real = world.registry.catch_up_from_list

    async def then_folded(*args: Any, **kwargs: Any) -> ListCatchUp:
        answer = await real(*args, **kwargs)
        # the writer's fold publishes a full at the head holding every listed change, then deletes the file it covers
        entry = _entry(_volume, _RESET, world.l3.held(_RESET), tokens[-1])
        publish_full_manifest(
            _volume,
            term=2,
            tables={
                _RESET: dataclasses.replace(entry, folded_below=world.writes + 1),
                _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
            },
        )
        (_volume / gone).unlink()
        return answer

    monkeypatch.setattr(world.registry, "catch_up_from_list", then_folded)
    world.log.age_out(_RESET)
    await world.follower.catch_up()
    assert [(a.reason, a.recover) for a in answers] == [(None, False)], answers
    assert world.copy(_RESET) == held, "a file of the catch-up was applied while another of it was never merged"
    # the copy's wait for the gone file asks the writer on its own poll
    for _ in range(500):
        if writer.asked:
            break
        await asyncio.sleep(0.01)
    assert writer.asked == [(gone, tokens[1], "covered")], writer.asked
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert writer.asked == [(gone, tokens[1], "covered")], "asked more than once"
    assert writer.recovered == [], "the writer rebuilt the table from L3 for a change its full holds"
    assert writer.fulls == []
    assert sorted(read, key=str) == ["state:IL", "state:VA"], "the full's parts not read once each"
    # a covered file's wait for the full is counted with a lost file's (copy_follower's counted why)
    assert _counted(before) == {"lost_file": 1.0}, "not one reload from the covering full"
    assert world.same()
    status = world.follower.status()
    assert _RESET not in status.waiting_for_file and _RESET not in status.waiting_for_full
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


@pytest.mark.parametrize("why", ["file_missing", "file_unreadable"])
async def test_an_owed_listed_file_missing_at_its_read_or_unreadable_waits_as_the_walk_does_applying_nothing(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Flips if a listed reset whose file its table's owner owes, on the volume at the existence check and then gone
    when its keys are read (``file_missing``) or there and unreadable (``file_unreadable``), sends the copy to wait for
    a full (a recovery) rather than the wait the log's walk gives an owed file it cannot read (``owed_file``: the owner
    writes it, marked confirmed); or if anything of the list is applied, the table reloaded whole, or L3 read; or if,
    once the owner has written the file, the copy does not catch up from the list to equal L3."""
    world = _World(_volume)
    await world.started()
    answers = _from_list_answers(monkeypatch, world)
    before = _reloads()
    held = world.copy(_RESET)
    tokens = [_wrote(world, [("VA", 1, 111)])]
    owed = owed_delta_file_name(_RESET)
    world.l3.reset(_RESET, [])
    world.log.count[_RESET] += 1
    reset = f"inc:{world.log.count[_RESET]}"
    world.log.records[(_RESET, reset)] = EpochChange(
        table=_RESET,
        token=reset,
        whole_table=True,
        reason=RESET_REASON,
        delta_file=owed,
        delta_file_unconfirmed=True,
        delta_file_owed="cleared",
    )
    world.lock.commit("state:VA", "state:IL")
    tokens.append(reset)
    tokens.append(_wrote(world, [("OH", 2, 60)]))
    _list(world, tokens)
    if why == "file_unreadable":
        (_volume / owed).parent.mkdir(parents=True, exist_ok=True)
        (_volume / owed).write_bytes(b"not a delta file")
    else:
        # on the volume at the existence check; gone once, as its keys are read
        (_volume / owed).parent.mkdir(parents=True, exist_ok=True)
        (_volume / owed).write_bytes(b"there at the check")
        real_keys = read_delta_file_keys
        gone_once: list[bool] = []

        def deleted_before_its_read(path: Path, **kwargs: Any) -> Any:
            if path == _volume / owed and not gone_once:
                gone_once.append(True)
                path.unlink()
            return real_keys(path, **kwargs)

        monkeypatch.setattr(registry_module, "read_delta_file_keys", deleted_before_its_read)
    world.log.age_out(_RESET)
    caught_up = await world.follower.catch_up()
    status = world.follower.status()
    assert [(a.reason, a.recover, a.files) for a in answers] == [(OWED_FILE_WAIT, False, ())], answers
    assert not caught_up
    assert status.behind.get(_RESET) == OWED_FILE_WAIT, status.behind
    assert _RESET not in status.waiting_for_full, status.waiting_for_full
    assert world.copy(_RESET) == held, "a file was applied while one the list names is owed"
    assert _counted(before) == {}, "a whole reload"
    # the owner writes the clear it owes, marked confirmed
    cleared = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    cleared.clears_table()
    write_delta_file(_volume, cleared, owed.rpartition("/")[2].removesuffix(".arrow"), confirmed=True)
    assert await world.follower.catch_up()
    assert world.copy(_RESET) == [("OH", 2, 60)]
    assert world.same()
    assert [(a.reason, a.recover) for a in answers[1:]] == [(None, False)]
    assert _counted(before) == {}, "a whole reload"
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_five_row_change_to_a_million_row_copy_holding_the_row_epoch_reads_five_held_rows_and_no_l3(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy holding the row epoch reads more held rows than the change's keys to compare a file row with
    the row it holds, or makes any L3 statement: 5 rows changed over 3 files on a table of 1,000,004 rows read 5 held
    rows of the copy, by key, and their epochs are the files'. The epoch is one int64 column of the copy (8 bytes a
    row in its store, 2026-12-05); the compare is made on rows the merge reads anyway (``HeldDeltaRows``)."""
    world = _World(_volume, stamped=True)

    def set_up() -> None:
        # off the loop: a million rows put and written is seconds of CPU the loop-stall guard would see
        big = [("VA", i, i) for i in range(1_000_000)]
        small = [("IL", i, 20 + i) for i in range(4)]
        world.l3.put(_RESET, big + small, 3)
        for name in (_OTHER, _PLAIN):
            world.l3.put(name, small)
        publish_full_manifest(
            _volume,
            term=1,
            tables={
                _RESET: _entry(_volume, _RESET, big + small, "inc:1", 3),
                _OTHER: _entry(_volume, _OTHER, small, "inc:1"),
            },
        )

    await asyncio.to_thread(set_up)
    await world.follower.start()
    assert await world.follower.catch_up()
    world.l3.statements = dict.fromkeys(world.l3.statements, 0)
    held_read: list[int] = []
    real = copy_reads.QueriedReads.rows_of_keys

    async def counted(self: Any, table: FollowedTable, columns: Any, keys: Any, out: Any) -> Any:
        rows = await real(self, table, columns, keys, out)
        if table.name == _RESET:
            held_read.append(rows.num_rows)
        return rows

    monkeypatch.setattr(copy_reads.QueriedReads, "rows_of_keys", counted)
    world.write(_RESET, [("VA", 10, -1), ("VA", 20, -2)])
    world.write(_RESET, [("IL", 1, -3)])
    world.write(_RESET, [("VA", 999_999, -4), ("IL", 3, -5)])
    assert await world.follower.catch_up()
    assert sum(held_read) == 5, held_read
    assert world.l3.statements[_RESET] == 0
    with world.backend.read_snapshot() as cursor:
        held = {
            (state, geo): (votes, epoch)
            for state, geo, votes, epoch in cursor.execute(
                f"SELECT state, geo_id, votes, epoch FROM {_RESET} WHERE geo_id IN (1, 3, 10, 11, 20, 999999)"  # noqa: S608
            ).fetchall()
        }
    assert held == {
        ("IL", 1): (-3, 1002),
        ("IL", 3): (-5, 1003),
        ("VA", 1): (1, None),
        ("VA", 3): (3, None),
        ("VA", 10): (-1, 1001),
        ("VA", 11): (11, None),
        ("VA", 20): (-2, 1001),
        ("VA", 999_999): (-4, 1003),
    }
    world.follower.stop()
