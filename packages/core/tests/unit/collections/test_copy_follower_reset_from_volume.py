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
import errno
import functools
import json
import logging
import math
import os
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
from threetears.core.backends.protocol import L3_RAIL_ROW_CAP  # noqa: E402
from threetears.core.cache.duckdb import STAGE_PREFIX, DuckDBBackend, StagedChange  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_reads as copy_reads  # noqa: E402
import threetears.core.collections.registry as registry_module  # noqa: E402
from threetears.core.collections.delta_list import (  # noqa: E402
    append_delta_list_job,
    begin_delta_list_job,
    delta_list_gap,
    delta_list_listed,
    thin_delta_list_job,
)
from threetears.core.collections.registry import OWED_FILE_WAIT, ListCatchUp  # noqa: E402
from threetears.core.collections.change_notes import NotedKeysCursor, NotedKeysPage  # noqa: E402
from threetears.core.collections.copy_checkpoint import Checkpoint, CopyCheckpoints  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from packages.core.tests.collector_support import collected_where_built, thawed_where_called  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS, as_the_pool  # noqa: E402
from threetears.core.collections.copy_key_work import HEARD_INLINE_TEXT_KEYS, INLINE_KEYS, heard_scopes_job  # noqa: E402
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
from threetears.core.loop_turns import emptied_off_loop  # noqa: E402
from threetears.core.coordination.lease import KVLease  # noqa: E402
from threetears.core.testing.calibrate import budget_problem  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
import threetears.core.collections.volume_fulls as volume_fulls  # noqa: E402
from threetears.core.collections.generation import split_generation_token  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    EVERY_STATE,
    EVERY_STATE_NAMED,
    LIST_NOT_STARTED,
    RECORD_DROPPED,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochWalk,
    changed_row_runs,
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
from threetears.core.testing.delta_lists import delta_list_entry  # noqa: E402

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
        """a commit's records as the writer appends them: one a run of rows that fits the record bound
        (``changed_row_runs``: 256 KiB, about 4,000 keys), each naming the commit's file and its place among them
        (``part``), the last one's epoch the commit's. Never one record of more keys than a writer can record: a
        stand-in record of 100,000 keys made one turn of the registry's apply 25 times prod's largest
        (``text_key_batch``: 0.256-0.342 s of loop-thread CPU at 100,000 keys on a loaded runner, PR 1596's and
        PR 1599's CI)."""
        rows = [ChangedRow(ids=[s, str(g)]) for s, g in keys]
        runs = changed_row_runs(table, rows) if rows else [rows]
        token = ""
        first = 0
        for index, run in enumerate(runs):
            token = self._next(table)
            first = first or self.count[table]
            named = delta_file is not None
            self.records[(table, token)] = EpochChange(
                table=table,
                token=token,
                rows=run,
                delta_file=delta_file,
                part=(index, len(runs)) if named else None,
                part_from=first if named and index else None,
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


async def _publish(
    volume: Path,
    *,
    term: int,
    tables: dict[str, tuple[Sequence[tuple[Any, ...]], str]],
    epochs: dict[str, int | None] | None = None,
) -> None:
    """the writer's full at ``term``: each table's ``(rows, version)`` written as :func:`_entry` writes it (with the
    table's row epoch in ``epochs``, if any), then the manifest. The part files are written in a thread, off the loop
    the stall guard watches (two tables' parts in one turn held it past the guard's limit on a slow runner); no copy
    sees them until the manifest names them. The rows are taken on the loop (an L3 read shares the copy's connection),
    and the manifest is published on it, in the caller's turn as before: what the caller does next on the loop still
    lands with it."""
    stamps = epochs or {}
    entries = await asyncio.to_thread(
        lambda: {
            name: _entry(volume, name, list(rows), version, stamps.get(name))
            for name, (rows, version) in tables.items()
        }
    )
    publish_full_manifest(volume, term=term, tables=entries)


# The production rail answers at most L3_RAIL_ROW_CAP rows a call, so a follower pages one under it (keyset.py).
_PRODUCTION_PAGE = L3_RAIL_ROW_CAP - 1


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
        page_size: int = 50,
    ) -> None:
        """``page_size``: the follower's L3 page; small by default so paging is exercised, the production rail's
        (``_PRODUCTION_PAGE``) where a test commits night-sized rows, so its time is the production path's, not
        ~36,000 single-page stages. ``shared``: the copy is the copy's worker backend (``copy_stages.SharedCopyStages``: each change applied in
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
            page_size=page_size,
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
        # the setup's DuckDB statements and part files run in a thread: together they held the loop past the
        # loop-stall guard's limit on a slow runner (threetears.core.testing.loop_stall)
        await asyncio.to_thread(self._seeded)
        await self.follower.start()
        assert await self.follower.catch_up()
        assert self.same()
        self.l3.statements = dict.fromkeys(self.l3.statements, 0)

    def _seeded(self) -> None:
        """L3's rows and the writer's first full at inc:1, before the copy starts."""
        rows = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
        for name in (_RESET, _OTHER, _PLAIN):
            self.l3.put(name, rows, 3 if self.stamped and name == _RESET else None)
        # the writer's files written and fsynced held the loop 0.067 s of its CPU on the reference runner (monad-1,
        # 2026-12-11), the largest turn of a test of this world there: on this thread too
        self._first_full(rows)

    def _first_full(self, rows: list[tuple[str, int, int]]) -> None:
        """the writer's first full at inc:1 published on the volume (file writes: run on a thread, never on the loop).
        Stamped: ``results``' parts in the fold's columns, the row epoch the fold held among them (3)."""
        publish_full_manifest(
            self.volume,
            term=1,
            tables={
                name: _entry(self.volume, name, rows, "inc:1", 3 if self.stamped and name == _RESET else None)
                for name in _OPTED
            },
        )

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
    other, other_at = world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"

    def entries() -> dict[str, FullTable]:
        parts = tuple(
            write_full_part(world.volume, _RESET, f"state:{state}", _part_rows(rows), covered_at)
            for state, rows in (("IL", il), ("VA", va))
        )
        return {
            _RESET: FullTable(version=covered_at, parts=parts),
            _OTHER: _entry(world.volume, _OTHER, other, other_at),
        }

    # the writer's part files are written in a thread, off the loop the stall guard watches; the manifest that names
    # them is published on the loop, in this turn as before
    publish_full_manifest(world.volume, term=2, tables=await asyncio.to_thread(entries))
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


async def test_a_loads_covered_file_reloads_only_the_states_its_prefixes_name_from_the_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy whose load's delta file is gone (the writer answers ``covered``: a fold that deletes took it)
    reloads the whole table from the full: the load's record names its prefix (VA), every row it wrote, though no
    scopes, so VA's part alone is loaded (2026-12-03); the copy ends equal to L3, and nothing reads L3."""
    world = _World(_volume, recreate=_covered)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    world.l3.put(_RESET, [("VA", 0, 600), ("VA", 8, 608)])
    world.log.count[_RESET] += 1
    token = f"{world.log.incarnation[_RESET]}:{world.log.count[_RESET]}"
    world.log.records[(_RESET, token)] = EpochChange(
        table=_RESET, token=token, whole_table=True, prefixes=[{"state": "VA"}], delta_file=f"{_RESET}/gone-load.arrow"
    )
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    await _publish(
        world.volume,
        term=2,
        tables={
            _RESET: (world.l3.held(_RESET), token),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    for _ in range(500):
        if _RESET in world.follower.status().waiting_for_full or world.same(_RESET):
            break
        await asyncio.sleep(0.01)

    await world.reloaded(_RESET)
    assert await world.follower.catch_up()

    assert read == ["state:VA"], "only the load's state's part is read off the volume"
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


async def test_a_failed_landing_of_some_states_leaves_the_copy_as_it_was_and_the_next_pass_lands_them(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reload of some states whose landing apply fails changes the copy, lets VA's label move, drops the
    staged part (the next pass would then have nothing to land), or sends the table waiting again: the pass fails as a
    pass does, its stages kept, and the next pass lands VA, the copy equal to L3. (Before order 5 of the label fix the
    reload swapped VA in alone, and a failed swap dropped both its stages and looked again.)"""
    world = _World(_volume, recreate=_covered)
    await _held_past_a_gone_file(world, ["state:VA", EVERY_STATE_NAMED], [])
    held = world.copy(_RESET)
    real_apply, real_drop = world.backend.apply_staged, world.backend.drop_stage
    failed: list[Any] = []
    dropped: list[str] = []

    def apply(changes: Any, **kwargs: Any) -> int:
        if not failed and any(change.rows is not None and is_reload_stage(change.rows) for change in changes):
            failed.append(list(changes))
            raise RuntimeError("the landing failed")
        return int(real_apply(changes, **kwargs))

    def drop(*stages: str) -> None:
        if failed:
            # after the failed apply (a stage's own drop before it is made is not the landing's)
            dropped.extend(stage for stage in stages if is_reload_stage(stage))
        real_drop(*stages)

    monkeypatch.setattr(world.backend, "apply_staged", apply)
    monkeypatch.setattr(world.backend, "drop_stage", drop)
    await world.reloaded(_RESET)
    with pytest.raises(RuntimeError, match="the landing failed"):
        await world.follower.catch_up()
    assert failed, "no pass applied the landing"
    assert world.copy(_RESET) == held
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:VA" in stamp.held, stamp
    assert _RESET not in world.follower.status().waiting_for_full
    assert not dropped, f"a failed landing dropped its staged part: {dropped}"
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
    reset_rows, other, other_at = world.l3.held(_RESET), world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"
    # the writer's part files are written in a thread, off the loop the stall guard watches; the manifest that
    # names them is published on the loop, in this turn as before
    entries = await asyncio.to_thread(
        lambda: {
            _RESET: FullTable(
                version=version,
                parts=(write_full_part(_volume, _RESET, None, _part_rows(reset_rows), version),),
            ),
            _OTHER: _entry(_volume, _OTHER, other, other_at),
        }
    )
    publish_full_manifest(_volume, term=2, tables=entries)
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
    from before the reset; if, while it waits, it stops following the other tables' scopes it does not hold, or
    changes any table's rows of a scope it holds (a waiting state is held whole in every table, the owner's ruling of
    2026-12-14: VA, which the reset table's change heard names, stays as the label names it in every table); or if,
    once the writer publishes the reset table's full, it does not reload that table alone from it and apply the later
    deltas from their files, ending equal to L3. On the worker backend the reload stages in its reload worker and
    publishes through its apply lane a state at a time (``SharedCopyStages.prepare_landing``).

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
    before = {name: world.copy(name) for name in (_OTHER, _PLAIN)}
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
    # writes go on: the other table is followed in every scope the wait does not hold (TX, which the reset table held
    # no row of); VA and IL, the states it held rows of before the reset, are held whole: every table's rows of them
    # stay as the label names them until the reload (the owner's rulings of 2026-12-14)
    world.write(_OTHER, [("VA", 0, 77), ("IL", 9, 9), ("TX", 4, 44)])
    world.write(_RESET, [("VA", 1, 222)])
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and {"state:VA", "state:IL"} <= stamp.held
    assert "state:TX" not in stamp.held
    for name in (_OTHER, _PLAIN):
        copy = world.copy(name)
        assert [row for row in copy if row[0] == "TX"] == [row for row in world.l3.held(name) if row[0] == "TX"]
        assert [row for row in copy if row[0] != "TX"] == [row for row in before[name] if row[0] != "TX"]
    assert world.copy(_RESET) == old
    # the writer's rebuild, at the reset: L3 as the reset left it, before the later write; stamped, its parts in the
    # fold's columns carrying an epoch the fold held (7, below the later write's)
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (_AFTER_RESET, reset_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
        epochs={_RESET: 7 if stamped else None},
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
    await _publish(
        _volume,
        term=2,
        tables={_RESET: ([(state, geo, votes) for state, geo, votes in world.l3.held(_RESET)], newest)},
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
    await _publish(_volume, term=2, tables={name: (world.l3.held(_OTHER), "inc:1") for name in _OPTED})
    await asyncio.sleep(0.05)
    assert "from before the reset" in world.follower.status().waiting_for_full[_RESET]
    assert world.copy(_RESET) == old
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (_AFTER_RESET, reset_at),
            _OTHER: (world.l3.held(_OTHER), "inc:1"),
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
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (world.l3.held(_RESET), f"inc:{world.log.count[_RESET]}"),
            _OTHER: (world.l3.held(_OTHER), "inc:1"),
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
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (reset_rows, reset_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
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
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (world.l3.held(_RESET), recovered_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    world.write(_RESET, [("VA", 3, 333)])
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert world.l3.statements[_OTHER] == 0
    assert world.registry.generation_marks.recorded(_RESET) == f"new:{world.log.count[_RESET]}"


async def _recovered(world: _World, at: str, folded: tuple[str, ...]) -> None:
    """the writer's recovery of ``results`` (decision 28) published at ``at``: each state in ``folded`` (those its
    leftover delta files reach) written again as L3 holds it, every other part kept as it is, its file and fingerprint,
    carried to ``at`` (``delta_fold.recovery_round``); ``tallies`` as the current full holds it. The part files are
    written in a thread, off the loop the stall guard watches; L3 is read (its connection is the copy's too) and the
    manifest published on the loop, in the caller's turn as before."""
    current = current_full_manifest(world.volume)
    assert current is not None
    held = current.tables[_RESET]
    in_l3 = world.l3.held(_RESET)

    def parts_of() -> tuple[Any, ...]:
        return tuple(
            write_full_part(
                world.volume,
                _RESET,
                part.scope,
                _part_rows([r for r in in_l3 if f"state:{r[0]}" == part.scope]),
                at,
            )
            if part.scope in folded
            else dataclasses.replace(part, version=at)
            for part in held.parts
        )

    parts = await asyncio.to_thread(parts_of)
    publish_full_manifest(
        world.volume,
        term=current.term + 1,
        tables={_RESET: FullTable(version=at, parts=parts), _OTHER: current.tables[_OTHER]},
    )


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_copy_whose_log_was_lost_reloads_only_the_states_the_recovered_full_folded_again(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, shared: bool
) -> None:
    """Flips if a copy whose opted-in table's epoch log was lost (replaced under a new incarnation) reloads every
    state of the table from the writer's recovered full (2026-12-03): the recovery folded again only VA,
    which its leftover delta files reach, and kept IL's part as it was (its file and fingerprint, its version carried
    to the recovery's), so only VA's part is read off the volume. The copy still ends as the whole reload left it: equal
    to L3, its mark the recovered full's under the new log, every later commit applied from its file, nothing read from
    L3. Counted as the partial reload it is, ``why="lost_log_parts"`` with its one part said at WARNING, never as a
    whole reload."""
    world = _World(_volume, shared=shared)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    before = _reloads()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    # the log is lost while a VA commit lands: L3 changed, no record of it anywhere
    world.l3.put(_RESET, [("VA", 2, 222)])
    world.lock.commit("state:VA")
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    await _recovered(world, recovered_at, ("state:VA",))

    with caplog.at_level("WARNING"):
        await world.reloaded(_RESET)
    assert read == ["state:VA"], "only the state the recovery folded again is read off the volume"
    assert _counted(before) == {"lost_log_parts": 1}
    said = [r.extra_data for r in caplog.records if getattr(r, "extra_data", {}).get("why") == "lost_log_parts"]  # type: ignore[attr-defined]
    assert [(d["table"], d["parts"], d["of"]) for d in said] == [(_RESET, 1, 2)]
    world.write(_RESET, [("IL", 3, 333), ("VA", 3, 334)])
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert world.registry.generation_marks.recorded(_RESET) == f"new:{world.log.count[_RESET]}"
    world.follower.stop()


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_recovered_fulls_moved_state_lands_in_a_pass_with_its_later_change_folded_on_never_alone(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, shared: bool
) -> None:
    """Flips if the part a lost log's recovered full moved (VA) is shown before the version of a pass that lands it,
    or lands without the change its table heard after the full (order 5 of the label fix: the recovered full swapped
    in alone, under the label as it stood). Staged and judged, VA is held in the label and in every table until the
    pass lands it with its later change folded on and its label in one version; every version published is judged
    against its label; the table's mark is the recovered full's under the new log, nothing read from L3. Its cost: VA's
    part alone read off the volume, once; the landing pass writes VA's part (4 rows) and its one kept key."""
    world = _World(_volume, shared=shared)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    # the log is lost while a VA commit lands: L3 changed, no record of it anywhere
    world.l3.put(_RESET, [("VA", 2, 222)])
    world.lock.commit("state:VA")
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    world.write(_OTHER, [("VA", 0, 77), ("IL", 9, 9)])
    assert await world.follower.catch_up()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    await _recovered(world, recovered_at, ("state:VA",))
    # after the recovery: kept, folded onto VA's part before it is shown
    world.write(_RESET, [("VA", 3, 333)])
    await world.reloaded(_RESET)
    shown = len(published)
    assert world.copy(_RESET) == before[_RESET], "the recovered full's moved part was readable before its landing"
    assert read == ["state:VA"], f"only the moved part is read off the volume: {read}"
    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    rows = [r.extra_data["rows"] for r in caplog.records if r.getMessage() == "copy follower pass applied"]  # type: ignore[attr-defined]
    assert rows == [4 + 1], f"the landing pass wrote {rows} rows"
    assert read == ["state:VA"], f"the landing read a part off the volume again: {read}"
    landed = [copies for _, copies in published[shown:] if copies[_RESET] != before[_RESET]]
    assert landed, "no version landed VA"
    assert landed[0][_RESET] == world.l3.held(_RESET), "VA landed without its later change folded on"
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert world.registry.generation_marks.recorded(_RESET) == f"new:{world.log.count[_RESET]}"
    world.follower.stop()


async def test_a_copy_whose_log_was_lost_with_no_change_since_reads_no_part_and_follows_the_new_log(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy whose opted-in table's epoch log was lost, with no commit of it since the copy last applied one,
    reads any part off the volume: the recovery reached no state, so every part of its full is the one the
    copy holds. The copy takes the recovered full's mark under the new log with nothing applied, and follows the new
    log from there, ending equal to L3. Nothing reloaded, nothing counted (``collection_whole_reloads_total``)."""
    world = _World(_volume)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    before = _reloads()
    held = world.copy(_RESET)
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    await _recovered(world, recovered_at, ())

    await world.reloaded(_RESET)
    assert read == [], "a part the copy holds as it is was read off the volume"
    assert _counted(before) == {}
    assert world.copy(_RESET) == held
    assert world.registry.generation_marks.recorded(_RESET) == recovered_at
    world.write(_RESET, [("IL", 3, 333)])
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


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
    await _publish(  # a full at the mark, from before the hole: never taken
        _volume,
        term=2,
        tables={name: (world.l3.held(name), "inc:1") for name in _OPTED},
    )
    world.write(_OTHER, [("IL", 9, 9)])
    assert await world.follower.catch_up()
    assert world.same(_OTHER, _PLAIN)
    await asyncio.sleep(0.05)
    assert _RESET in world.follower.status().waiting_for_full
    # the writer's recovery, at the generation past the hole
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (world.l3.held(_RESET), lost),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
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


async def test_a_table_waiting_for_its_full_after_a_reset_keeps_serving_its_rows_and_holds_only_its_states(
    _volume: Path,
) -> None:
    """Flips if, while a reset table waits for its full (its reach not named), the copy's label holds every scope
    (0.96.1: the site blank), holds a state the table held no row of, or the table's rows stop answering: the copy
    serves them as it held them; the states it held rows of (VA, IL) keep their label in every table until its reload
    (the owner's ruling of 2026-12-14, over "holds no scope" of 2026-12-01 for this case), every other state current.
    Once the full is reloaded the table is the writer's again."""
    world = _World(_volume)
    await world.started()
    before = world.copy(_RESET)
    other_before = world.copy(_OTHER)
    world.l3.reset(_RESET, _AFTER_RESET)
    reset_at = world.log.reset(_RESET)
    world.lock.commit("state:VA", "state:IL")
    await world.follower.catch_up()
    world.write(_OTHER, [("IL", 9, 9), ("TX", 9, 9)])
    assert await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and set(stamp.held) == {"state:VA", "state:IL"}, stamp
    assert world.copy(_RESET) == before
    assert [row for row in world.copy(_OTHER) if row[0] != "TX"] == [row for row in other_before if row[0] != "TX"]
    assert [row for row in world.copy(_OTHER) if row[0] == "TX"] == [
        row for row in world.l3.held(_OTHER) if row[0] == "TX"
    ]
    assert world.same(_PLAIN)
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (_AFTER_RESET, reset_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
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
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (world.l3.held(_RESET), recovered_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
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
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (first, first_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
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
    await _publish(
        _volume,
        term=3,
        tables={
            _RESET: (second, reset[0]),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0


#: seconds a pass is given while a reload is held staging or preparing: a hang cap, shorter than the 30 s the hold lets
#: go by itself after, so a pass that waits for the reload fails. How fast the pass is, is the loop_timing test's claim:
#: one took 2.72 s beside a 44 s test (brooks-5950x, 2026-12-18), too near the 5 s this was
_HELD_OUT = 20.0


class _SlowFull:
    """the backend's staging of ``results``' rows held on a worker thread until released: a big table's full staging.
    The loop is free meanwhile (the hold is on the staging thread), so a pass may run while it stages."""

    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        #: set once a held staging has left its hold: until then the reset table's full is still staging
        self.left = threading.Event()
        stage_rows = world.backend.stage_rows

        def staged(stage: str, table: str, rows: Any, key: Any, **kwargs: Any) -> int:
            if table == _RESET and rows.num_rows:
                self.entered.set()
                self.release.wait(timeout=30)
                self.left.set()
            return int(stage_rows(stage, table, rows, key, **kwargs))

        monkeypatch.setattr(world.backend, "stage_rows", staged)
        if hasattr(world.backend, "stage_part_file"):
            # the worker backend stages a full's part by its file (as VolumeFulls.stage asks of it, 0.96.2): held alike
            stage_part_file = world.backend.stage_part_file

            def staged_file(stage: str, table: str, path: Path, **kwargs: Any) -> int:
                if table == _RESET and kwargs.get("rows"):
                    self.entered.set()
                    self.release.wait(timeout=30)
                    self.left.set()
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


async def _publish_reset_full(world: _World, term: int) -> None:
    """the writer's full of the reset table and ``other`` as L3 holds them (:func:`_publish`)."""
    await _publish(
        world.volume,
        term=term,
        tables={
            _RESET: (world.l3.held(_RESET), f"inc:{world.log.count[_RESET]}"),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )


async def _another_tables_change_while_a_reset_table_stages_its_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> float:
    """``results`` reset and its full held staging; another table's change applied and published meanwhile, the
    reset table unchanged until its full swaps in, then the copy equal to L3 with no L3 read of ``results``: the
    seconds the other table's pass took."""
    world = _World(_volume)
    await world.started()
    old = await _waiting_for_full(world)
    slow = _SlowFull(world, monkeypatch)
    published: list[Any] = []
    world.follower.on_change(published.append)
    await _publish_reset_full(world, term=2)
    try:
        await slow.staging()
        # TX: a state the reset table held no row of, so not held for its reload (the owner's ruling of 2026-12-14)
        world.write(_OTHER, [("TX", 0, 4242), ("TX", 7, 77)])
        began = time.monotonic()
        applied = await asyncio.wait_for(world.follower.catch_up(), timeout=_HELD_OUT)
        took = time.monotonic() - began
        assert applied, "the other table's pass did not apply while the reset table's full staged"
        assert not slow.left.is_set(), "the other table's pass waited for the reset table's full to stage"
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
    return took


async def test_another_tables_change_applies_while_a_reset_table_stages_its_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reload holds the pass lock while it stages its table's full (decision 52): the old reload staged
    and applied under the lock, so every other table's ready change waited for the whole reload (a local burst
    replay: commit to publish a median 9.4 s, up to 45 s, behind one). Now the full stages outside the lock: while it
    is still held staging, another table's change is applied and published, and the reload then swaps in alone. How
    fast the change applies is bounded apart, in
    ``test_another_tables_change_applies_within_two_seconds_while_a_reset_table_stages_its_full``."""
    await _another_tables_change_while_a_reset_table_stages_its_full(_volume, monkeypatch)


@pytest.mark.loop_timing
async def test_another_tables_change_applies_within_two_seconds_while_a_reset_table_stages_its_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the speed bound of the test above: while a reset table's full stages, another table's change applies within
    2 s. A timing, so it runs apart (2026-12-17: 2.72 s beside a 44 s test on brooks-5950x, ~1.3 s alone); that the
    change applies while the full stages at all is the test above, which every suite runs."""
    took = await _another_tables_change_while_a_reset_table_stages_its_full(_volume, monkeypatch)
    assert took < 2.0, f"the other table's change waited {took:.2f} s for the reload"


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_change_to_the_reset_table_heard_while_its_full_stages_is_applied_after_the_swap(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if a change to the reloading table heard while its full stages is lost, applied to the table the reset
    replaced, or applied while the reload waits to the other table's rows of a state the reset table holds (decision
    52; a waiting state is held whole in every table, the owner's ruling of 2026-12-14). While the full stages a pass
    runs (within the bound) and applies nothing of VA, which the reset table's heard changes name: the other table's
    VA change stays as the label names it, the reset table's change stays held, in order, and once the full swaps in
    both are applied, none lost."""
    world = _World(_volume, shared=shared)
    await world.started()
    old = await _waiting_for_full(world)
    other_before = world.copy(_OTHER)
    slow = _SlowFull(world, monkeypatch)
    await _publish_reset_full(world, term=2)
    try:
        await slow.staging()
        world.write(_RESET, [("VA", 1, 9191), ("IL", 3, 33)])
        world.write(_OTHER, [("VA", 2, 5151)])
        world.write(_RESET, [("VA", 1, 9292)])
        assert await asyncio.wait_for(world.follower.catch_up(), timeout=_HELD_OUT)
        stamp = world.follower.status().stamp
        assert isinstance(stamp, PartialStamp) and "state:VA" in stamp.held
        assert [row for row in world.copy(_OTHER) if row[0] != "VA"] == [
            row for row in world.l3.held(_OTHER) if row[0] != "VA"
        ]
        assert [row for row in world.copy(_OTHER) if row[0] == "VA"] == [
            row for row in other_before if row[0] == "VA"
        ], "the other table's VA rows changed under VA's held label"
        assert world.copy(_RESET) == old, "a change heard while the full staged was applied to the replaced table"
    finally:
        slow.release.set()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(), "a change heard while the full staged was lost or applied out of order"
    assert ("VA", 2, 5151) in world.copy(_OTHER)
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
    await _publish_reset_full(world, term=2)
    try:
        for _ in range(1000):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set(), "the backend was never asked to prepare the reload"
        # one reload, its every stage its own (a stage a state: it lands state by state, the owner's ruling of
        # 2026-12-14)
        assert len(prepared) == 1 and prepared[0], "one reload, staged"
        assert all(stage is not None and is_reload_stage(stage) and _RESET in stage for stage in prepared[0])
        # TX: a state the reset table held no row of, so not held for its reload (the owner's ruling of 2026-12-14)
        world.write(_OTHER, [("TX", 3, 3131)])
        assert await asyncio.wait_for(world.follower.catch_up(), timeout=_HELD_OUT)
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
    # TX: a state the reset table held no row of, so not held for its reload (the owner's ruling of 2026-12-14)
    world.write(_OTHER, [("TX", 1, 902)])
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
    # TX: a state the reset table held no row of, so not held for its reload (the owner's ruling of 2026-12-14)
    world.write(_OTHER, [("TX", 1, 902)])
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
    """Flips if a reload judges the keys heard while the table waited one key at a time in the serving process, or the
    next large pass of the reloaded table plans its epochs, merges its files, cuts its stage or finds each state's
    newest epoch there: on a thread they took 27 ms, 7.8 ms, 98 ms, 6.3 ms and 51 ms of its CPU at 100,000 keys, and
    396 ms, 77 ms, 64 ms and 649 ms at 1,000,000 (the merge 210 ms at 200,000; 2026-11-25). Since decision 58 the
    commit heard while it waits is held by its file, not its keys, and judged by its epoch against the full; its keys
    are read back from its file only because the full does not hold it. The copy still ends equal to L3, reading none
    of it from L3."""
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
    # held by its file, never by its keys (decision 58): no key is left to judge one at a time
    assert world.follower.status().held_files[_RESET] == 1
    assert _held_keys(world) == 0
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (_AFTER_RESET, reset_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    COPY_WORKERS.jobs.clear()
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert await asyncio.to_thread(world.same)
    assert world.follower.status().held_files.get(_RESET) is None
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
    "lost_log_parts",
    "lost_file",
    "lost_writes",
    "held_past_cap",
    "partition_refused",
    "notes_whole",
    "notes_whole_parts",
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
    record gone) reloads every part of the writer's recovered full without counting it under ``why="lost_log"`` or
    saying so at WARNING with the table: a recovery reload is never silent, and a replay fails on one. Counted once
    the reload lands (2026-12-03: only then is it known what it reloads), never while it waits."""
    world = _World(_volume)
    await world.started()
    before, other = _reloads(), _reloads(_OTHER)
    world.l3.put(_RESET, [("IL", 2, 222)])
    recovered_at = world.log.lose(_RESET, "new")
    with caplog.at_level("WARNING"):
        await world.follower.catch_up()
        assert _RESET in world.follower.status().waiting_for_full
        assert _counted(before) == {}
        # the writer's recovery wrote every part again: the copy reloads the whole table
        await _publish(
            _volume,
            term=2,
            tables={
                _RESET: (world.l3.held(_RESET), recovered_at),
                _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
            },
        )
        await world.reloaded(_RESET)
    assert _counted(before) == {"lost_log": 1}
    assert _said_at_warning(caplog, "lost_log") == [_RESET]

    world.write(_OTHER, [("VA", 1, 111)])
    world.write(_OTHER, [("VA", 1, 112)])
    del world.log.records[(_OTHER, f"inc:{world.log.count[_OTHER]}")]
    await world.follower.catch_up()
    assert _OTHER in world.follower.status().waiting_for_full
    assert _counted(other, _OTHER) == {}
    await _publish(
        _volume,
        term=3,
        tables={
            _RESET: (world.l3.held(_RESET), f"new:{world.log.count[_RESET]}"),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_OTHER)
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


async def test_a_writer_that_cannot_recreate_a_file_is_asked_again_only_after_a_doubling_wait(_volume: Path) -> None:
    """Flips if a copy whose writer answers ``no_writer`` for a missing delta file asks again at every file poll (10 ms
    here) instead of after a wait doubling from it (2026-12-03): each ask of a writer whose recreation fails
    reads the file's keys from L3 again. Within 0.6 s it asks at 0, 0.01, 0.03, 0.07, 0.15, 0.31 s: never 10 times.
    The file is still waited for, and nothing reads L3."""
    asks: list[float] = []

    async def no_writer(table: str, file: str, epoch: str) -> str:
        asks.append(time.monotonic())
        return "no_writer"

    world = _World(_volume, recreate=no_writer)
    await world.started()
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    (_volume / lost).unlink()
    await world.follower.catch_up()
    async with asyncio.timeout(10):
        while not asks:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.6)
    assert 2 <= len(asks) < 10, f"asked {len(asks)} times in 0.6 s"
    assert _RESET in world.follower.status().waiting_for_file
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_reload_from_the_volume_that_fails_looks_again_only_after_a_doubling_wait(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a waiting table's reload that fails (here every try: the volume fails the read) is tried again at the
    volume's poll (10 ms here) instead of after a wait doubling from the first of ``retry_waits`` (1 s): each try
    stages the table or its states from the volume again (2026-12-03). The status says it looks again."""
    world = _World(_volume)
    await world.started()
    tries: list[str | None] = []

    def failing(root: Path, part: FullPart) -> Any:
        # the reload's first read of a part off the volume fails, and with it the try
        tries.append(part.scope)
        raise OSError("the volume failed the read")

    world.l3.put(_RESET, [("VA", 0, 700), ("VA", 7, 707)])
    world.log.unfiled(_RESET, [{"state": "VA"}])
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    world.write(_RESET, [("IL", 9, 909)])
    await world.follower.catch_up()
    # the writer's full past the refused record: the table's reload reads VA's part off the volume, and fails
    monkeypatch.setattr(volume_fulls, "read_full_part", failing)
    await _publish(
        world.volume,
        term=2,
        tables={
            _RESET: (world.l3.held(_RESET), f"inc:{world.log.count[_RESET]}"),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    async with asyncio.timeout(10):
        while not tries:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.5)
    assert len(tries) == 1, f"tried {len(tries)} times inside the first wait"
    assert "looking again in 1 s" in world.follower.status().waiting_for_full[_RESET]
    world.follower.stop()


async def test_a_refused_prefix_record_reloads_only_the_state_its_prefix_names_from_the_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy refusing an opted-in table's prefix record naming no delta file (an older writer's load of VA)
    reloads the whole table from the writer's full: the prefix names its state, every row the load wrote, so VA's part
    alone is loaded (2026-12-03), the copy ends equal to L3, and nothing reads L3."""
    world = _World(_volume)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    world.l3.put(_RESET, [("VA", 0, 700), ("VA", 7, 707)])
    world.log.unfiled(_RESET, [{"state": "VA"}])
    world.lock.commit("state:VA")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    # an IL write after it, held while the table waits, which the full holds too (past the refused record's epoch)
    world.write(_RESET, [("IL", 9, 909)])
    await world.follower.catch_up()
    await _publish(
        world.volume,
        term=2,
        tables={
            _RESET: (world.l3.held(_RESET), f"inc:{world.log.count[_RESET]}"),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )

    await world.reloaded(_RESET)
    assert await world.follower.catch_up()

    assert read == ["state:VA"], "only the refused prefix's state's part is read off the volume"
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


# --- the reload from the volume: reached only while a table waits, within its budget (Pace 2026-11-26) --------------


async def test_a_reload_from_the_volume_is_reached_only_while_a_table_waits_for_its_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the reload from the volume (CopyFollower._reload_when_published's looked, calling ``_reload_from_volume``: a
    reset, a schema change, or a recovery from a lost epoch log or delta file) is reached only while a table waits for
    the writer's full, never on a normal pass, however many changes apply from their files; and its changes (each
    state's, staged under the reload's own stages, is_reload_stage) are applied only once it staged, by the pass that
    lands them (the owner's ruling of 2026-12-14: a reload lands state by state, in a pass's version; before it, one
    whole apply of kind recovery swapped it in alone), and nothing is applied whole. Flips if a pass reloads a table
    that waits for nothing, a wait is not answered by a reload, or anything is applied whole."""
    world = _World(_volume)
    await world.started()
    # each change the copy's apply_staged is handed from here on that is whole or a reload's, as its table and
    # whether it is whole: the reload's states are applied by the pass that lands them, never whole
    applied: list[tuple[str, bool]] = []
    real_apply = world.backend.apply_staged

    def apply_staged(changes: Sequence[StagedChange], *, mark: int | None = None) -> Any:
        applied.extend(
            (change.table, change.whole)
            for change in changes
            if change.whole or (change.rows is not None and is_reload_stage(change.rows))
        )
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
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (_AFTER_RESET, reset_at),
            _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    # the reload's states (VA and TX of the full, IL the copy held), each its own change, and nothing whole
    assert applied == [(_RESET, False)] * 3, applied
    assert world.same()
    world.follower.stop()


# WHY apart (2026-12-16): a 2x ratio against a calibrated baseline is measured against the host's load, not the
# code, beside other batches: it failed 9 of 313 pool runs (2.1-2.2x on brooks-14th-mbp, markpace-mbp, monad-1), all
# on loaded hosts, and holds 1.13-1.33x on a quiet one. It times with a plain clock, so tests/timing_suite.py's
# structural check could not catch it; the marker runs it in the loop_timing suite, serially and apart.
@pytest.mark.loop_timing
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
            _OTHER: await asyncio.to_thread(
                _entry, _volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"
            ),
        }
        began = time.perf_counter()
        publish_full_manifest(_volume, term=term, tables=tables)
        await world.reloaded(_RESET)
        # the reload is shown by the pass that lands it (the owner's ruling of 2026-12-14): its time is the reload's
        assert await world.follower.catch_up()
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
    # Every timed reload, like the bare apply, replaces a copy holding the table already: an untimed reload fills it
    # first. Why (2026-12-14): the first timed reload replaced the one-row reload's near-empty copy and the others the
    # full table, so the budget rested on that one sample alone, set against a bare apply doing more; a pool host
    # running other tests beside it put that one sample past the budget once in 261 tests. Each reload and its bare
    # apply are taken back to back, in the same moment of the shared machine
    await reload_of(big)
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
    await _publish(
        _volume,
        term=2,
        tables={
            _RESET: (_AFTER_RESET, reset_at),
            _OTHER: (world.l3.held(_OTHER), "inc:1"),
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


async def _pending(table: str, file: str, epoch: str) -> str:
    """the writer's answer for a missing delta file while it recreates it: the copy keeps looking for it."""
    return "pending"


def _of_state(rows: Sequence[tuple[Any, ...]], state: str) -> list[tuple[Any, ...]]:
    return [row for row in rows if row[0] == state]


def _untrue_under_the_label(world: _World, before: dict[str, list[tuple[Any, ...]]], stamp: Any = None) -> list[str]:
    """each (table, scope) whose copy rows the label misstates: a scope the label holds back must read as the copy held
    it when the wait began (``before``) in every table, and a scope it names current must read as L3 holds it now in
    every table that does not wait. A waiting table's scopes its wait cannot name (a reset's) are labelled by the
    table's own mark, not the scope's (``CopyFollower._waiting_scopes``' why, 2026-12-01), so are not judged here.
    ``stamp``: the label a published copy version carries (``on_change``); None for the follower's label now."""
    status = world.follower.status()
    stamp = status.stamp if stamp is None else stamp
    held = stamp.held if isinstance(stamp, PartialStamp) else frozenset()
    waiting = {*status.waiting_for_file, *status.waiting_for_full}
    wrong: list[str] = []
    for name in (_RESET, _OTHER, _PLAIN):
        copy = world.copy(name)
        now = world.l3.held(name)
        for state in ("VA", "IL", "TX"):
            scope = f"state:{state}"
            if scope not in held and name in waiting:
                continue
            expect = _of_state(before[name], state) if scope in held else _of_state(now, state)
            if _of_state(copy, state) != expect:
                kind = "held" if scope in held else "current"
                wrong.append(f"{name} {scope} ({kind}): copy {_of_state(copy, state)} != {expect}")
    return wrong


@pytest.mark.parametrize("wait", ["delta_file", "full"])
async def test_a_label_never_names_an_epoch_while_rows_of_a_later_moment_are_read_under_it(
    _volume: Path, wait: str
) -> None:
    """Flips if, while one table of a scope waits (for a delta file, or for its full after a reset), another table's
    rows of that scope are applied under a label that keeps the scope at the epoch the copy held it at: one label then
    covers rows of two moments, a combination that never existed in L3 (a reports pod, 2026-12-06: one label held 18
    minutes over 63 copy versions that applied 14.8M other tables' rows of its scopes). Late is allowed; a label that
    misstates its rows is not. After every pass, each scope the label holds back reads in every table as it did when
    the wait began, and each scope it names current reads as L3; once the wait ends, the copy equals L3 under a label
    holding nothing back."""
    world = _World(_volume, recreate=_pending if wait == "delta_file" else None)
    await world.started()
    tables = (_RESET, _OTHER, _PLAIN)
    before = {name: world.copy(name) for name in tables}
    # every copy version published from here, judged against the label it was published under: a swap-in that lands
    # alone, between passes, is judged as a pass's apply is
    published: list[str] = []
    world.follower.on_change(lambda stamp: published.extend(_untrue_under_the_label(world, before, stamp)))

    saved = b""
    lost = ""
    if wait == "delta_file":
        world.write(_RESET, [("VA", 0, 900)])
        record = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
        assert record is not None
        lost = record
        saved = await asyncio.to_thread((_volume / lost).read_bytes)
        (_volume / lost).unlink()
        await world.follower.catch_up()
        assert lost in world.follower.status().waiting_for_file[_RESET]
    else:
        await _waiting_for_full(world)
    assert not _untrue_under_the_label(world, before), _untrue_under_the_label(world, before)

    for round_ in ((("VA", 1, 111), ("IL", 1, 211)), (("VA", 3, 133), ("IL", 3, 233))):
        world.write(_OTHER, list(round_))
        world.write(_PLAIN, [(state, geo, votes + 1) for state, geo, votes in round_])
        world.write(_RESET, [("VA", 2, 902)])
        await world.follower.catch_up()
        stamp = world.follower.status().stamp
        assert isinstance(stamp, PartialStamp) and "state:VA" in stamp.held, f"labelled {stamp!r} while results waits"
        wrong = _untrue_under_the_label(world, before)
        assert not wrong, "the label misstates the copy's rows:\n" + "\n".join(wrong)

    if wait == "delta_file":
        (_volume / lost).write_bytes(saved)
        async with asyncio.timeout(10):
            while _RESET in world.follower.status().waiting_for_file:
                await asyncio.sleep(0.01)
    else:
        await _publish_reset_full(world, term=2)
        await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, f"still held after the wait: {stamp!r}"
    assert world.same()
    assert not published, "a published copy version misstated its rows:\n" + "\n".join(published)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_reset_tables_states_keep_their_label_from_before_the_reset_until_its_reload(_volume: Path) -> None:
    """Flips if, once a reset of an opted-in table is heard, the label moves a state the table held rows of before the
    reset (VA, IL) to the reset's epoch while the copy still serves those rows (the owner's ruling of 2026-12-14, over
    "a reset holds no scope" of 2026-12-01, for this case alone): each such state keeps the epoch the label held it at,
    in every table, and another table's change of it waits with it; a state the table held no row of (TX) moves and
    applies. Once the reload lands and a pass follows, nothing is held and the copy equals L3, nothing read from L3."""
    world = _World(_volume)
    await world.started()
    before_label = world.follower.status().stamp
    epochs = dict(before_label.epochs)
    before = {name: world.copy(name) for name in (_OTHER, _PLAIN)}
    await _waiting_for_full(world)
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and {"state:VA", "state:IL"} <= stamp.held, stamp
    assert {scope: stamp.epochs.get(scope) for scope in ("state:VA", "state:IL")} == {
        scope: epochs[scope] for scope in ("state:VA", "state:IL")
    }, f"a reset state's label moved past {epochs} while the copy served its rows from before the reset: {stamp!r}"
    assert "state:TX" not in stamp.held

    world.write(_OTHER, [("IL", 1, 811), ("TX", 2, 822)])
    world.write(_PLAIN, [("IL", 1, 911), ("TX", 2, 922)])
    await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and stamp.epochs.get("state:IL") == epochs["state:IL"], stamp
    assert "state:TX" not in stamp.held
    for name in (_OTHER, _PLAIN):
        copy = world.copy(name)
        assert [row for row in copy if row[0] != "TX"] == [row for row in before[name] if row[0] != "TX"], (
            f"{name}'s rows of a state the reset holds changed under its held label"
        )
        assert [row for row in copy if row[0] == "TX"] == [row for row in world.l3.held(name) if row[0] == "TX"]

    await _publish_reset_full(world, term=2)
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, f"still held after the reload: {stamp!r}"
    assert world.same()
    assert world.l3.statements[_RESET] == 0


def _judging(world: _World, before: dict[str, list[tuple[Any, ...]]]) -> tuple[list[Any], list[str]]:
    """every copy version published from here, with the copy's rows of each table as it was published, and each
    version judged against the label it carries (:func:`_untrue_under_the_label`)."""
    published: list[Any] = []
    wrong: list[str] = []

    def judged(stamp: Any) -> None:
        published.append((stamp, {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}))
        wrong.extend(_untrue_under_the_label(world, before, stamp))

    world.follower.on_change(judged)
    return published, wrong


def _moves_between_reads(world: _World, state: str) -> None:
    """``state`` commits between the next pass's two reads of the stamp: it is mid-change in that pass."""
    world.lock.on_read = (world.lock.reads + 2, lambda: world.lock.commit(f"state:{state}"))


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_staged_full_is_shown_only_in_the_version_that_lands_it_with_its_later_changes_and_every_tables_keys(
    _volume: Path, shared: bool
) -> None:
    """Flips if a reset table's full is shown before the version that lands it, or lands without the changes its
    table heard after the full, or without the other tables' keys of its states held while it waited, or under a label
    that keeps those states back (the owner's rulings of 2026-12-14: a staged reload is not shown alone; it lands in
    one version with its kept changes folded on, every other table's held keys of the state and the state's label
    moved). Every version published is judged against the label it carries."""
    world = _World(_volume, shared=shared)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    await _waiting_for_full(world)
    world.write(_OTHER, [("VA", 1, 111), ("IL", 2, 212)])
    world.write(_PLAIN, [("VA", 1, 112), ("IL", 2, 213)])
    await world.follower.catch_up()
    assert [row for row in world.copy(_OTHER) if row[0] == "VA"] == [row for row in before[_OTHER] if row[0] == "VA"]
    await _publish_reset_full(world, term=2)
    # after the full: kept, folded onto it before it is shown
    world.write(_RESET, [("VA", 2, 902), ("VA", 7, 907)])
    await world.reloaded(_RESET)
    shown = len(published)
    assert world.copy(_RESET) == before[_RESET], "the staged full was readable before its landing"
    assert await world.follower.catch_up()
    landed = [copies for _, copies in published[shown:] if copies[_RESET] != before[_RESET]]
    assert landed, "no version landed the full"
    first = landed[0]
    assert first[_RESET] == world.l3.held(_RESET), "the full landed without its later changes folded on"
    assert ("VA", 7, 907) in first[_RESET] and ("TX", 1, 500) in first[_RESET]
    assert first[_OTHER] == world.l3.held(_OTHER) and first[_PLAIN] == world.l3.held(_PLAIN), (
        "another table's keys held for the reload's states did not land with it"
    )
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_state_mid_change_stays_staged_under_its_old_label_while_quiet_states_land_then_lands_next_pass(
    _volume: Path, shared: bool
) -> None:
    """Flips if a state that moves in the pass that lands a reload (between the pass's two stamp reads) lands in it,
    or holds back the reload's quiet states, or if any version published meanwhile labels a state over rows of two
    moments (the owner's ruling of 2026-12-14, (b) state by state): VA and TX land; IL, mid-change, keeps the copy's
    rows from before the full in every table under its old label, and lands on the next pass."""
    world = _World(_volume, shared=shared)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    await _waiting_for_full(world)
    world.write(_OTHER, [("VA", 1, 711), ("IL", 1, 811)])
    await world.follower.catch_up()
    await _publish_reset_full(world, term=2)
    await world.reloaded(_RESET)
    _moves_between_reads(world, "IL")
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held, stamp
    assert not {"state:VA", "state:TX"} & stamp.held, f"a quiet state was held back by a busy one: {stamp!r}"
    for name in (_RESET, _OTHER):
        copy, now = world.copy(name), world.l3.held(name)
        assert _of_state(copy, "IL") == _of_state(before[name], "IL"), f"{name}'s IL moved under its held label"
        assert _of_state(copy, "VA") == _of_state(now, "VA") and _of_state(copy, "TX") == _of_state(now, "TX")
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert world.same()
    assert len(published) >= 2
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    world.follower.stop()


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_table_changing_every_pass_lands_each_state_at_its_first_quiet_pass(
    _volume: Path, shared: bool
) -> None:
    """Flips if a reload whose table keeps changing never lands, or waits for the whole table to be quiet: one busy
    state (VA, written in every table and moving under every pass's stamp for three passes) never holds back the
    others, which land at the first pass, and VA lands at the first pass it is quiet, with every change heard folded
    on. At every version published no label covers rows of two moments (no timer, no wait for the table)."""
    world = _World(_volume, shared=shared)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    await _waiting_for_full(world)
    await _publish_reset_full(world, term=2)
    await world.reloaded(_RESET)
    for round_ in range(3):
        world.write(_RESET, [("VA", 10 + round_, 1000 + round_)])
        world.write(_OTHER, [("VA", 10 + round_, 2000 + round_), ("IL", 10 + round_, 3000 + round_)])
        _moves_between_reads(world, "VA")
        await world.follower.catch_up()
        stamp = world.follower.status().stamp
        assert isinstance(stamp, PartialStamp) and "state:VA" in stamp.held, stamp
        assert not {"state:IL", "state:TX"} & stamp.held, f"pass {round_}: a busy state held back the others"
    world.write(_RESET, [("VA", 20, 1020)])
    # the first pass VA is quiet in lands it
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert world.same()
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_clear_heard_after_the_full_folds_onto_the_staged_full_and_lands_with_its_state(
    _volume: Path, shared: bool
) -> None:
    """Flips if a clear of a state the reset table heard after its full is not folded onto the staged full before the
    state lands: the full's rows of the state would land after the clear removed them in L3, VA 7 among them, a key the
    full holds and the copy never did (so a clear reaching only the copy's keys misses it). The clear is kept, VA lands
    with it and the write after it in one version, and no version published misstates its rows under its label; the
    copy ends equal to L3, nothing read from L3. On the worker backend the clear's keys are read off the reload's
    staged parts in the merge's worker."""
    world = _World(_volume, shared=shared)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    await _waiting_for_full(world)
    world.write(_RESET, [("VA", 7, 707)])
    await _publish_reset_full(world, term=2)
    # after the full: VA cleared, then written again
    world.clear(_RESET, "VA")
    world.write(_RESET, [("VA", 9, 909)])
    await world.reloaded(_RESET)
    assert world.copy(_RESET) == before[_RESET], "the staged full was readable before its landing"
    assert await world.follower.catch_up()
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert _of_state(world.copy(_RESET), "VA") == [("VA", 9, 909)], world.copy(_RESET)
    assert world.same()
    assert published, "no version landed the full"
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


#: the rows of the reloaded table's biggest state in its full: the table's bulk at night size, which another state's
#: landing never reads (a reports pod's lsf_projections, about 9.5M rows over 50 states, its biggest states about 1M)
_BIG_STATE_ROWS = 1_000_000


def _big_part(volume: Path, version: str) -> FullPart:
    """the writer's part of CA in the reset table's full (:data:`_BIG_STATE_ROWS` rows), written off the loop."""
    with duckdb.connect(":memory:") as db:
        rows = db.execute(
            f"SELECT 'CA' AS state, geo AS geo_id, geo % 1000 AS votes FROM range({_BIG_STATE_ROWS}) AS r(geo)"  # noqa: S608
        ).fetch_arrow_table()
    return write_full_part(volume, _RESET, "state:CA", rows.cast(_part_rows([]).schema), version)


def _count(world: _World, table: str) -> int:
    """the copy's rows of ``table``, counted where they are (never fetched)."""
    with world.backend.read_snapshot() as cursor:
        return int(cursor.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608


async def test_the_landing_of_one_state_costs_its_own_part_and_keys_never_another_state_or_the_table(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the landing of one state of a reload does work sized to another state or to the table: with
    1,000,000 rows of CA in the reset table's full (mid-change in the landing pass, so it stays staged), the pass that
    lands VA, TX and IL reads no part, writes their parts' rows, VA's five kept keys folded on and the other tables'
    ten held keys of VA, and reads the staged full by key for VA's kept keys alone (never CA's stage, never the
    table); CA then lands on the next pass at the cost of its own part once. Counted at the copy's front doors: the
    pass's own line (``rows``), the staged full's keyed read, the copy's keyed read, and each part read off the
    volume."""
    world = _World(_volume)
    await world.started()
    await _waiting_for_full(world)
    # the reset's load put CA's rows in L3 too (no record of its own: part of the reset); on a thread, as the
    # writer's own work, never the copy's
    await asyncio.to_thread(
        world.l3.db.execute,
        f"INSERT INTO {_RESET} SELECT 'CA', geo, geo % 1000 FROM range({_BIG_STATE_ROWS}) AS r(geo)",  # noqa: S608
    )
    for name in (_OTHER, _PLAIN):
        world.write(name, [("VA", geo, 300 + geo) for geo in range(5)] + [("CA", geo, 400 + geo) for geo in range(5)])
    await world.follower.catch_up()
    small = _AFTER_RESET
    reset_at = f"inc:{world.log.count[_RESET]}"
    parts = (
        *_entry(_volume, _RESET, small, reset_at).parts,
        await asyncio.to_thread(_big_part, _volume, reset_at),
    )
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: FullTable(version=reset_at, parts=parts),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    read = _parts_read(monkeypatch, world)
    # after the full: kept, folded onto it as each state lands
    world.write(_RESET, [("VA", geo, 900 + geo) for geo in range(5)] + [("CA", 7, 907)])
    await world.reloaded(_RESET)
    assert sorted(str(scope) for scope in read) == ["state:CA", "state:TX", "state:VA"], (
        f"each part read once at the stage: {read}"
    )
    read.clear()

    staged_reads: list[Any] = []
    staged_asked: list[int] = []
    stage_rows_of_keys = world.published.stage_rows_of_keys

    def reading_stage(stage: str, table: str, columns: Any, keys: Any, out: Any) -> Any:
        rows = stage_rows_of_keys(stage, table, columns, keys, out)
        staged_asked.append(keys.num_rows)
        staged_reads.append(rows)
        return rows

    monkeypatch.setattr(world.published, "stage_rows_of_keys", reading_stage)
    copy_reads_asked: list[int] = []
    rows_of_keys = copy_reads.QueriedReads.rows_of_keys

    async def reading_copy(self: Any, table: Any, columns: Any, keys: Any, out: Any) -> Any:
        if table.name == _RESET:
            copy_reads_asked.append(keys.num_rows)
        return await rows_of_keys(self, table, columns, keys, out)

    monkeypatch.setattr(copy_reads.QueriedReads, "rows_of_keys", reading_copy)

    def applied_rows() -> list[int]:
        return [
            record.extra_data["rows"]  # type: ignore[attr-defined]
            for record in caplog.records
            if record.getMessage() == "copy follower pass applied"
        ]

    _moves_between_reads(world, "CA")
    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:CA" in stamp.held and "state:VA" not in stamp.held, stamp
    # VA's part (3 rows) and TX's (1), VA's 5 kept keys folded on, and 5 held keys of VA in each other table
    assert applied_rows() == [3 + 1 + 5 + 5 + 5], f"the landing of VA, TX and IL wrote {applied_rows()} rows"
    assert not read, f"the landing read parts off the volume again: {read}"
    # the staged full read by key for the kept keys alone: VA's five, and CA's one (staged, then left out with CA)
    assert sum(staged_asked) == 6, f"the staged full was read past its kept keys: {staged_asked}"
    answered = pa.concat_tables(staged_reads)
    assert answered.num_rows <= 6 and set(answered.column("state").to_pylist()) <= {"CA", "VA"}, answered
    assert sum(copy_reads_asked) <= 5, f"the landing read the copy's rows of the table: {copy_reads_asked}"
    # VA (geos 0-4: the part's three under the five kept) and TX's one; CA not landed, IL gone
    assert _count(world, _RESET) == 6

    staged_reads.clear()
    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    # CA's part once, with at most its kept key and the other tables' 5 held keys of CA each (a stage kept whole
    # from the pass that left CA out is applied as it was staged)
    (rows,) = applied_rows()
    assert _BIG_STATE_ROWS <= rows <= _BIG_STATE_ROWS + 1 + 5 + 5, rows
    assert not read, f"CA's landing read its part off the volume again: {read}"
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    held_count = world.l3.db.execute(f"SELECT count(*) FROM {_RESET}").fetchone()  # noqa: S608
    assert held_count is not None and _count(world, _RESET) == int(held_count[0])
    assert world.same(_OTHER, _PLAIN)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_the_landing_of_one_state_on_the_worker_backend_costs_its_own_part_and_keys_never_another_state(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The worker backend's twin of the in-process landing's cost test: with 1,000,000 rows of CA in the reset table's
    full (mid-change in the landing pass, so it stays staged in the reload worker), the pass that lands VA, TX and IL
    reads no part off the volume again, publishes their staged parts and the change's rows alone (VA's part 3 rows,
    TX's 1, VA's five kept keys, the other tables' ten held keys of VA), and its merge probes no part whole (here the
    kept writes are whole rows, applied as they are, so no held row is read; the by-state held read's own cost is
    ``test_copy_fold_onto_staged_full``'s); CA then lands on the next pass at the cost of its own part once. Measured
    2026-12-14: 19 rows, then 1,000,006. Counted at the pass's own line (``rows``, ``stage_sources.held_read``) and
    each part read off the volume. Flips if a landing publishes the table's every staged part, or shows CA's."""
    world = _World(_volume, shared=True)
    await world.started()
    await _waiting_for_full(world)
    await asyncio.to_thread(
        world.l3.db.execute,
        f"INSERT INTO {_RESET} SELECT 'CA', geo, geo % 1000 FROM range({_BIG_STATE_ROWS}) AS r(geo)",  # noqa: S608
    )
    for name in (_OTHER, _PLAIN):
        world.write(name, [("VA", geo, 300 + geo) for geo in range(5)] + [("CA", geo, 400 + geo) for geo in range(5)])
    await world.follower.catch_up()
    reset_at = f"inc:{world.log.count[_RESET]}"
    parts = (
        *_entry(_volume, _RESET, _AFTER_RESET, reset_at).parts,
        await asyncio.to_thread(_big_part, _volume, reset_at),
    )
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: FullTable(version=reset_at, parts=parts),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    read = _parts_read(monkeypatch, world)
    world.write(_RESET, [("VA", geo, 900 + geo) for geo in range(5)] + [("CA", 7, 907)])
    await world.reloaded(_RESET)
    assert sorted(str(scope) for scope in read) == ["state:CA", "state:TX", "state:VA"], read
    read.clear()

    def lines() -> list[dict[str, Any]]:
        return [
            record.extra_data  # type: ignore[attr-defined]
            for record in caplog.records
            if record.getMessage() == "copy follower pass applied"
        ]

    _moves_between_reads(world, "CA")
    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:CA" in stamp.held and "state:VA" not in stamp.held, stamp
    (line,) = lines()
    assert line["rows"] == 3 + 1 + 5 + 5 + 5, f"the landing of VA, TX and IL published {line['rows']} rows"
    held_read = line["stage_sources"]["held_read"]
    # at most each kept key of results (VA's five, CA's one) and each other table's ten held keys by binary search: a
    # few hundred rows probed, never a part's million
    bound = 16 * (math.ceil(math.log2(_BIG_STATE_ROWS + 1)) + 1)
    assert held_read["unordered_parts"] == 0 and held_read["rows_probed"] <= bound, (held_read, bound)
    assert not read, f"the landing read parts off the volume again: {read}"
    assert sorted(world.copy(_RESET)) == sorted([("VA", geo, 900 + geo) for geo in range(5)] + [("TX", 1, 500)]), (
        "the landing published another state's staged parts"
    )

    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    (line,) = lines()
    assert _BIG_STATE_ROWS <= line["rows"] <= _BIG_STATE_ROWS + 1 + 5 + 5, line["rows"]
    assert not read, f"CA's landing read its part off the volume again: {read}"
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert world.same(_OTHER, _PLAIN)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


def _publish_states_full(world: _World, at: str, states: Sequence[str], *extra: FullPart) -> None:
    """the writer's full at ``at``: the reset table's part of each of ``states`` as L3 holds it now (read by state),
    with ``extra`` parts; tallies whole as L3 holds it."""
    parts = tuple(
        write_full_part(
            world.volume,
            _RESET,
            f"state:{state}",
            _part_rows(
                world.l3.db.execute(
                    f"SELECT {', '.join(_NAMES)} FROM {_RESET} WHERE state = ? ORDER BY geo_id",  # noqa: S608
                    [state],
                ).fetchall()
            ),
            at,
        )
        for state in states
    )
    publish_full_manifest(
        world.volume,
        term=2,
        tables={
            _RESET: FullTable(version=at, parts=(*parts, *extra)),
            _OTHER: _entry(world.volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_reload_of_some_states_lands_in_one_version_with_every_tables_held_keys_and_its_label(
    _volume: Path, shared: bool
) -> None:
    """Flips if a reload of some states (a covered file's: its commit's record named VA complete) is shown before the
    version that lands it, or lands without the changes its table heard after the full, without the other tables' keys
    of VA held while it waited, or under a label that keeps VA back (the owner's rulings of 2026-12-14, order 5): the
    swap applied VA's part alone under the label as it stood, every other table's VA still held, one label over rows of
    two moments. Every version published is judged against the label it carries."""
    world = _World(_volume, recreate=_covered, shared=shared)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    _too_big(world, _RESET, [("VA", 0, 300), ("VA", 9, 309)], [("VA", 3)], ["state:VA", EVERY_STATE_NAMED])
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    world.write(_OTHER, [("VA", 1, 111), ("IL", 2, 212)])
    world.write(_PLAIN, [("VA", 1, 112), ("IL", 2, 213)])
    await world.follower.catch_up()
    assert _of_state(world.copy(_OTHER), "VA") == _of_state(before[_OTHER], "VA")
    _publish_states_full(world, f"inc:{world.log.count[_RESET]}", ["VA"])
    # after the full: kept, folded onto VA's part before it is shown
    world.write(_RESET, [("VA", 2, 902), ("VA", 7, 907)])
    await world.reloaded(_RESET)
    shown = len(published)
    assert world.copy(_RESET) == before[_RESET], "a staged state's part was readable before its landing"
    assert await world.follower.catch_up()
    landed = [copies for _, copies in published[shown:] if copies[_RESET] != before[_RESET]]
    assert landed, "no version landed VA"
    first = landed[0]
    assert first[_RESET] == world.l3.held(_RESET), "VA landed without its later changes folded on"
    assert ("VA", 7, 907) in first[_RESET] and ("VA", 3, 13) not in first[_RESET]
    assert first[_OTHER] == world.l3.held(_OTHER) and first[_PLAIN] == world.l3.held(_PLAIN), (
        "another table's keys held for VA did not land with it"
    )
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_reloaded_state_mid_change_stays_staged_under_its_old_label_while_the_quiet_one_lands(
    _volume: Path, shared: bool
) -> None:
    """Flips if, of a reload of some states (VA and IL, a covered file's), a state that moves in the landing pass
    (between its two stamp reads) lands in it, or holds the quiet one back, or if any version published meanwhile
    labels a state over rows of two moments (the owner's ruling of 2026-12-14, (b) state by state): VA lands; IL keeps
    the copy's rows from before the full in every table under its old label, and lands on the next pass."""
    world = _World(_volume, recreate=_covered, shared=shared)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    _too_big(world, _RESET, [("VA", 0, 300), ("IL", 0, 400)], [], ["state:VA", "state:IL", EVERY_STATE_NAMED])
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    world.write(_OTHER, [("VA", 1, 711), ("IL", 1, 811)])
    await world.follower.catch_up()
    _publish_states_full(world, f"inc:{world.log.count[_RESET]}", ["IL", "VA"])
    await world.reloaded(_RESET)
    _moves_between_reads(world, "IL")
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held, stamp
    assert "state:VA" not in stamp.held, f"the quiet state was held back by the busy one: {stamp!r}"
    for name in (_RESET, _OTHER):
        copy, now = world.copy(name), world.l3.held(name)
        assert _of_state(copy, "IL") == _of_state(before[name], "IL"), f"{name}'s IL moved under its held label"
        assert _of_state(copy, "VA") == _of_state(now, "VA"), f"{name}'s VA did not land"
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert world.same()
    assert len(published) >= 2
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    world.follower.stop()


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_reload_held_past_the_cap_lands_only_with_the_waiting_tables_state_and_its_label(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if a table's reload of the states it held past the cap (tallies' VA, while results waits for a lost VA
    file) is shown while results still holds VA back: the swap applied it alone under a label that keeps VA at the
    epoch the copy held it at, results' VA still from before (the gap named in the label fix's landing diagnosis).
    It stays staged until results catches up, then lands with results' VA and VA's label in one version; every
    version published is judged against its label, and nothing is read from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _StatesAsks()
    world = _World(_volume, recreate=asks, shared=shared)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published, wrong = _judging(world, before)
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    saved = await asyncio.to_thread((_volume / lost).read_bytes)
    (_volume / lost).unlink()
    await world.follower.catch_up()
    world.write(_OTHER, [("VA", geo, 700 + geo) for geo in range(4)])
    await world.follower.catch_up()
    for _ in range(500):
        if world.follower.status().full_reach.get(_OTHER) == ("state:VA",):
            break
        await asyncio.sleep(0.01)
    assert world.follower.status().full_reach.get(_OTHER) == ("state:VA",), world.follower.status()
    newest = f"inc:{world.log.count[_OTHER]}"
    held = world.l3.held(_OTHER)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _OTHER: FullTable(
                version=newest,
                parts=(
                    write_full_part(_volume, _OTHER, "state:VA", _part_rows(_of_state(held, "VA")), newest),
                    write_full_part(_volume, _OTHER, "state:IL", _part_rows(_of_state(held, "IL")), "inc:1"),
                ),
            )
        },
    )
    await world.reloaded(_OTHER)
    await world.follower.catch_up()
    assert _of_state(world.copy(_OTHER), "VA") == _of_state(before[_OTHER], "VA"), (
        "tallies' VA was shown while results still holds VA back"
    )
    shown = len(published)
    (_volume / lost).write_bytes(saved)
    async with asyncio.timeout(10):
        while _RESET in world.follower.status().waiting_for_file:
            await asyncio.sleep(0.01)
    assert await world.follower.catch_up()
    landed = [copies for _, copies in published[shown:] if copies[_OTHER] != before[_OTHER]]
    assert landed, "tallies' VA never landed"
    assert landed[0][_RESET] == world.l3.held(_RESET), "tallies' VA landed without results' VA"
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    assert world.same()
    assert world.l3.statements[_RESET] == world.l3.statements[_OTHER] == 0
    world.follower.stop()


async def test_the_landing_of_a_reload_of_some_states_costs_each_states_own_part_and_keys(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the landing of a reload of some states (VA and CA, a covered file's) does work sized to another state
    or to the table: with 1,000,000 rows of CA in the full (mid-change in the landing pass, so it stays staged), the
    pass that lands VA reads no part, writes VA's part (4 rows), VA's five kept keys folded on and the other tables'
    ten held keys of VA, and reads the staged parts by key for the kept keys alone (VA's five and CA's one, never CA's
    stage whole, never the table); IL, not reloaded, is never read; CA then lands on the next pass at the cost of its
    own part once. Counted at the copy's front doors, as the whole reload's landing cost test counts them."""
    world = _World(_volume, recreate=_covered)
    await world.started()
    await asyncio.to_thread(
        world.l3.db.execute,
        f"INSERT INTO {_RESET} SELECT 'CA', geo, geo % 1000 FROM range({_BIG_STATE_ROWS}) AS r(geo)",  # noqa: S608
    )
    _too_big(
        world,
        _RESET,
        [("VA", 0, 300), ("VA", 1, 301), ("VA", 9, 309)],
        [("VA", 3)],
        ["state:VA", "state:CA", EVERY_STATE_NAMED],
    )
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    for name in (_OTHER, _PLAIN):
        world.write(name, [("VA", geo, 300 + geo) for geo in range(5)] + [("CA", geo, 400 + geo) for geo in range(5)])
    await world.follower.catch_up()
    covered_at = f"inc:{world.log.count[_RESET]}"
    read = _parts_read(monkeypatch, world)
    big = await asyncio.to_thread(_big_part, _volume, covered_at)
    await asyncio.to_thread(_publish_states_full, world, covered_at, ["IL", "VA"], big)
    # after the full: kept, folded onto it as each state lands
    world.write(_RESET, [("VA", geo, 900 + geo) for geo in range(5)] + [("CA", 7, 907)])
    await world.reloaded(_RESET)
    assert sorted(str(scope) for scope in read) == ["state:CA", "state:VA"], f"each part read once at the stage: {read}"
    read.clear()

    staged_reads: list[Any] = []
    staged_asked: list[int] = []
    stage_rows_of_keys = world.published.stage_rows_of_keys

    def reading_stage(stage: str, table: str, columns: Any, keys: Any, out: Any) -> Any:
        rows = stage_rows_of_keys(stage, table, columns, keys, out)
        staged_asked.append(keys.num_rows)
        staged_reads.append(rows)
        return rows

    monkeypatch.setattr(world.published, "stage_rows_of_keys", reading_stage)
    copy_reads_asked: list[int] = []
    rows_of_keys = copy_reads.QueriedReads.rows_of_keys

    async def reading_copy(self: Any, table: Any, columns: Any, keys: Any, out: Any) -> Any:
        if table.name == _RESET:
            copy_reads_asked.append(keys.num_rows)
        return await rows_of_keys(self, table, columns, keys, out)

    monkeypatch.setattr(copy_reads.QueriedReads, "rows_of_keys", reading_copy)

    def applied_rows() -> list[int]:
        return [
            record.extra_data["rows"]  # type: ignore[attr-defined]
            for record in caplog.records
            if record.getMessage() == "copy follower pass applied"
        ]

    _moves_between_reads(world, "CA")
    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:CA" in stamp.held and "state:VA" not in stamp.held, stamp
    # VA's part (geos 0, 1, 2, 9), VA's 5 kept keys folded on, and 5 held keys of VA in each other table
    assert applied_rows() == [4 + 5 + 5 + 5], f"the landing of VA wrote {applied_rows()} rows"
    assert not read, f"the landing read parts off the volume again: {read}"
    assert sum(staged_asked) == 6, f"the staged parts were read past the kept keys: {staged_asked}"
    answered = pa.concat_tables(staged_reads)
    assert answered.num_rows <= 6 and set(answered.column("state").to_pylist()) <= {"CA", "VA"}, answered
    assert sum(copy_reads_asked) <= 5, f"the landing read the copy's rows of the table: {copy_reads_asked}"
    # VA's geos 0-4 and 9, IL's four as the copy held them; CA not landed
    assert _count(world, _RESET) == 6 + 4

    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    (rows,) = applied_rows()
    assert _BIG_STATE_ROWS <= rows <= _BIG_STATE_ROWS + 1 + 5 + 5, rows
    assert not read, f"CA's landing read its part off the volume again: {read}"
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    held_count = world.l3.db.execute(f"SELECT count(*) FROM {_RESET}").fetchone()  # noqa: S608
    assert held_count is not None and _count(world, _RESET) == int(held_count[0])
    assert world.same(_OTHER, _PLAIN)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_the_landing_of_a_reload_of_some_states_on_the_worker_backend_costs_each_states_own_part_and_keys(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The worker backend's twin of the in-process cost test of a reload of some states (VA and CA, a covered file's):
    only VA's and CA's parts are read off the volume, once, at the stage (never IL's, never the table's); with
    1,000,000 rows of CA staged in the reload worker (mid-change in the landing pass), the pass that lands VA publishes
    VA's staged part and the change's rows alone (VA's part 4 rows, its five kept keys, the other tables' ten held keys
    of VA), reads no part off the volume, and its merge probes no part whole; CA then lands on the next pass at the
    cost of its own part once. Counted at the pass's own line (``rows``, ``stage_sources.held_read``) and each part read
    off the volume. Flips if a landing publishes another state's staged parts, or the reload stages the table whole."""
    world = _World(_volume, recreate=_covered, shared=True)
    await world.started()
    await asyncio.to_thread(
        world.l3.db.execute,
        f"INSERT INTO {_RESET} SELECT 'CA', geo, geo % 1000 FROM range({_BIG_STATE_ROWS}) AS r(geo)",  # noqa: S608
    )
    _too_big(
        world,
        _RESET,
        [("VA", 0, 300), ("VA", 1, 301), ("VA", 9, 309)],
        [("VA", 3)],
        ["state:VA", "state:CA", EVERY_STATE_NAMED],
    )
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    for name in (_OTHER, _PLAIN):
        world.write(name, [("VA", geo, 300 + geo) for geo in range(5)] + [("CA", geo, 400 + geo) for geo in range(5)])
    await world.follower.catch_up()
    covered_at = f"inc:{world.log.count[_RESET]}"
    read = _parts_read(monkeypatch, world)
    big = await asyncio.to_thread(_big_part, _volume, covered_at)
    await asyncio.to_thread(_publish_states_full, world, covered_at, ["IL", "VA"], big)
    world.write(_RESET, [("VA", geo, 900 + geo) for geo in range(5)] + [("CA", 7, 907)])
    await world.reloaded(_RESET)
    assert sorted(str(scope) for scope in read) == ["state:CA", "state:VA"], read
    read.clear()

    def lines() -> list[dict[str, Any]]:
        return [
            record.extra_data  # type: ignore[attr-defined]
            for record in caplog.records
            if record.getMessage() == "copy follower pass applied"
        ]

    _moves_between_reads(world, "CA")
    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:CA" in stamp.held and "state:VA" not in stamp.held, stamp
    (line,) = lines()
    assert line["rows"] == 4 + 5 + 5 + 5, f"the landing of VA published {line['rows']} rows"
    held_read = line["stage_sources"]["held_read"]
    bound = 16 * (math.ceil(math.log2(_BIG_STATE_ROWS + 1)) + 1)
    assert held_read["unordered_parts"] == 0 and held_read["rows_probed"] <= bound, (held_read, bound)
    assert not read, f"the landing read parts off the volume again: {read}"
    il = [("IL", geo, 20 + geo) for geo in range(4)]
    assert sorted(world.copy(_RESET)) == sorted([("VA", geo, 900 + geo) for geo in range(5)] + [("VA", 9, 309), *il]), (
        "the landing published another state's staged parts, or lost a state it did not reload"
    )

    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    (line,) = lines()
    assert _BIG_STATE_ROWS <= line["rows"] <= _BIG_STATE_ROWS + 1 + 5 + 5, line["rows"]
    assert not read, f"CA's landing read its part off the volume again: {read}"
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, stamp
    assert world.same(_OTHER, _PLAIN)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


#: the keys of the held state written while a table waits: a night's backlog behind one wait, the change-cost bar's
#: size (a reports pod, 2026-12-06, held 14.8M rows over 18 minutes; one table's share of a pass's bound here)
_HELD_BACKLOG = 100_000


async def test_a_pass_during_a_hold_costs_the_change_not_the_backlog_held_behind_the_wait(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a pass while a scope is held whole for a waiting table does work sized to what is held back rather than
    to the change: with 100,000 keys of VA held behind results' wait in each of tallies (on delta files: left in their
    files, never read) and plain (read from L3 by key: put back once and parked behind the wait), a pass for five IL
    keys of each takes those ten keys, reads plain's five from L3 in one keyed statement, and none of VA's; VA stays
    as the label names it. Counted at the pass's own line (``taken``)."""
    world = _World(_volume, recreate=_pending)
    await world.started()
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    (_volume / lost).unlink()
    await world.follower.catch_up()
    assert lost in world.follower.status().waiting_for_file[_RESET]
    va_before = {name: [row for row in world.copy(name) if row[0] == "VA"] for name in (_OTHER, _PLAIN)}

    backlog = [("VA", 1_000 + geo, geo) for geo in range(_HELD_BACKLOG)]
    # on a thread: the writer's file and L3's rows of a night's backlog, never on the loop
    await asyncio.to_thread(world.write, _OTHER, backlog)
    await asyncio.to_thread(world.write, _PLAIN, backlog)
    await world.follower.catch_up()
    for name in (_OTHER, _PLAIN):
        assert [row for row in world.copy(name) if row[0] == "VA"] == va_before[name], f"{name}'s VA applied"

    world.write(_OTHER, [("IL", geo, 600 + geo) for geo in range(5)])
    world.write(_PLAIN, [("IL", geo, 700 + geo) for geo in range(5)])
    statements = world.l3.statements[_PLAIN]
    caplog.clear()
    with caplog.at_level("INFO", logger=copy_follower.__name__):
        assert await world.follower.catch_up()
    lines = [
        record.extra_data  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == "copy follower pass applied"
    ]
    assert len(lines) == 1, lines
    assert lines[0]["taken"]["keys"] == 10, f"the pass took what is held back, not the change: {lines[0]['taken']}"
    assert world.l3.statements[_PLAIN] - statements == 1, "plain's held keys were read again"
    stamp = world.follower.status().stamp
    assert isinstance(stamp, PartialStamp) and "state:VA" in stamp.held
    for name in (_OTHER, _PLAIN):
        copy = world.copy(name)
        assert [row for row in copy if row[0] == "VA"] == va_before[name]
        assert [row for row in copy if row[0] == "IL"] == [row for row in world.l3.held(name) if row[0] == "IL"]
    world.follower.stop()


async def test_arrival_parts_written_on_the_worker_backend_during_a_hold_obey_it(_volume: Path) -> None:
    """Flips if, on the copy's worker backend (each change applied in its apply worker, a key no part holds written to
    the change's arrival part), a held scope's rows reach a published version while the label holds the scope back:
    keys of VA and IL no part holds (new geos) and keys a part holds are written to the other tables while results
    waits for a lost delta file of VA. Every version published is judged against the label it carries; IL's arrival
    rows land, VA's wait; once the file is back, VA's land in the version that moves its label."""
    world = _World(_volume, recreate=_pending, shared=True)
    await world.started()
    before = {name: world.copy(name) for name in (_RESET, _OTHER, _PLAIN)}
    published: list[Any] = []
    wrong: list[str] = []

    def judged(stamp: Any) -> None:
        published.append(stamp)
        wrong.extend(_untrue_under_the_label(world, before, stamp))

    world.follower.on_change(judged)
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    saved = await asyncio.to_thread((_volume / lost).read_bytes)
    (_volume / lost).unlink()
    await world.follower.catch_up()
    assert lost in world.follower.status().waiting_for_file[_RESET]

    for geo in (50, 51):
        world.write(_OTHER, [("VA", geo, 7000 + geo), ("IL", geo, 8000 + geo), ("VA", 1, geo)])
        world.write(_PLAIN, [("VA", geo, 7100 + geo), ("IL", geo, 8100 + geo)])
        await world.follower.catch_up()
        stamp = world.follower.status().stamp
        assert isinstance(stamp, PartialStamp) and "state:VA" in stamp.held, stamp
    assert published, "no version was published during the hold"
    for name in (_OTHER, _PLAIN):
        assert ("IL", 51, (8000 if name == _OTHER else 8100) + 51) in world.copy(name), f"{name}'s IL did not land"
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)

    (_volume / lost).write_bytes(saved)
    async with asyncio.timeout(10):
        while _RESET in world.follower.status().waiting_for_file:
            await asyncio.sleep(0.01)
    assert await world.follower.catch_up()
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) or not stamp.held, f"still held after the wait: {stamp!r}"
    assert world.same()
    assert not wrong, "a published version misstated its rows:\n" + "\n".join(wrong)
    world.follower.stop()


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
    # the writer's part files are written in a thread, off the loop the stall guard watches; the manifest that
    # names them is published on the loop, in this turn as before
    entries = await asyncio.to_thread(
        lambda: {
            _RESET: FullTable(
                version=newest,
                parts=(
                    write_full_part(_volume, _RESET, "state:VA", _part_rows([r for r in held if r[0] == "VA"]), newest),
                    write_full_part(
                        _volume, _RESET, "state:IL", _part_rows([("IL", i, 20 + i) for i in range(4)]), "inc:1"
                    ),
                ),
            )
        }
    )
    publish_full_manifest(_volume, term=2, tables=entries)
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0


async def test_keys_held_back_for_a_waiting_tables_scope_past_the_cap_wait_for_a_full_of_just_their_states(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if another table's keys held back for a scope a waiting table holds whole (the owner's ruling of
    2026-12-14) grow past HELD_WHILE_WAITING_CAP with no end, are dropped, or send that table to reload whole or to
    read L3: while results waits for a lost VA file, tallies' VA keys are held with it and its IL keys apply; past the
    cap tallies waits for and asks for the full of VA alone, through the held cap's own path, and once the full is
    published and the file is back every table equals L3, nothing read from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _StatesAsks()
    world = _World(_volume, recreate=asks)
    await world.started()
    world.write(_RESET, [("VA", 0, 900)])
    lost = world.log.records[(_RESET, f"inc:{world.log.count[_RESET]}")].delta_file
    assert lost is not None
    saved = await asyncio.to_thread((_volume / lost).read_bytes)
    (_volume / lost).unlink()
    await world.follower.catch_up()
    assert lost in world.follower.status().waiting_for_file[_RESET]

    # three of tallies' VA keys fit the cap: held with results' VA; its IL key applies
    world.write(_OTHER, [("VA", geo, 700 + geo) for geo in range(3)])
    world.write(_OTHER, [("IL", 1, 711)])
    await world.follower.catch_up()
    assert _OTHER not in world.follower.status().waiting_for_full
    assert ("IL", 1, 711) in world.copy(_OTHER)
    assert ("VA", 0, 700) not in world.copy(_OTHER)

    # a fourth passes it: tallies waits for the full of VA alone, and asks the writer to fold it
    world.write(_OTHER, [("VA", 9, 709)])
    await world.follower.catch_up()
    assert "held_past_cap" in world.follower.status().waiting_for_full.get(_OTHER, ""), world.follower.status()
    for _ in range(500):
        if world.follower.status().full_reach.get(_OTHER) == ("state:VA",) and asks.states:
            break
        await asyncio.sleep(0.01)
    assert world.follower.status().full_reach.get(_OTHER) == ("state:VA",), world.follower.status().full_reach
    assert {(table, states) for table, states, _ in asks.states} == {(_OTHER, frozenset({"state:VA"}))}, asks.states

    # the writer folds tallies' VA past the newest change heard; its IL part stays at the version it was folded at
    newest = f"inc:{world.log.count[_OTHER]}"
    held = world.l3.held(_OTHER)
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _OTHER: FullTable(
                version=newest,
                parts=(
                    write_full_part(_volume, _OTHER, "state:VA", _part_rows([r for r in held if r[0] == "VA"]), newest),
                    write_full_part(
                        _volume, _OTHER, "state:IL", _part_rows([("IL", i, 20 + i) for i in range(4)]), "inc:1"
                    ),
                ),
            )
        },
    )
    await world.reloaded(_OTHER)
    (_volume / lost).write_bytes(saved)
    async with asyncio.timeout(10):
        while _RESET in world.follower.status().waiting_for_file:
            await asyncio.sleep(0.01)
    assert await world.follower.catch_up()
    assert world.same(), "a key held back for the wait was lost"
    assert world.l3.statements[_RESET] == world.l3.statements[_OTHER] == 0


async def test_a_lost_file_merged_into_a_held_past_cap_wait_whose_states_are_not_yet_named_reloads_only_their_states(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a lost file's wait merged into a wait past the held cap, before the states the keys it forgot touch are
    named, widens the reload to the whole table (2026-12-03): both waits' states are known (the lost file's
    record names VA complete) or still to be named (the forgotten keys are VA's), so only VA's part is loaded, the full
    judged by it alone, and the copy ends equal to L3, reading nothing from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    named = asyncio.Event()
    real_run = COPY_WORKERS.run

    async def judged_later(job: Any, *args: Any, **kwargs: Any) -> Any:
        if job is heard_scopes_job:
            # the forgotten keys' states are named, in the copy's workers (``drift_workers=``), only once the lost
            # file's wait has merged into the held cap's
            await named.wait()
        return await real_run(job, *args, **kwargs)

    monkeypatch.setattr(COPY_WORKERS, "run", judged_later)
    world = _World(_volume, recreate=_StatesAsks())
    await world.started()
    _intent(world, _RESET, "VA", [("VA", 50, 5)])
    await world.follower.catch_up()
    for geo in range(1, 5):
        world.write(_RESET, [("VA", geo, 900 + geo)])
        await world.follower.catch_up()
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET]
    _too_big(world, _RESET, [("VA", 0, 300)], [], ["state:VA", EVERY_STATE_NAMED])
    await world.follower.catch_up()
    assert "file_lost" in world.follower.status().waiting_for_full[_RESET], world.follower.status()
    named.set()
    for _ in range(500):
        if world.follower.status().full_reach.get(_RESET) == ("state:VA",):
            break
        await asyncio.sleep(0.01)
    assert world.follower.status().full_reach.get(_RESET) == ("state:VA",), "the merged wait reloads the whole table"

    newest = f"inc:{world.log.count[_RESET]}"
    held = world.l3.held(_RESET)
    # the writer's part files are written in a thread, off the loop the stall guard watches; the manifest that
    # names them is published on the loop, in this turn as before
    entries = await asyncio.to_thread(
        lambda: {
            _RESET: FullTable(
                version=newest,
                parts=(
                    write_full_part(_volume, _RESET, "state:VA", _part_rows([r for r in held if r[0] == "VA"]), newest),
                    write_full_part(
                        _volume, _RESET, "state:IL", _part_rows([("IL", i, 20 + i) for i in range(4)]), "inc:1"
                    ),
                ),
            )
        }
    )
    publish_full_manifest(_volume, term=2, tables=entries)
    read = _parts_read(monkeypatch, world)
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert read == ["state:VA"], read
    assert world.same(_RESET)
    assert _RESET not in world.follower.status().waiting_for_file
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


@pytest.mark.parametrize("answer", [None, "covered"], ids=["lost", "covered"])
async def test_a_lost_file_whose_commit_is_known_to_have_written_no_state_waits_for_nothing_and_reloads_nothing(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, answer: str | None
) -> None:
    """Flips if a copy told of a lost or covered delta file whose record names its commit's states complete and none
    (``complete_scopes`` answers ``()``: a commit of no row and no delete marker) waits for a full, holds the table, or
    reloads it, whole or any state (2026-12-03: ``states or None`` read "known to be none" as "not known" and
    reloaded the whole table). Nothing is waited for, counted or read off the volume, and the table's later changes
    apply at once, ending equal to L3 with nothing read from L3."""
    world = _World(_volume, recreate=_covered if answer == "covered" else None)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    before = _reloads()
    _too_big(world, _RESET, [], [], [EVERY_STATE_NAMED])
    await world.follower.catch_up()
    await asyncio.sleep(0.05)  # several looks, and the writer's answer, were anything waited for
    status = world.follower.status()
    assert _RESET not in status.waiting_for_full, status.waiting_for_full
    assert _RESET not in status.waiting_for_file, status.waiting_for_file

    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    assert ("VA", 1, 111) in world.copy(_RESET)
    assert world.same()
    assert read == []
    assert _counted(before) == {}
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


# --- a table behind on change notes naming a whole-table write waits for a full past them -----------------


class _WholeNotes:
    """the change notes of the copy's tenant: every bracket names a whole-table write (a reset, a file load, a large
    copy) whose reach they cannot say; counts the pages read."""

    def __init__(self) -> None:
        self.pages = 0

    async def noted_keys(self, table: str, **kwargs: Any) -> NotedKeysPage | str:
        self.pages += 1
        return NotedKeysPage(keys=(), whole_table=True, next=None)


def _unnamed(world: _World, table: str, rows: list[tuple[str, int, int]]) -> str:
    """a commit whose record names no row, no file and no notes bracket (a lost write's recovery whose notes could not
    name its rows): the registry is behind on the table (``keys_unknown``) until the notes answer; its epoch."""
    world.l3.put(table, rows)
    world.log.count[table] += 1
    token = f"{world.log.incarnation[table]}:{world.log.count[table]}"
    world.log.records[(table, token)] = EpochChange(table=table, token=token, keys_unknown=True)
    world.lock.commit(*{f"state:{row[0]}" for row in rows})
    return token


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_table_behind_on_notes_naming_a_whole_write_reloads_from_the_full_past_the_generation_read(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, shared: bool
) -> None:
    """Flips if a copy of a table it loads from the volume, behind with change notes that name a whole-table write
    (``notes_whole``), stays behind every pass with no exit but a restart (2026-12-03), holds the other
    tables back meanwhile, takes a full past its mark but before the generation it read (whose version, adopted, walks
    into the same hole), or reloads a state the full did not move. It must wait for a full at or past the generation
    read, ask the writer to fold every state to there, reload only the parts that full moved (counted
    ``notes_whole_parts``, one part of two said at WARNING), and follow the log from the full's version: current, equal
    to L3, nothing read from L3."""
    asks = _StatesAsks()
    world = _World(_volume, recreate=asks, shared=shared)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    before = _reloads()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    past_mark = f"inc:{world.log.count[_RESET]}"
    notes = _WholeNotes()
    world.registry.set_noted_keys_reader(notes)
    behind_at = _unnamed(world, _RESET, [("VA", 2, 222)])
    await world.follower.catch_up()
    status = world.follower.status()
    assert _RESET in status.waiting_for_full, (status.behind, status.waiting_for_full)
    assert _RESET not in status.behind
    world.write(_OTHER, [("IL", 9, 9)])
    assert await world.follower.catch_up(), "a table waiting for its full held the others back"
    assert world.same(_OTHER, _PLAIN)
    # a full past the copy's mark but before the generation it read: never taken
    await _recovered(world, past_mark, ("state:VA",))
    await asyncio.sleep(0.05)
    assert _RESET in world.follower.status().waiting_for_full
    assert read == []
    assert (_RESET, frozenset({EVERY_STATE}), behind_at) in asks.states, asks.states
    # the writer's fold at the generation read: VA folded again, IL's part carried as it was
    await _recovered(world, behind_at, ("state:VA",))
    with caplog.at_level("WARNING"):
        await world.reloaded(_RESET)
    assert read == ["state:VA"], "only the state the full folded again is read off the volume"
    assert _counted(before) == {"notes_whole_parts": 1}
    said = [r.extra_data for r in caplog.records if getattr(r, "extra_data", {}).get("why") == "notes_whole_parts"]  # type: ignore[attr-defined]
    assert [(d["table"], d["parts"], d["of"]) for d in said] == [(_RESET, 1, 2)]
    world.write(_RESET, [("IL", 3, 333), ("VA", 3, 334)])
    assert await world.follower.catch_up()
    assert world.follower.status().behind == {}
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert world.registry.generation_marks.recorded(_RESET) == f"inc:{world.log.count[_RESET]}"
    world.follower.stop()


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_table_waiting_past_whole_notes_whose_log_is_then_lost_reloads_from_the_recovered_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if a table waiting for a full past a whole-table note in its change notes keeps that wait once
    its epoch log is lost: the writer's recovery publishes the table under the new log's incarnation, never at the
    generation the wait names, so it would wait for ever. The lost log's wait replaces it; the recovered full (a full of
    the new log holds every commit of the lost one) is reloaded as far as it moved, and the copy follows the new log,
    equal to L3, nothing read from L3."""
    world = _World(_volume, recreate=_StatesAsks(), shared=shared)
    read = _parts_read(monkeypatch, world)
    await world.started()
    read.clear()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    world.registry.set_noted_keys_reader(_WholeNotes())
    _unnamed(world, _RESET, [("VA", 2, 222)])
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_full
    await _recovered(world, recovered_at, ("state:VA",))
    await world.reloaded(_RESET)
    assert read == ["state:VA"]
    world.write(_RESET, [("IL", 3, 333)])
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    assert world.registry.generation_marks.recorded(_RESET) == f"new:{world.log.count[_RESET]}"
    world.follower.stop()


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

    def seeded() -> None:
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

    # the setup's DuckDB statements and part files run in a thread, off the loop the stall guard watches
    await asyncio.to_thread(seeded)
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

    def seeded() -> None:
        for name in (_RESET, _OTHER, _PLAIN):
            world.l3.put(name, rows)
        publish_full_manifest(_volume, term=1, tables={name: _entry(_volume, name, rows, "inc:1") for name in _OPTED})
        for load in range(6):
            state = ("VA", "IL")[load % 2]
            _committed_load(world, state, [(state, 100 + load, load), (state, 200 + load, load)])

    # the setup's DuckDB statements and part and delta files run in a thread, off the loop the stall guard watches
    await asyncio.to_thread(seeded)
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

    def seeded() -> None:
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

    # the setup's DuckDB statements and part and delta files run in a thread, off the loop the stall guard watches
    await asyncio.to_thread(seeded)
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

    def seeded() -> None:
        for name in (_RESET, _OTHER, _PLAIN):
            world.l3.put(name, rows)
        publish_full_manifest(_volume, term=1, tables={name: _entry(_volume, name, rows, "inc:1") for name in _OPTED})

    # the setup's DuckDB statements and part files run in a thread, off the loop the stall guard watches
    await asyncio.to_thread(seeded)
    applied: list[str] = []
    apply_staged = world.published.apply_staged

    async def counted_apply(changes: Any, *, mark: int | None = None) -> int:
        done = int(await apply_staged(changes, mark=mark))
        applied.extend(change.table for change in changes if change.whole)
        if applied == [_RESET]:
            # the writer folds twice while the start applies: two fulls of the same rows, the first one's parts swept
            for _ in range(2):
                await _publish(_volume, term=1, tables={name: (rows, "inc:1") for name in _OPTED})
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
    await _publish(_volume, term=2, tables={_RESET: (list(world.l3.held(_RESET)), newest)})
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

    def written() -> None:
        for name in (_RESET, _OTHER, _PLAIN):
            world.l3.put(name, base)
        for step in range(2, 11):  # inc:2 .. inc:10, each touching both states
            world.write(_RESET, [("VA", 100 + step, step), ("IL", 100 + step, step)])

    def published() -> None:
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

    # the setup's DuckDB statements and part and delta files run in a thread: together on the loop they held it
    # 0.329 s against a 0.250 s limit on a slow runner (threetears.core.testing.loop_stall)
    await asyncio.to_thread(written)
    assert await world.log.current(_RESET) == "inc:10"
    await asyncio.to_thread(published)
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

    async def full(term: int) -> None:
        await _publish(
            _volume,
            term=term,
            tables={
                _RESET: (_AFTER_RESET, reset_at),
                _OTHER: (world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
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
                await full(term)
                pins = (await reader.positions()).pinned_fulls()
                for file in deletable_full_files(_volume, pinned=pins):
                    (_volume / file).unlink(missing_ok=True)
                published.append(term)
        try:
            return await real(self, *args, **kwargs)
        except FileNotFoundError as exc:
            missed.append(str(exc))
            raise

    # on the loop, as before: an await here would let the copy start the reload before ``stage`` is patched
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, reset_at),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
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


def _unconfirmed_waits() -> float:
    labels = {"table": _RESET, "why": "file_unconfirmed"}
    return REGISTRY.get_sample_value("copy_follower_delta_file_waits_total", labels) or 0.0


async def test_a_loads_intent_applied_after_the_record_confirming_its_file_begins_no_wait(_volume: Path) -> None:
    """Flips if a copy waits for a load's file when the registry applies the load's intent after the record confirming
    that file (the writer's own apply first, the walk's intent after): the confirm applied the file once, so the intent
    must begin no wait and ask nobody. Today's state, local run 15 (2026-12-07): 15 intents were applied after their
    confirm, the copy waited for a file already confirmed, once 51.7 s, once into the 03:11 cap trip."""
    world = _World(_volume, recreate=_Asked())
    await world.started()
    loaded = [("VA", 50 + geo, geo) for geo in range(4)]
    intent = _intent(world, _RESET, "VA", loaded)
    file = world.log.records[(_RESET, intent)].delta_file
    assert file is not None
    world.l3.db.execute(f"DELETE FROM {_RESET} WHERE state = ?", ["VA"])  # noqa: S608
    world.l3.put(_RESET, loaded)
    confirm = world.log.clear(_RESET, [{"state": "VA"}], file)
    world.lock.commit("state:VA")
    before = _unconfirmed_waits()
    # the confirm applied first, then the intent
    await world.registry.apply_epoch_change(world.log.records[(_RESET, confirm)])
    await world.registry.apply_epoch_change(world.log.records[(_RESET, intent)])
    assert await world.follower.catch_up()
    assert _unconfirmed_waits() == before, "a wait began for a file already confirmed"
    assert not world.follower.status().waiting_for_file
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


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


#: the states a load over a standing backlog names: every state the table's backlog holds, as an LSF load does
_LOAD_STATES = tuple(f"S{n}" for n in range(10))

#: the held-cap tests' scale: every bound their backlog and their commits reach, and the commits themselves, a twentieth
#: of the copy's own (:func:`_held_cap_scaled`): HELD_WHILE_WAITING_CAP (500,000), PASS_STAGE_KEYS (250,000),
#: KEPT_STAGE_ROWS (1,000,000), ``copy_key_work.HEARD_INLINE_TEXT_KEYS`` (100,000) and the 100,000-key commits. Why
#: (#1463, 2026-12-09): at the copy's own sizes the counting test built a 1,000,000-key backlog and heard 100,000 keys
#: more, 150-460 s a run while it paged at 50 keys and made its keys on the loop, and still ~25 s once it paged as the
#: copy does (64717a504) and made them off the loop, the default suite's longest test by far (its p99 is 3.5 s). What
#: it proves is a ratio, never a size: the backlog twice the cap and four passes' bound, heard in the worker as one
#: batch (past HEARD_INLINE_TEXT_KEYS) while each commit is heard on the loop (at it); the keys heard in the wait a
#: fifth of the cap, six fifths for the trip; and the stage of the backlog with the wait's keys past KEPT_STAGE_ROWS
#: summed over its ten states, each state far under it alone (the bound a sliced state is judged by alone, 2026-12-18).
#: The unscaled bounds stay unscaled because neither size reaches them: a commit (5,000 keys) is past
#: ``copy_key_work.INLINE_KEYS`` (2,000) and ``_TAKEN_INLINE_KEYS`` (500) as 100,000 was. The record bound is the
#: writer's and stays unscaled (:meth:`_Log.commit`): a commit is three records of its file here, 44 at full size
_HELD_SCALE = 20
_HELD_CAP = copy_follower.HELD_WHILE_WAITING_CAP // _HELD_SCALE
_HELD_BOUND = copy_follower.PASS_STAGE_KEYS // _HELD_SCALE
_HELD_KEPT = copy_follower.KEPT_STAGE_ROWS // _HELD_SCALE
_HELD_INLINE = HEARD_INLINE_TEXT_KEYS // _HELD_SCALE
_HELD_COMMIT = 100_000 // _HELD_SCALE
_HELD_CAP_BACKLOG = len(_LOAD_STATES) * _HELD_COMMIT


@pytest.fixture
def _held_cap_scaled(monkeypatch: pytest.MonkeyPatch) -> None:
    """HELD_WHILE_WAITING_CAP, PASS_STAGE_KEYS, KEPT_STAGE_ROWS and HEARD_INLINE_TEXT_KEYS at the held-cap tests' scale
    (:data:`_HELD_SCALE`), as this file's other cap tests patch the cap; fails if a ratio the tests prove drifts."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", _HELD_CAP)
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", _HELD_BOUND)
    monkeypatch.setattr(copy_follower, "KEPT_STAGE_ROWS", _HELD_KEPT)
    monkeypatch.setattr(copy_follower, "HEARD_INLINE_TEXT_KEYS", _HELD_INLINE)
    # the backlog: past the cap, more than one pass's bound, heard in the worker as one batch
    assert _HELD_CAP_BACKLOG > _HELD_CAP and _HELD_CAP_BACKLOG > 2 * _HELD_BOUND and _HELD_CAP_BACKLOG > _HELD_INLINE
    # a commit: under the cap alone and over it six times, heard on the loop, its keys taken in the worker
    assert _HELD_COMMIT < _HELD_CAP < 6 * _HELD_COMMIT and INLINE_KEYS < _HELD_COMMIT <= _HELD_INLINE
    # the backlog and the wait's keys: past the kept bound summed over the states; one state's (its commit and its share
    # of the wait's) far under it
    assert _HELD_CAP_BACKLOG + _HELD_COMMIT > _HELD_KEPT > 2 * (_HELD_COMMIT + _HELD_COMMIT // len(_LOAD_STATES))


async def _backlog_then_a_load(world: _World) -> str:
    """the copy started; :data:`_HELD_CAP_BACKLOG` keys pending over ten states (ten commits of :data:`_HELD_COMMIT`, heard
    and not yet applied), past the cap and more than two passes' bound, then a load's intent naming every one of those
    states: one pass hears them all, begins the load's wait and puts the whole backlog back for the load's states. The
    load's file."""
    await world.started()
    for n, state in enumerate(_LOAD_STATES):
        # the writer's side, off the loop: a commit built and recorded is the test's, not the copy's
        await asyncio.to_thread(_backlog_written, world, functools.partial(_state_rows, state, n))
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": state} for state in _LOAD_STATES])
    delta.rows([dict(zip(_NAMES, (state, 2_000_000, 1), strict=True)) for state in _LOAD_STATES], list(_NAMES))
    file = write_delta_file(world.volume, delta, f"w{world.writes}")
    world.log.intent(_RESET, [{"state": state} for state in _LOAD_STATES], file, _LOADER)
    world.lock.commit(*(f"state:{state}" for state in _LOAD_STATES))
    await world.follower.catch_up()
    assert "file_unconfirmed" in world.follower.status().waiting_for_file[_RESET]
    assert world.follower.status().pending.get(_RESET, 0) >= _HELD_CAP_BACKLOG, "the backlog is pending behind the wait"
    assert _HELD_CAP_BACKLOG > copy_follower.HELD_WHILE_WAITING_CAP, "the backlog is past the cap"
    return file


def _backlog_written(world: _World, rows: Callable[[], list[tuple[str, int, int]]]) -> None:
    """a commit of night-sized rows (:meth:`_World.write`), built and written on the caller's thread (a test's own:
    never the loop's), the collector's walk of the records it leaves paid there and never again
    (:func:`collected_where_built`, ``frozen``): the log keeps each record a ``ChangedRow`` a key, 3.6 million tracked
    objects at this test's unscaled 1,100,000 keys (:data:`_HELD_SCALE`), and a full walk of them that ran on the loop held a pass's turn 0.310 s and
    0.351 s (``text_key_batch``, PR 1583's and PR 1596's CI, the second with the walk already paid here, unfrozen) and
    0.290 s (``_take_files_of``, an earlier run) of loop-thread CPU, the pass's own longest turn 20 ms. Frozen, a
    collection walks only what the test made since; :func:`_released` puts it back."""
    with collected_where_built(frozen=True):
        world.write(_RESET, rows())


async def _released(held: list[_World]) -> None:
    """the million-key world (its follower's state, its copy, its L3) let go on a thread, never as the test's frame
    ends on the loop, and what :func:`_backlog_written` froze put back and walked there (:func:`thawed_where_called`),
    so its cycles go with the test. Why: dropped there it was freed in one turn of the test's own task, no frame of
    ours on the stack: 0.33-1.16 s of loop-thread CPU, past the loop gate's 0.25 s (faulthandler at the stall,
    2026-12-09)."""
    await emptied_off_loop([held])
    await asyncio.to_thread(thawed_where_called)


async def _heard_while_waiting(world: _World, keys: int) -> None:
    for start in range(0, keys, _HELD_COMMIT):
        await asyncio.to_thread(_backlog_written, world, functools.partial(_heard_rows, start))
        await world.follower.catch_up()


def _state_rows(state: str, n: int) -> list[tuple[str, int, int]]:
    """one state's :data:`_HELD_COMMIT` keys of the backlog, its ``n``-th commit: built on the test's thread."""
    return [(state, geo, n) for geo in range(_HELD_COMMIT)]


def _heard_rows(start: int) -> list[tuple[str, int, int]]:
    """:data:`_HELD_COMMIT` keys heard during the load's wait, from ``start``, over the load's states: built on the test's
    thread."""
    return [(_LOAD_STATES[(start + geo) % 10], 3_000_000 + start + geo, 7) for geo in range(_HELD_COMMIT)]


async def test_the_held_cap_counts_only_keys_heard_after_a_wait_began_never_the_backlog_before_it(
    _volume: Path, _held_cap_scaled: None
) -> None:
    """Flips if a load's wait counts the backlog pending before it toward HELD_WHILE_WAITING_CAP (decision 29's
    2026-12-07 amendment): a backlog of twice the cap pending, a load naming every state it holds begins its wait, a
    pass puts the backlog back, a fifth of the cap is heard during the wait, and the load's record confirms its file.
    No cap trip, no wait for a full, no ask for one; the copy ends equal to L3 with no L3 statement. Scaled a twentieth
    (:data:`_HELD_SCALE`): a 50,000-key backlog, 5,000 heard, a cap of 25,000; at the copy's own cap it was 1,000,000,
    100,000 and 500,000. Today's state, local run 15 (2026-12-07): all 9 trips came 0-22 s into a wait with 518k-1.58M
    counted, at most 122k heard during any wait."""
    asks = _JoinAsks()
    world = _World(_volume, recreate=asks, page_size=_PRODUCTION_PAGE)
    file = await _backlog_then_a_load(world)
    heard = _HELD_COMMIT
    assert heard < copy_follower.HELD_WHILE_WAITING_CAP
    await _heard_while_waiting(world, heard)
    assert _RESET not in world.follower.status().waiting_for_full, world.follower.status().waiting_for_full
    assert _held_gauge() <= heard

    # the hub's record confirming the load's file: L3 holds the load (its states cleared, its rows written)
    def landed(l3: _L3) -> None:
        for state in _LOAD_STATES:
            l3.db.execute(f"DELETE FROM {_RESET} WHERE state = ?", [state])  # noqa: S608
        l3.put(_RESET, [(state, 2_000_000, 1) for state in _LOAD_STATES])

    await asyncio.to_thread(landed, world.l3)
    world.log.clear(_RESET, [{"state": state} for state in _LOAD_STATES], file)
    world.lock.commit(*(f"state:{state}" for state in _LOAD_STATES))
    for _ in range(20):
        await world.follower.catch_up()
        if not world.follower.status().pending.get(_RESET) and not world.follower.status().waiting_for_file:
            break
    assert _RESET not in world.follower.status().waiting_for_full
    assert not world.follower.status().waiting_for_file
    assert asks.states == [] and asks.fulls == [], "the copy asked the writer for a full"
    assert await asyncio.to_thread(world.same, _RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()
    held = [world]
    del world
    await _released(held)


async def test_keys_heard_after_a_wait_began_past_the_held_cap_still_trip_it(
    _volume: Path, _held_cap_scaled: None
) -> None:
    """Flips if the cap's memory bound gives way for what a wait adds: over the same backlog, six fifths of
    HELD_WHILE_WAITING_CAP heard after the load's wait began pass it, and the table stops holding and waits for the
    writer's full of the states it forgot, as before. Scaled a twentieth (:data:`_HELD_SCALE`): 30,000 keys heard past
    a cap of 25,000; at the copy's own cap, 600,000 past 500,000."""
    asks = _JoinAsks()
    world = _World(_volume, recreate=asks, page_size=_PRODUCTION_PAGE)
    await _backlog_then_a_load(world)
    heard = 6 * _HELD_COMMIT
    assert heard > copy_follower.HELD_WHILE_WAITING_CAP
    await _heard_while_waiting(world, heard)
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET], world.follower.status()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()
    held = [world]
    del world
    await _released(held)


async def test_a_busy_copys_pins_only_beat_is_renewed_each_interval_so_a_quiet_replicas_recovery_never_takes_its_pin(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy's beat is renewed only when a whole interval passes with no change: in the prod state of a back
    fill (a change every few seconds, a pins-only beat, ``CopyBeats(marks=False)``, which puts nothing on a change) a
    busy copy never put, so after the stale time a quieter replica's recovery removed its beat and the pin of the full
    its reload was reading, and the busy copy never ran the recovery itself. Flips too if the beat is put once a change
    rather than about once an interval, busy or quiet. Scaled: an interval of 0.2 s, a stale time of 20 changes, a
    change every 0.05 s or more.

    Judged by order, never by how many puts fit in a stretch of the clock: a loaded host stretches the clock and not
    the count (#1491: 7 of 316 runs had failed by 2026-12-13). Changes are made until the beat was renewed
    eight times, and the copy that never renews while busy runs out of changes; a beat is stale by the changes made
    since it was put; and a put is never within an interval of the put two before it, however late either ran, so ``n``
    puts take ``n - 2`` intervals or more: a beat put at twice its rate takes half that."""
    interval, pinned = 0.2, "full-00000000000000000009-00000000000000000001.json"
    # the clock beats are stamped and judged stale by: 0.05 s a change, so 1 s stale is 20 changes with no beat
    changed = 0
    nats = FakeNatsClient()

    def replica(copy_id: str | None = None) -> CopyBeats:
        return CopyBeats(
            KVLease(nats, pod_id="reports"),
            copy_id=copy_id,
            stale_seconds=1.0,
            beat_seconds=interval,
            clock=lambda: 1_800_000_000 + 0.05 * changed,
            marks=False,
        )

    beats, quiet, reader = replica("copy-a"), replica("copy-b"), replica()
    puts: list[float] = []
    recovered = 0
    lease = KVLease(nats, pod_id="reports")
    bucket = await lease.bucket()
    own = lease.stored_key("delta-copies.copy-a")
    put, recover = bucket.put, beats.recover_pass

    async def counted_put(*, key: str, value: bytes, **kwargs: Any) -> Any:
        if key == own:
            puts.append(time.monotonic())
        return await put(key=key, value=value, **kwargs)

    async def counted_recover() -> tuple[str, ...]:
        nonlocal recovered
        recovered += 1
        return await recover()

    async def started() -> bool:
        return not any(beat.starting for beat in (await reader.positions()).beats)

    monkeypatch.setattr(bucket, "put", counted_put)
    monkeypatch.setattr(beats, "recover_pass", counted_recover)
    world = _World(_volume, beats=beats)
    await world.started()
    run = asyncio.create_task(world.follower.run())
    try:
        async with asyncio.timeout(60):
            # the beat a start's end puts is no renewal: waited for, so every put counted below is one
            while not await started():
                await asyncio.sleep(0.01)
        await quiet.register()
        await beats.pin_full(pinned)
        puts.clear()
        recovered = 0
        # the changes that renew eight times take 1.6 s and so 32 changes; 400 take 20 s, a hundred intervals
        while len(puts) < 8 and changed < 400:
            changed += 1
            world.write(_OTHER, [("VA", changed % 4, changed)])
            world.follower.poke()
            await asyncio.sleep(0.05)
            if changed % 4 == 0:
                # the other replica, idle: its beat renewed and the recovery run each interval
                await quiet.beat({}, renew=True)
                assert await quiet.recover_pass() == (), "a quiet replica's recovery took a busy copy's beat"
                assert (await reader.positions()).pinned_fulls() == (pinned,), (
                    "a quiet replica's recovery took the pin of the full a busy copy's reload reads"
                )
        assert len(puts) >= 8, f"{len(puts)} renewals in {changed} changes: a busy copy never renews its beat"
        assert recovered >= 7, "the busy copy never ran the recovery"
        busy = len(puts)
        async with asyncio.timeout(60):
            # no change from here on: the interval alone renews it
            while len(puts) < busy + 4:
                await asyncio.sleep(0.01)
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    # a renewal is due an interval after the last one fell due, which was after the put before that: so each put is an
    # interval or more past the one two before it. One a change would be 0.1 s past it.
    # Over the whole run: the last put is due (n - 1) intervals after the first fell due, and the first was put
    # before the second fell due. A late put only lengthens it, so a stalled host cannot fail it; twice the rate gives
    # about 1.1 s of the 2 s
    gaps = [later - earlier for earlier, later in zip(puts, puts[2:], strict=False)]
    assert min(gaps) >= interval - 0.001, (
        f"the beat is put more than once an interval: {min(gaps):.3f} s for three puts"
    )
    assert puts[-1] - puts[0] >= (len(puts) - 2) * interval - 0.001, (
        f"the beat is put faster than once an interval: {len(puts)} puts in {puts[-1] - puts[0]:.2f} s"
    )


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
        body = json.loads(await asyncio.to_thread(block.read_bytes))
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
    the typed ``file_missing``, nothing applied, the wait for the writer's recovered full, its ``lost_log`` reload
    counted once when that full lands (2026-12-09, the owner's ruling: v0.96.6 counts at landing), never while it
    waits."""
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
    assert _counted(before) == {}, "counted while it waits"
    # the writer's recovered full lands: only now is the lost_log reload counted
    publish_full_manifest(
        _volume,
        term=2,
        tables={
            _RESET: _entry(_volume, _RESET, world.l3.held(_RESET), tokens[-1]),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await world.reloaded(_RESET)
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


# --- lost stages: only the tables whose stage is gone are read again (2026-12-03) ----------------------------


def _stage_names(table: str) -> tuple[str, str]:
    return f"{STAGE_PREFIX}{table}__keys", f"{STAGE_PREFIX}{table}__rows"


async def test_a_lost_stage_forgets_only_its_table_and_every_other_table_keeps_its_stage(_volume: Path) -> None:
    """Flips if a stage the backend no longer holds forgets every table's stage: the tables whose stages it still holds
    are read again too (2026-12-03: every table's kept stage dropped, up to 1,000,000 rows a table)."""
    world = _World(_volume, shared=True)
    await world.started()
    world.write(_PLAIN, [("VA", 0, 91)])
    world.write(_OTHER, [("VA", 1, 92)])
    copy = world.backend
    real = copy.apply_staged
    calls = {"n": 0}

    async def losing(changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            # plain's stages gone from the backend before the apply: its change is read again, tallies' is not
            copy.drop_stage(*_stage_names(_PLAIN))
        return int(await real(changes, mark=mark))

    copy.apply_staged = losing
    with pytest.raises(LookupError):
        await world.follower.catch_up()
    assert world.follower.status().pending == {_PLAIN: 1}
    assert set(_stage_names(_OTHER)) <= set(copy.staged_stages())
    world.l3.statements = dict.fromkeys(world.l3.statements, 0)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_PLAIN] == 1  # its one key, by key


async def test_a_staged_file_gone_before_the_apply_forgets_only_its_table(_volume: Path) -> None:
    """Flips if a delta file staged by name that left the volume before the apply forgets every table's stage: a
    table whose stage names no such file is read again too (2026-12-03)."""
    world = _World(_volume, shared=True)
    await world.started()
    world.write(_PLAIN, [("VA", 0, 91)])
    world.write(_OTHER, [("VA", 1, 92)])
    copy = world.backend
    real = copy.apply_staged
    calls = {"n": 0}
    # tallies' one delta file: the record of its write names it
    (file,) = [change.delta_file for (table, _), change in world.log.records.items() if table == _OTHER]
    assert file is not None

    async def swept(changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            # tallies' file, staged by name, swept off the volume before the apply worker reads it
            (_volume / file).unlink()
        return int(await real(changes, mark=mark))

    copy.apply_staged = swept
    with pytest.raises(LookupError, match="left the volume"):
        await world.follower.catch_up()
    pending = world.follower.status().pending
    assert _OTHER in pending  # its change is read again
    assert _PLAIN not in pending  # its stage is kept
    assert set(_stage_names(_PLAIN)) <= set(copy.staged_stages())


async def test_a_staged_file_the_volume_cannot_look_up_keeps_every_stage_and_fails_the_pass(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy whose apply met a missing file takes a staged file for gone when the volume fails its lookup
    (EIO: an outage, not an answer), forgetting that table's stage to read its change again: only a lookup answering
    "no such file" is gone. Here the apply answers its file missing while the volume answers EIO for it, still there:
    the pass fails (the copy's doubling wait follows, run), every stage is kept, nothing is read again, and once the
    volume heals the next pass applies the stages it kept."""
    world = _World(_volume, shared=True)
    await world.started()
    world.write(_PLAIN, [("VA", 0, 91)])
    world.write(_OTHER, [("VA", 1, 92)])
    copy = world.backend
    real = copy.apply_staged
    calls = {"n": 0}
    (file,) = [change.delta_file for (table, _), change in world.log.records.items() if table == _OTHER]
    assert file is not None
    unreachable = str(_volume / file)

    async def missing(changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            # the apply worker met tallies' file missing (the volume flickered): the file is still there
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", unreachable)
        return int(await real(changes, mark=mark))

    real_stat = os.stat

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fspath(path) == unreachable:
            raise OSError(errno.EIO, "Input/output error", unreachable)
        return real_stat(path, *args, **kwargs)

    copy.apply_staged = missing
    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", stat)
        with pytest.raises(OSError) as raised:
            await world.follower.catch_up()
    assert raised.value.errno == errno.EIO, f"the pass did not fail on the volume's error: {raised.value!r}"
    assert world.follower.status().pending == {}, "a stage was forgotten and its change put back to be read again"
    assert set(_stage_names(_OTHER)) | set(_stage_names(_PLAIN)) <= set(copy.staged_stages())
    statements = dict(world.l3.statements)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements == statements, "the healed pass read a change again"


# --- 0.96.6's rolling upgrade: a copy of 0.96.6 beside a 0.96.5 writer ------------------------------------------------

#: the outcome a hub records for a load stopped in its first file's first transaction: nothing of it landed
_LANDED_NOTHING: dict[str, int | None] = {
    "rows_committed": 0,
    "whole_files": 0,
    "stopped_file": 0,
    "stopped_file_rows": 0,
    "rows_in_doubt": 0,
    "not_started_from": 1,
}


class _OldWriter:
    """a 0.96.5 writer that restarted (or took the lease) while a hub load ran: its start's walk read the load's intent
    record as the file's newest and left the file waiting to be confirmed (``DeltaFolds._unconfirmed``), which only a
    copy's ask ends (its confirm from L3 by key tells its fold, ``DeltaFolds.confirmed``); 0.96.5 knows nothing of a
    record's outcome. While :attr:`unconfirmed` holds the file, every full lists it open and the states it reaches are
    never marked current. Every ask kept. ``answer``: ``"recreated"`` confirms it; ``"lost"`` never answers (the ask
    lost on its way); ``"failed"`` raises, as a request the writer refused."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.unconfirmed: frozenset[str] = frozenset()
        self.asks: list[tuple[str, str, str]] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        self.asks.append((table, file, epoch))
        if self.answer == "lost":
            await asyncio.Event().wait()
        if self.answer == "failed":
            raise RuntimeError("the writer refused the request")
        self.unconfirmed = self.unconfirmed - {file}
        return "recreated"


def _stopped_landing_nothing(world: _World, state: str, rows: list[tuple[str, int, int]]) -> tuple[str, str]:
    """a hub load of ``state`` that stopped with nothing landed: its file saved (every row it sent), then the hub's
    record of the stop naming the file unconfirmed beside an outcome saying nothing landed; L3 unchanged. The load's
    intent record came before the copy's position (the writer's walk read it; the copy never waited on it). The file
    and the stop's epoch."""
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.clears([{"state": state}])
    delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
    file = write_delta_file(world.volume, delta, f"w{world.writes}")
    world.log.count[_RESET] += 1
    token = f"{world.log.incarnation[_RESET]}:{world.log.count[_RESET]}"
    world.log.records[(_RESET, token)] = EpochChange(
        table=_RESET,
        token=token,
        whole_table=True,
        prefixes=[{"state": state}],
        delta_file=file,
        delta_file_unconfirmed=True,
        unconfirmed_outcome=dict(_LANDED_NOTHING),
    )
    world.lock.commit(f"state:{state}")
    return file, token


@pytest.mark.parametrize("answer", ["recreated", "lost", "failed"])
@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
async def test_a_copy_sends_an_old_writer_one_ask_for_a_load_that_landed_nothing_and_waits_on_nothing(
    _volume: Path, shared: bool, answer: str
) -> None:
    """Flips if a copy of 0.96.6 never asks the writer for a stopped load whose record says nothing landed (a 0.96.5
    writer restarted mid-load then holds the file waiting to be confirmed for ever: every full lists it open, the table
    is never quiet-folded, and a copy past its held cap asking for its states never gets their full), asks more than
    once, or holds, stages or waits for anything of it. The copy applies the record as no change at once and sends one
    ask through its one ask path; the answer, a failure, or no answer at all changes nothing in the copy."""
    writer = _OldWriter(answer)
    world = _World(_volume, recreate=writer, shared=shared)
    await world.started()
    held = world.copy(_RESET)
    file, stopped = _stopped_landing_nothing(world, "VA", [("VA", 300, 3), ("VA", 301, 4)])
    writer.unconfirmed = frozenset({file})  # its start's walk, at the intent record

    assert await world.follower.catch_up(), "current at once: nothing of the load landed"
    for _ in range(500):
        if writer.asks:
            break
        await asyncio.sleep(0.01)
    for _ in range(10):  # a few of the copy's file polls: no second ask, no retry
        await asyncio.sleep(0.01)
    assert await world.follower.catch_up()

    assert writer.asks == [(_RESET, file, stopped)], "one ask, at the stop's epoch"
    assert writer.unconfirmed == (frozenset() if answer == "recreated" else frozenset({file}))
    status = world.follower.status()
    assert not status.waiting_for_file and _RESET not in status.waiting_for_full, "nothing waited for"
    assert world.copy(_RESET) == held and world.same(), "nothing of the load applied"
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


# --- a wait joined into another keeps every policy either had -------------------------------------------------------


class _JoinAsks:
    """the writer's side as a copy asks it: a file answered ``answer`` (``pending``, its loader alive, until a test
    says otherwise), and each ask for some states of a table's full or for its recovery recorded."""

    def __init__(self) -> None:
        self.answer = "pending"
        self.states: list[tuple[str, frozenset[str], str]] = []
        self.fulls: list[str] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        return self.answer

    async def full_of_states(self, table: str, states: frozenset[str], at: str) -> str:
        self.states.append((table, states, at))
        return "recovering"

    async def full(self, table: str) -> str:
        self.fulls.append(table)
        return "recovering"


async def _past_cap(world: _World) -> str:
    """the copy started; a load's intent on VA holds VA's changes, four VA writes cross the held cap (3): the table
    waits past its cap. The newest generation heard, its bar."""
    await world.started()
    _intent(world, _RESET, "VA", [("VA", 50, 5)])
    await world.follower.catch_up()
    for geo in range(1, 5):
        world.write(_RESET, [("VA", geo, 900 + geo)])
        await world.follower.catch_up()
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET], world.follower.status()
    return f"inc:{world.log.count[_RESET]}"


async def _past_whole_notes(world: _World, asks: _JoinAsks) -> str:
    """the copy started; a load's intent on VA waits for its file (its loader alive: ``pending``); then the change
    notes name a whole-table write the copy cannot walk past: the table waits past the whole note, the file wait
    standing. The generation read then, its bar."""
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    _intent(world, _RESET, "VA", [("VA", 50, 5)])
    await world.follower.catch_up()
    assert _RESET in world.follower.status().waiting_for_file, world.follower.status()
    world.registry.set_noted_keys_reader(_WholeNotes())
    behind_at = _unnamed(world, _RESET, [("VA", 2, 222)])
    await world.follower.catch_up()
    assert "notes_whole" in world.follower.status().waiting_for_full[_RESET], world.follower.status()
    assert asks.answer == "pending"
    return behind_at


async def _joined(world: _World, asks: _JoinAsks, standing: str, joining: str) -> str:
    """the table waits for ``standing`` (``held_past_cap`` or ``notes_whole``), then ``joining`` (``file_covered``:
    the writer answers a file the table waits for covered; ``partition_refused``: an older writer's VA load record
    naming no file) joins its wait. The standing wait's bar."""
    bar = await (_past_cap(world) if standing == "held_past_cap" else _past_whole_notes(world, asks))
    if joining == "file_covered":
        if standing == "held_past_cap":
            # the cap ended the table's file waits: a commit too big to list whose file is gone, heard while it waits
            _too_big(world, _RESET, [("VA", 5, 555)], [], ["state:VA", EVERY_STATE_NAMED])
        asks.answer = "covered"
    else:
        world.l3.put(_RESET, [("VA", 0, 700), ("VA", 7, 707)])
        world.log.unfiled(_RESET, [{"state": "VA"}])
        world.lock.commit("state:VA")
    await world.follower.catch_up()
    for _ in range(500):
        if joining in world.follower.status().waiting_for_full.get(_RESET, ""):
            break
        await asyncio.sleep(0.01)
    assert joining in world.follower.status().waiting_for_full[_RESET], world.follower.status()
    return bar


async def _asked_at_every_look(asks: _JoinAsks, states: frozenset[str], bar: str) -> None:
    """the writer is asked for the full of ``states`` again and again while the table waits, at one bar: the standing
    wait's ``bar``, or a later one of its log the joining wait raised it to (never lowered)."""
    asks.states.clear()
    for _ in range(500):
        if len(asks.states) >= 3:
            break
        await asyncio.sleep(0.01)
    assert len(asks.states) >= 3, f"the joined wait stopped asking the writer for its states: {asks.states}"
    assert len(set(asks.states)) == 1, asks.states
    table, asked, at = asks.states[0]
    held, raised = split_generation_token(bar), split_generation_token(at)
    assert (table, asked) == (_RESET, states), asks.states
    assert held is not None and raised is not None and raised[0] == held[0] and raised[1] >= held[1], (bar, at)


_JOININGS = [
    (standing, joining)
    for standing in ("held_past_cap", "notes_whole")
    for joining in ("file_covered", "partition_refused")
]


@pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])
@pytest.mark.parametrize(("standing", "joining"), _JOININGS, ids=["-".join(pair) for pair in _JOININGS])
async def test_a_wait_joined_by_a_covered_file_or_a_refused_partition_still_asks_for_its_states_and_reloads(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool, standing: str, joining: str
) -> None:
    """Flips if a covered file's or a refused partition's wait joining a wait past the held cap or past a whole-table
    note stops asking the writer to fold the states at the standing wait's bar (2026-12-03: the joined
    wait took the newest why, and the ask branched on it; the full at the bar may then never come: cobalt prod
    2026-12-01, every scope held, every report empty for over ten minutes), asks for a recovery neither needs, or
    loses the whole note's reload of only the parts the full moved. Once the writer's full at the bar is published
    the copy reloads from it and ends equal to L3, nothing read from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _JoinAsks()
    world = _World(_volume, recreate=asks, shared=shared)
    read = _parts_read(monkeypatch, world)
    bar = await _joined(world, asks, standing, joining)

    await _asked_at_every_look(
        asks, frozenset({"state:VA"}) if standing == "held_past_cap" else frozenset({EVERY_STATE}), bar
    )
    assert asks.fulls == [], "neither wait asks the writer to recover the table"

    # a VA write after the join: a refused partition's wait takes a full past the newest generation heard when it was
    # refused (its record names no file, and the copy cannot tell its epoch from a later one), as alone
    world.write(_RESET, [("VA", 9, 909)])
    await world.follower.catch_up()
    # the writer's fold past every change: VA folded again, IL's part carried as it was
    read.clear()
    await _recovered(world, f"inc:{world.log.count[_RESET]}", ("state:VA",))
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert read == ["state:VA"], "only the part the full moved is read off the volume"
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


@pytest.mark.parametrize(("standing", "joining"), _JOININGS, ids=["-".join(pair) for pair in _JOININGS])
async def test_a_joined_wait_whose_log_is_then_lost_reloads_from_the_recovered_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, standing: str, joining: str
) -> None:
    """Flips if a joined wait (a covered file's or a refused partition's into a wait past the held cap or a
    whole-table note) stands once the table's epoch log is lost: the writer's recovery publishes the table under the
    new log only, never at the joined wait's bar, so it would wait until a restart. The lost log's wait replaces it,
    asks the writer once to recover the table, and the recovered full is reloaded; the copy follows the new log, equal
    to L3, nothing read from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _JoinAsks()
    world = _World(_volume, recreate=asks)
    await _joined(world, asks, standing, joining)

    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    for _ in range(500):
        if asks.fulls:
            break
        await asyncio.sleep(0.01)
    assert asks.fulls == [_RESET], "the lost log's wait asks the writer once to recover the table"
    await _recovered(world, recovered_at, ("state:VA", "state:IL"))
    await world.reloaded(_RESET)
    world.write(_RESET, [("IL", 3, 333)])
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def _standing(world: _World, asks: _JoinAsks, why: str) -> None:
    """the copy started, and ``results`` waits for the writer's full for ``why``, its bar under the log read now."""
    if why == "held_past_cap":
        await _past_cap(world)
        return
    await world.started()
    if why == "reset":
        world.l3.reset(_RESET, [("VA", 0, 1), ("IL", 0, 2)])
        world.log.reset(_RESET)
        world.lock.commit("state:VA", "state:IL")
    elif why == "schema_change":
        world.l3.reset(_RESET, [("VA", 0, 1), ("IL", 0, 2)])
        world.follower.schema_changed(_RESET, world.log.commit(_RESET, [("VA", 0)]))
    elif why in ("file_lost", "file_covered"):
        asks.answer = "covered" if why == "file_covered" else "recovering"
        _too_big(world, _RESET, [("VA", 5, 555)], [], ["state:VA", EVERY_STATE_NAMED])
    else:
        world.l3.put(_RESET, [("VA", 0, 700)])
        world.log.unfiled(_RESET, [{"state": "VA"}])
        world.lock.commit("state:VA")
    await world.follower.catch_up()
    for _ in range(500):
        if why in world.follower.status().waiting_for_full.get(_RESET, ""):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{_RESET} does not wait for {why}: {world.follower.status()}")


_STANDING = ["reset", "schema_change", "file_lost", "file_covered", "partition_refused", "held_past_cap"]


@pytest.mark.parametrize("why", _STANDING)
async def test_a_wait_standing_when_the_log_is_lost_is_replaced_by_the_wait_for_the_recovered_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Flips if a wait for the writer's full (a reset's, a schema change's, a lost or covered file's, a refused
    partition's, one past the held cap) stands once the table's epoch log is lost: it needs a full under the lost log,
    and the writer's recovery publishes the table under the new log only, so it waited until a restart (only a wait
    past a whole-table note was replaced before). The lost log's wait replaces it, asks the writer once to recover the
    table, and the recovered full is reloaded; the copy follows the new log, equal to L3, nothing read from L3."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _JoinAsks()
    world = _World(_volume, recreate=asks)
    await _standing(world, asks, why)

    recovered_at = world.log.lose(_RESET, "new")
    await world.follower.catch_up()
    for _ in range(500):
        if asks.fulls:
            break
        await asyncio.sleep(0.01)
    assert asks.fulls == [_RESET], f"the lost log's wait never replaced the {why} wait"
    await _recovered(world, recovered_at, ("state:VA", "state:IL"))
    await world.reloaded(_RESET)
    world.write(_RESET, [("IL", 3, 333)])
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


# -- a reload of many states, a group at a time -------------------------------------------------------------------


def _states_of(count: int) -> list[str]:
    """``count`` states' names (``S00``, ``S01``, ...), as LSF tables hold 51."""
    return [f"S{at:02d}" for at in range(count)]


def _arrow_rows(sizes: dict[str, int], votes: int) -> Any:
    """``sizes[state]`` rows of each state (geo_id 0.., every vote ``votes``), one Arrow table, built a state a time."""
    states = sorted(sizes)
    return pa.table(
        {
            "state": pa.array([state for state in states for _ in range(sizes[state])], pa.string()),
            "geo_id": pa.concat_arrays([pa.array(range(sizes[state]), pa.int64()) for state in states]),
            "votes": pa.array([votes] * sum(sizes.values()), pa.int64()),
        }
    )


def _state_parts(world: _World, sizes: dict[str, int], votes: int, version: str) -> FullTable:
    """the reset table's entry in a full: a part a state, its rows as :func:`_arrow_rows` builds them."""
    parts = tuple(
        write_full_part(world.volume, _RESET, f"state:{state}", _arrow_rows({state: rows}, votes), version)
        for state, rows in sorted(sizes.items())
    )
    return FullTable(version=version, parts=parts)


def _l3_holds(world: _World, rows: Any) -> None:
    """L3's reset table replaced by ``rows`` (each key once), one statement over Arrow."""
    world.l3.db.execute(f"DELETE FROM {_RESET}")  # noqa: S608
    world.l3.db.register("_held", rows)
    try:
        world.l3.db.execute(f"INSERT INTO {_RESET} SELECT state, geo_id, votes FROM _held")  # noqa: S608
    finally:
        world.l3.db.unregister("_held")


async def _started_with_states(world: _World, sizes: dict[str, int]) -> None:
    """L3 and the writer's first full at inc:1: the reset table holds ``sizes`` rows a state, the others a few; the
    copy starts from the full."""
    small = [("VA", i, 10 + i) for i in range(4)]
    for name in (_OTHER, _PLAIN):
        world.l3.put(name, small)
    world.lock.epochs.update({f"state:{state}": 1 for state in sizes})

    def held_and_published() -> None:
        # off the loop: the rows and parts written are the test's setup, not the copy's work
        _l3_holds(world, _arrow_rows(sizes, 1))
        publish_full_manifest(
            world.volume,
            term=1,
            tables={
                _RESET: _state_parts(world, sizes, 1, "inc:1"),
                _OTHER: _entry(world.volume, _OTHER, small, "inc:1"),
            },
        )

    await asyncio.to_thread(held_and_published)
    await world.follower.start()
    assert await world.follower.catch_up()
    assert await asyncio.to_thread(world.same)
    world.l3.statements = dict.fromkeys(world.l3.statements, 0)


def _l3_holds_built(world: _World, sizes: dict[str, int], votes: int) -> None:
    """L3 holds :func:`_arrow_rows` of ``sizes`` and ``votes``, the rows built here (on the caller's thread)."""
    _l3_holds(world, _arrow_rows(sizes, votes))


async def _load_covered(world: _World, sizes: dict[str, int], votes: int) -> str:
    """a load of every state in ``sizes`` (its record's prefixes name each; ``sizes`` its new rows a state), its
    delta file gone because the writer's next full covers it, and that full published (written off the loop); the
    load's epoch."""
    # the rows built on the thread too: built here, as the call's argument, they held one turn 0.318 s of loop-thread
    # CPU in the pool (2026-12-15, limit 0.300 s there), the test's own setup
    await asyncio.to_thread(_l3_holds_built, world, sizes, votes)
    world.log.count[_RESET] += 1
    token = f"{world.log.incarnation[_RESET]}:{world.log.count[_RESET]}"
    world.log.records[(_RESET, token)] = EpochChange(
        table=_RESET,
        token=token,
        whole_table=True,
        prefixes=[{"state": state} for state in sorted(sizes)],
        delta_file=f"{_RESET}/gone-load.arrow",
    )
    world.lock.commit(*(f"state:{state}" for state in sizes))
    small = [("VA", i, 10 + i) for i in range(4)]
    other = f"inc:{world.log.count[_OTHER]}"
    await asyncio.to_thread(
        lambda: publish_full_manifest(
            world.volume,
            term=2,
            tables={
                _RESET: _state_parts(world, sizes, votes, token),
                _OTHER: _entry(world.volume, _OTHER, small, other),
            },
        )
    )
    return token


def _staged_groups(monkeypatch: pytest.MonkeyPatch) -> list[tuple[frozenset[str], int]]:
    """each reload of some states staged off the volume, in order: its states and the rows staged."""
    staged: list[tuple[frozenset[str], int]] = []
    real = VolumeFulls.stage

    async def staging(self: VolumeFulls, *args: Any, **kwargs: Any) -> Any:
        found = await real(self, *args, **kwargs)
        states = kwargs.get("states")
        if states is not None and isinstance(found, volume_fulls.StagedFull):
            staged.append((frozenset(states), int(found.rows)))
        return found

    monkeypatch.setattr(VolumeFulls, "stage", staging)
    return staged


def _counts_by_state(world: _World) -> dict[str, int]:
    """the copy's rows of the reset table, counted a state, as a reader sees them now (one query)."""
    with world.backend.read_snapshot() as cursor:
        return dict(cursor.execute(f"SELECT state, count(*) FROM {_RESET} GROUP BY state").fetchall())  # noqa: S608


async def _reloaded_within(world: _World, seconds: float) -> None:
    ends = time.monotonic() + seconds
    while _RESET in world.follower.status().waiting_for_full or _RESET in world.follower.status().waiting_for_file:
        assert time.monotonic() < ends, f"never reloaded: {world.follower.status().waiting_for_full}"
        await asyncio.sleep(0.01)


async def test_a_reload_of_51_states_stages_and_applies_them_in_groups_bounded_by_rows_and_never_leaves_one_missing(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy reloading many states from the full stages them as one change past ``START_SEGMENT_ROWS``
    (2026-12-05, run 3: 51 states, 5,706,290 rows in one change; its apply worker passed 5.0 GiB and died), reloads a
    state twice, or lets a reader see a state missing between groups: each state is staged on its own (a stage a
    state, order 5 of the label fix: each lands alone), at most the bound, every state is reloaded once, each reader's
    view holds every state with all of its old rows or all of its new ones, and the copy ends equal to L3 with no L3
    read. The states land in the passes that find them quiet, every state of a group in one version (before order 5
    each group was swapped in alone, a version each)."""
    monkeypatch.setattr(copy_follower, "START_SEGMENT_ROWS", 10)
    states = _states_of(51)
    old = {state: 2 for state in states} | {"S50": 30}
    new = {state: 3 for state in states} | {"S50": 31}
    world = _World(_volume, recreate=_covered)
    await _started_with_states(world, old)
    staged = _staged_groups(monkeypatch)
    seen: list[dict[str, int]] = []
    real_apply = world.backend.apply_staged

    def apply(changes: Any, **kwargs: Any) -> int:
        rows = int(real_apply(changes, **kwargs))
        if any(change.rows is not None and is_reload_stage(change.rows) for change in changes):
            seen.append(_counts_by_state(world))
        return rows

    monkeypatch.setattr(world.backend, "apply_staged", apply)
    await _load_covered(world, new, 7)
    await world.follower.catch_up()

    await _reloaded_within(world, 30)
    assert await world.follower.catch_up()

    assert len(staged) == len(states), "the states were not staged a state at a time"
    for group, rows in staged:
        assert rows <= 10 or group == {"state:S50"}, f"a stage past the bound: {sorted(group)} ({rows} rows)"
    assert sorted(state for group, _ in staged for state in group) == [f"state:{state}" for state in states]
    assert seen, "no pass landed the states"
    for view in seen:
        assert sorted(view) == states, "a state went missing between groups"
        assert all(view[state] in (old[state], new[state]) for state in states), "a state was served part reloaded"
    assert seen[-1] == new
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_reload_whose_second_group_fails_keeps_waiting_and_resumes_with_only_the_states_left(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a group's failed stage ends the wait, changes the copy, or makes the next look reload a state an
    earlier group already took: the first group (three states of three rows, under the bound of ten) is staged and
    judged, the wait stands narrowed to the states left (the status says so), every state keeps the rows the copy held
    (the first group's land only once the wait ends: order 5 of the label fix; before it they were swapped in alone),
    and the next look reloads only the states left, each once, ending equal to L3."""
    monkeypatch.setattr(copy_follower, "START_SEGMENT_ROWS", 10)
    states = _states_of(51)
    old = {state: 2 for state in states}
    new = {state: 3 for state in states}
    # the next look waits the first of the shared retry waits (1 s) past the failure: the copy is seen as it left it
    world = _World(_volume, recreate=_covered)
    await _started_with_states(world, old)
    staged = _staged_groups(monkeypatch)
    failed: list[dict[str, int]] = []
    recording = VolumeFulls.stage

    async def stage(self: VolumeFulls, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("states") is not None and len(staged) == 3 and not failed:
            # the first state of the second group
            failed.append(_counts_by_state(world))
            raise RuntimeError("the second group's stage failed")
        return await recording(self, *args, **kwargs)

    monkeypatch.setattr(VolumeFulls, "stage", stage)
    await _load_covered(world, new, 7)
    await world.follower.catch_up()
    for _ in range(1000):
        if failed:
            break
        await asyncio.sleep(0.01)
    assert failed, "the second group was never staged"
    first = frozenset(state for group, _ in staged[:3] for state in group)
    status = world.follower.status()
    assert _RESET in status.waiting_for_full, "a failed group ended the wait"
    assert set(status.full_reach[_RESET]) == {f"state:{state}" for state in states} - first
    assert _counts_by_state(world) == failed[0] == old, "a state changed while the table still waits"

    await _reloaded_within(world, 30)
    assert await world.follower.catch_up()

    later = [group for group, _ in staged[3:]]
    assert all(not group & first for group in later), "a state the first group took was reloaded again"
    assert sorted(state for group in (first, *later) for state in group) == [f"state:{state}" for state in states]
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_reset_heard_while_a_reload_groups_swap_drains_stops_the_groups_and_keeps_waiting_for_its_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reload in groups takes the wait standing after a group's stand as the next group's wait: a reset heard
    while the first group stands is drained by that stand and replaces the wait, so the next group, staged from the full
    before the reset, passed the stand's check against the reset's own wait and ended it. The copy then served that
    full with nothing waiting for the reset's. Now the groups stop at a wait they did not set: no later group is staged,
    the first group's landing is let go (never landed), the table waits for a full at or past the reset, and reloads
    from that one, equal to L3. (Before order 5 of the label fix the reset was heard while the first group swapped.)"""
    monkeypatch.setattr(copy_follower, "START_SEGMENT_ROWS", 10)
    states = _states_of(51)
    world = _World(_volume, recreate=_covered)
    await _started_with_states(world, {state: 2 for state in states})
    staged = _staged_groups(monkeypatch)
    told: list[str] = []
    real_fold = world.follower.fold_onto_staged_full

    def fold(table: str, stage: str | None, *, scope: str | None = None) -> None:
        real_fold(table, stage, scope=scope)
        if not told and stage is not None:
            # heard while the first group stands (on the loop, as the stand is): the stand's own drain takes it
            told.append(_reset_now(world, _AFTER_RESET))

    monkeypatch.setattr(world.follower, "fold_onto_staged_full", fold)
    await _load_covered(world, {state: 3 for state in states}, 7)
    await world.follower.catch_up()
    for _ in range(500):
        if told:
            break
        await asyncio.sleep(0.01)
    assert told, "the first group never stood"
    await asyncio.sleep(0.3)  # the old loop staged every later group in this time
    assert len(staged) == 3, f"{len(staged) - 3} later state(s) were staged from the full before the reset"
    assert _RESET in world.follower.status().waiting_for_full, "the reset's wait ended with no full past it"

    publish_full_manifest(
        _volume,
        term=3,
        tables={
            _RESET: _entry(_volume, _RESET, _AFTER_RESET, told[0]),
            _OTHER: _entry(_volume, _OTHER, world.l3.held(_OTHER), f"inc:{world.log.count[_OTHER]}"),
        },
    )
    await _reloaded_within(world, 30)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_reload_of_51_states_at_real_size_stages_no_change_past_the_start_segment_bound(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reload of many states at real size stages more rows in one change than a start stages a step
    (``START_SEGMENT_ROWS``, 250,000): the size that killed the apply worker (2026-12-05, run 3: 5,706,290 rows in
    one change, 5.0 GiB private, ``ApplyWorkerDied``; 0.85 M rows had peaked at 1.8 GB, 1.5 M at 3.35 GB). Here 51
    states of 12,000 rows each (612,000 rows), the bound left as it ships: every change stays within it, and the copy
    ends equal to L3."""
    states = _states_of(51)
    sizes = {state: 12_000 for state in states}
    world = _World(_volume, recreate=_covered)
    await _started_with_states(world, sizes)
    staged = _staged_groups(monkeypatch)
    await _load_covered(world, sizes, 7)
    await world.follower.catch_up()

    await _reloaded_within(world, 90)
    assert await world.follower.catch_up()

    assert staged, "nothing was reloaded"
    largest = max(rows for _, rows in staged)
    assert largest <= copy_follower.START_SEGMENT_ROWS, f"one change staged {largest} rows"
    assert sum(rows for _, rows in staged) == sum(sizes.values())
    assert await asyncio.to_thread(world.same, _RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


# --- a restored change log's record: no pod pages its bracket -------------------------------------------------------
#
# After NATS loses the change log, the keeper puts it back with ONE keys-unknown record a table changed, marked
# ``restored``, its bracket everything written since the restore's floor. A copy carried over to the restored log walks
# it from its mark. Paged, the bracket was bracket-sized L3 work on every pod (each key read again with no epoch); a copy
# of a table that opts in to delta files now takes the writer's full at or past the record instead.

#: changed keys the restored record's bracket names, were it paged: a night's worth for one table
_BRACKET_KEYS = 100_000


class _Bracket:
    """the change notes a restored record's bracket names, were a follower to page them: ``_BRACKET_KEYS`` changed keys
    a page of ``limit`` at a time; counts each page asked for."""

    def __init__(self) -> None:
        self.pages = 0

    async def noted_keys(
        self,
        table: str,
        *,
        noted_between: tuple[datetime, datetime],
        cursor: NotedKeysCursor | None,
        limit: int,
        max_bytes: int,
    ) -> NotedKeysPage | str:
        self.pages += 1
        start = 0 if cursor is None or cursor.after is None else int(cursor.after)
        stop = min(start + limit, _BRACKET_KEYS)
        return NotedKeysPage(
            keys=tuple(("VA", str(n)) for n in range(start, stop)),
            whole_table=False,
            next=NotedKeysCursor(slot=0, after=str(stop)) if stop < _BRACKET_KEYS else None,
        )


def _restored(world: _World, table: str, rows: list[tuple[str, int, int]], *, restored: bool = True) -> str:
    """the restored log's record of ``table`` as a carried-over copy walks it: L3 changed, the record keys unknown with
    the restore's bracket, no file, no scopes, marked restored (unmarked: a lost write's record of the same form); its
    epoch."""
    world.l3.put(table, rows)
    world.log.count[table] += 1
    token = f"{world.log.incarnation[table]}:{world.log.count[table]}"
    now = datetime.now(UTC)
    world.log.records[(table, token)] = EpochChange(
        table=table, token=token, keys_unknown=True, noted_between=(now - timedelta(hours=1), now), restored=restored
    )
    world.lock.commit(*{f"state:{row[0]}" for row in rows})
    return token


async def _refused_full_at(world: _World, table: str, held_at: str) -> str:
    """what the status says once the copy's look refused a full holding ``table`` at ``held_at``: the look runs on its
    own poll, so the status is read until it names that full."""
    for _ in range(500):
        said = world.follower.status().waiting_for_full.get(table, "")
        if f"holds the table at {held_at}," in said:
            return said
        await asyncio.sleep(0.01)
    raise AssertionError(f"{table}: no look refused a full at {held_at}: {world.follower.status().waiting_for_full}")


def _no_epoch_keys(table: str) -> float:
    return (
        REGISTRY.get_sample_value("copy_follower_delta_file_fallback_keys_total", {"table": table, "why": "no_epoch"})
        or 0.0
    )


async def test_a_copy_hearing_a_restored_record_reads_nothing_from_l3_and_reloads_from_the_full_at_or_past_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy of an opted-in table, carried over to a restored change log, pages the restored record's bracket
    (100,000 changed keys, each read again from L3 with no epoch), stops serving the rows it holds, holds the other
    tables back, takes a full past its mark but before the record (whose version, adopted, walks into the record again),
    asks the writer more than once, or loops on the record once reloaded. It must keep serving, ask the writer once,
    reload from the full at the record, and follow the log from there: equal to L3, 0 rows read from L3, 0 index
    pages."""
    asks = _FullAsks()
    world = _World(_volume, recreate=asks)
    read = _parts_read(monkeypatch, world)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    assert await world.follower.catch_up()
    past_mark = f"inc:{world.log.count[_RESET]}"
    held = world.copy(_RESET)
    bracket = _Bracket()
    world.registry.set_noted_keys_reader(bracket)
    no_epoch = _no_epoch_keys(_RESET)
    at = _restored(world, _RESET, [("VA", 2, 222), ("IL", 1, 999)])
    await world.follower.catch_up()
    status = world.follower.status()
    assert _RESET in status.waiting_for_full, (status.behind, status.waiting_for_full)
    assert world.registry.behind_reason(_RESET) == "restored"
    assert bracket.pages == 0, "the restored record's bracket was paged"
    assert world.l3.statements[_RESET] == 0
    assert _no_epoch_keys(_RESET) == no_epoch
    assert world.copy(_RESET) == held, "the copy stopped serving the rows it held"
    world.write(_OTHER, [("IL", 9, 9)])
    assert await world.follower.catch_up(), "a table waiting for its full held the others back"
    assert world.same(_OTHER, _PLAIN)
    # a full past the copy's mark but before the restored record: never taken
    read.clear()
    await _recovered(world, past_mark, ("state:VA",))
    await asyncio.sleep(0.05)
    assert _RESET in world.follower.status().waiting_for_full
    assert read == []
    # the writer's recovery, at the restored record
    await _recovered(world, at, ("state:VA", "state:IL"))
    await world.reloaded(_RESET)
    assert asks.fulls == [_RESET], "asked once a wait"
    for _ in range(3):
        # the walk starts past the record: it is never met again
        assert await world.follower.catch_up()
        assert world.follower.status().behind == {}
        assert _RESET not in world.follower.status().waiting_for_full
    world.write(_RESET, [("IL", 3, 333)])
    assert await world.follower.catch_up()
    assert world.same()
    assert world.registry.generation_marks.recorded(_RESET) == f"inc:{world.log.count[_RESET]}"
    assert bracket.pages == 0
    assert world.l3.statements[_RESET] == 0
    assert _no_epoch_keys(_RESET) == no_epoch
    world.follower.stop()


async def test_a_copy_waiting_for_a_lost_log_raises_its_bar_to_a_restored_record_it_then_meets(_volume: Path) -> None:
    """Flips if a copy already waiting for the writer's full (a record missing) keeps that wait's bar, past its mark,
    once its walk meets a restored record after it: a full before the record would be taken and walk into it again. The
    wait's bar becomes the record's; nothing read from L3."""
    world = _World(_volume)
    await world.started()
    world.write(_RESET, [("VA", 1, 111)])
    world.write(_RESET, [("VA", 1, 112)])
    lost = f"inc:{world.log.count[_RESET]}"
    del world.log.records[(_RESET, lost)]
    await world.follower.catch_up()
    waiting = world.follower.status().waiting_for_full
    assert _RESET in waiting
    world.registry.set_noted_keys_reader(_Bracket())
    at = _restored(world, _RESET, [("VA", 2, 222)])
    # the hole stays at the missing record; a later walk, once it is read again, meets the restored one
    world.log.records[(_RESET, lost)] = EpochChange(table=_RESET, token=lost, rows=[ChangedRow(ids=["VA", "1"])])
    await world.follower.catch_up()
    await _recovered(world, lost, ("state:VA",))
    # the status says why the look refused that full, naming the wait's bar: the restored record's epoch
    said = await _refused_full_at(world, _RESET, lost)
    assert said.endswith(f"from before the lost epoch log at {at}"), said
    assert _RESET in world.follower.status().waiting_for_full, "a full before the restored record was taken"
    # a full held at exactly the record's epoch is taken: the bar includes the record itself
    await _recovered(world, at, ("state:VA",))
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_copy_hearing_an_unmarked_keys_unknown_bracket_still_pages_it(_volume: Path) -> None:
    """Flips if a keys-unknown record with a bracket that is not marked restored (a lost write's window, a broker's
    commit too big to list, a keeper built before the field) is no longer paged as before: its keys are read from the
    notes and the copy is current, never waiting for a full."""
    world = _World(_volume)
    await world.started()
    notes = SimpleNamespace(pages=0)

    async def noted_keys(table: str, **kwargs: Any) -> NotedKeysPage:
        notes.pages += 1
        return NotedKeysPage(keys=(("VA", "2"),), whole_table=False, next=None)

    world.registry.set_noted_keys_reader(SimpleNamespace(noted_keys=noted_keys))
    _restored(world, _RESET, [("VA", 2, 222)], restored=False)
    assert await world.follower.catch_up()
    assert notes.pages == 1
    assert _RESET not in world.follower.status().waiting_for_full
    assert world.same()
    world.follower.stop()


def _held_keys(world: _World) -> int:
    """the keys a table waiting for its full holds as Arrow batches heard: what such a wait held without bound."""
    return world.follower.status().held_keys.get(_RESET, 0)


def _label_holds(world: _World, scope: str) -> bool:
    stamp = world.follower.status().stamp
    return isinstance(stamp, PartialStamp) and scope in stamp.held


def _commit_keys(n: int) -> Any:
    """the ``n``th commit's 100,000 VA keys (run on a thread, never on the loop)."""
    geo = pa.array(range(n * 100_000, (n + 1) * 100_000), pa.int64())
    return pa.table({"k0": pa.array(["VA"] * 100_000, pa.string()), "k1": geo.cast(pa.string())})


def _held_gauge() -> float:
    return REGISTRY.get_sample_value("copy_follower_held_while_waiting_changes", {"table": _RESET}) or 0.0


async def test_a_table_waiting_for_its_full_holds_the_files_it_hears_never_their_keys(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table waiting for the writer's full holds the key batches it hears (decision 58): past its held cap
    and with its full withheld, it hears 20 commits of 100,000 keys each, and what it holds as keys must not grow with
    them. Today's state, local run 15 (2026-12-07): two LSF tables waited 9-12 min with 0.85-3.8M keys heard, the
    serving process's live mmapped blocks went from 4 MiB to 2,998 MiB, and the pod was killed for memory. What it
    holds is counted: the gauge says the keys the held files name, the status the files."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    world = _World(_volume, recreate=_JoinAsks())
    bar = await _past_cap(world)
    held = _held_keys(world)
    count = split_generation_token(bar)
    assert count is not None
    for n in range(20):
        # built on a thread: on the loop a commit's 100,000 keys held it 0.675 s of its CPU on a loaded runner
        # (brooks-5950x, 2026-12-10), past the loop-stall limit
        keys = await asyncio.to_thread(_commit_keys, n)
        # a commit's keys told to the copy (as a delta file's or a local write's are), at its own epoch
        with world.registry.keys_told(_RESET, keys, f"inc:{count[1] + 1 + n}"):
            pass
        await world.follower.catch_up()
        assert _held_keys(world) == held, f"after {n + 1} commits of 100,000 keys"
    assert "held_past_cap" in world.follower.status().waiting_for_full[_RESET]
    assert world.follower.status().held_files[_RESET] == 20
    assert _held_gauge() == 2_000_000
    # the label still holds the states those changes name: a reader is never told they are current
    assert _label_holds(world, "state:VA")
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


class _Asked(_JoinAsks):
    """the writer's side, each ask to recreate a file recorded (answered ``pending``: its loader alive)."""

    def __init__(self) -> None:
        super().__init__()
        self.files: list[str] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        self.files.append(file)
        return await super().__call__(table, file, epoch)


@dataclasses.dataclass
class _FilesTaken:
    """each pass's read of the files a table held by name (``held_files_job``, in the copy's worker): its files' epochs
    in order, and the keys the copy held as keys of the table when it began."""

    epochs: list[list[str]] = dataclasses.field(default_factory=list)
    files: list[str] = dataclasses.field(default_factory=list)
    held_then: list[int] = dataclasses.field(default_factory=list)


def _files_taken(monkeypatch: pytest.MonkeyPatch, world: _World) -> _FilesTaken:
    """every read of the files a table held by name, as the copy's worker is sent it."""
    taken = _FilesTaken()
    real = COPY_WORKERS.run

    async def run(job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        if job.__name__ == "held_files_job":
            files = args[4]
            taken.epochs.append([epoch for _, epoch, *_ in files])
            taken.files.extend(Path(file).name for file, *_ in files)
            status = world.follower.status()
            # as keys: ``pending`` less the changes still in their files (``held_file_keys``)
            as_keys = status.pending.get(_RESET, 0) - status.held_file_keys.get(_RESET, 0)
            taken.held_then.append(as_keys + status.held_keys.get(_RESET, 0))
        return await real(job, *args, inline=inline)

    monkeypatch.setattr(COPY_WORKERS, "run", run)
    return taken


def _file_of(world: _World, epoch: str) -> str:
    file = world.log.records[(_RESET, epoch)].delta_file
    assert file is not None
    return file


async def _waiting_with_four_files(world: _World) -> tuple[str, list[str], list[tuple[str, int, int]]]:
    """the table past its held cap, waiting for its full of VA; then four commits heard while it waits, held by file
    name: VA and IL at or below the full's version, two VA after it (one changing the first's key again). Returns the
    full's version (the IL commit's), the four epochs in order, and VA's rows as L3 held them at that version."""
    await _past_cap(world)
    world.write(_RESET, [("VA", 10, 1000)])
    first = f"inc:{world.log.count[_RESET]}"
    world.write(_RESET, [("IL", 11, 1100)])
    at = f"inc:{world.log.count[_RESET]}"
    va = [row for row in world.l3.held(_RESET) if row[0] == "VA"]
    world.write(_RESET, [("VA", 12, 1200)])
    world.write(_RESET, [("VA", 10, 1300)])
    await world.follower.catch_up()
    epochs = [first, at, f"inc:{world.log.count[_RESET] - 1}", f"inc:{world.log.count[_RESET]}"]
    assert world.follower.status().held_files[_RESET] == 4
    assert _held_keys(world) == 0, "the four commits are held by file name, not by key"
    return at, epochs, va


def _publish_va_at(world: _World, at: str, va: list[tuple[str, int, int]]) -> None:
    publish_full_manifest(
        world.volume,
        term=2,
        tables={
            _RESET: FullTable(
                version=at,
                parts=(
                    write_full_part(world.volume, _RESET, "state:VA", _part_rows(va), at),
                    write_full_part(
                        world.volume, _RESET, "state:IL", _part_rows([("IL", i, 20 + i) for i in range(4)]), "inc:1"
                    ),
                ),
            )
        },
    )


async def test_when_the_full_lands_each_change_held_by_file_it_does_not_hold_is_read_from_its_file_once(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if, once the full a table waited for lands, a change it held by file name is lost, read again though the
    full holds it, or read from L3 (decision 58): the VA commit at or below the full's VA part is let go unread; the IL
    commit (a state the full did not reload) and the two VA commits after the full are each read from their delta file
    once, by key, and applied; the copy ends equal to L3 with no L3 statement."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    world = _World(_volume, recreate=_JoinAsks())
    at, epochs, va = await _waiting_with_four_files(world)
    taken = _files_taken(monkeypatch, world)
    _publish_va_at(world, at, va)
    await world.reloaded(_RESET)
    assert await world.follower.catch_up()
    read = taken.files
    assert sorted(read) == sorted(Path(_file_of(world, epoch)).name for epoch in epochs[1:]), read
    assert world.follower.status().held_files.get(_RESET) is None
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


async def test_a_change_held_by_file_whose_file_is_gone_when_the_full_lands_waits_for_the_writer_to_recreate_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a change held by file name whose delta file is gone when the full lands is lost, read from L3, or
    applied around (decision 58): the pass that reads it finds it gone, and the table waits for that file by the
    existing path (the writer asked to recreate it, the copy looking again), it and the change after it still held by
    name and their states held in the label; once the file is back its keys are heard from it and applied, and the copy
    ends equal to L3 with no L3 statement."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    asks = _Asked()
    world = _World(_volume, recreate=asks)
    at, epochs, va = await _waiting_with_four_files(world)
    gone = _file_of(world, epochs[2])
    saved = await asyncio.to_thread((_volume / gone).read_bytes)
    (_volume / gone).unlink()
    _publish_va_at(world, at, va)
    await world.reloaded(_RESET)
    await world.follower.catch_up()
    for _ in range(500):
        if gone in asks.files:
            break
        await asyncio.sleep(0.01)
    assert gone in asks.files, asks.files
    assert gone in world.follower.status().waiting_for_file[_RESET]
    # the gone file's change and the one after it: never heard ahead of it
    assert world.follower.status().held_files[_RESET] == 2
    assert world.follower.status().held_keys.get(_RESET) is None, "no longer waiting for its full"
    await world.follower.catch_up()
    assert _label_holds(world, "state:VA")
    assert ("VA", 12, 1200) not in world.copy(_RESET)
    assert world.l3.statements[_RESET] == 0
    # the writer recreates it: the copy reads it at its next look, hears its keys, and applies every held change
    (_volume / gone).write_bytes(saved)
    for _ in range(500):
        if _RESET not in world.follower.status().waiting_for_file:
            break
        await asyncio.sleep(0.01)
    assert _RESET not in world.follower.status().waiting_for_file
    for _ in range(5):
        await world.follower.catch_up()
        if world.follower.status().held_files.get(_RESET) is None and not world.follower.status().pending:
            break
    assert world.follower.status().held_files.get(_RESET) is None
    assert world.same(_RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


def _big_commit(world: _World, rows: list[tuple[str, int, int]]) -> str:
    """a commit too big to list its rows (decision 21): L3 changed, its delta file saved, its record naming the file
    with its keys unknown, as the writer records a commit past a record's bound. Its epoch."""
    world.l3.put(_RESET, rows)
    world.writes += 1
    delta = TableDelta(name=_RESET, types=_TYPES, key=_KEY)
    delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
    file = write_delta_file(world.volume, delta, f"w{world.writes}")
    world.log.count[_RESET] += 1
    token = f"{world.log.incarnation[_RESET]}:{world.log.count[_RESET]}"
    world.log.records[(_RESET, token)] = EpochChange(
        table=_RESET,
        token=token,
        keys_unknown=True,
        noted_between=(datetime.now(UTC), datetime.now(UTC)),
        delta_file=file,
    )
    world.lock.commit(*{f"state:{row[0]}" for row in rows})
    return token


async def test_files_held_past_the_full_are_read_a_pass_bound_at_a_time_in_epoch_order_each_once(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if, once the full lands, the changes a table held by file name are read back as keys all at once, or out
    of order, twice, or from L3 (decision 58): the full is withheld while 40 commits of 100,000 keys each are heard,
    and it holds the first 5. Each pass then reads whole files, oldest first, while their keys fit PASS_STAGE_KEYS, in
    the copy's worker; at no point does the copy hold more than one pass's bound of the table's keys as keys. Every
    one of the other 35 is read exactly once, in epoch order (each commit rewrites the same keys, so a commit applied
    out of order leaves the copy unlike L3), and the copy ends equal to L3 with no L3 statement. Today's state, local
    run 15 (2026-12-07): a table waited 17 min while some 3.8M of its rows were written, fulls 9-11 min apart."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", 3)
    bound = copy_follower.PASS_STAGE_KEYS
    world = _World(_volume, recreate=_JoinAsks(), page_size=_PRODUCTION_PAGE)
    await _past_cap(world)
    epochs: list[str] = []
    va: list[tuple[str, int, int]] = []
    for n in range(40):
        # the writer's side, off the loop: a commit of 100,000 rows, too big to list (decision 21), its keys in its
        # delta file as the writer records such a commit
        epochs.append(await asyncio.to_thread(_big_commit, world, [("VA", geo, 10_000 + n) for geo in range(100_000)]))
        if n == 4:
            va = [row for row in await asyncio.to_thread(world.l3.held, _RESET) if row[0] == "VA"]
        await world.follower.catch_up()
    assert world.follower.status().held_files[_RESET] == 40
    taken = _files_taken(monkeypatch, world)
    publish_full_manifest(
        world.volume,
        term=2,
        tables={
            _RESET: FullTable(
                version=epochs[4],
                parts=(write_full_part(world.volume, _RESET, "state:VA", _part_rows(va), epochs[4]),),
            )
        },
    )
    await world.reloaded(_RESET)
    # the keys held AS KEYS: ``pending`` counts every change not yet applied, the ones still in their files included
    # (``held_file_keys``), and those cost an entry a file, not a key each, so they are taken off
    first = world.follower.status()
    held = [first.pending.get(_RESET, 0) - first.held_file_keys.get(_RESET, 0)]
    for _ in range(60):
        await world.follower.catch_up()
        status = world.follower.status()
        as_keys = status.pending.get(_RESET, 0) - status.held_file_keys.get(_RESET, 0)
        assert as_keys >= 0, "more keys named in files than changes pending"
        held.append(as_keys + status.held_keys.get(_RESET, 0))
        if status.held_files.get(_RESET) is None and not status.pending.get(_RESET):
            break
    assert max(held) <= bound, held
    assert taken.epochs, "no file read in the worker"
    assert all(len(epochs_read) * 100_000 <= bound for epochs_read in taken.epochs), taken.epochs
    assert taken.held_then == [0] * len(taken.epochs), "a pass read files while keys of the table were held as keys"
    assert [epoch for read in taken.epochs for epoch in read] == epochs[5:]
    assert world.follower.status().held_files.get(_RESET) is None
    assert await asyncio.to_thread(world.same, _RESET)
    assert world.l3.statements[_RESET] == 0
    world.follower.stop()


#: what the copy says when a stage holding a state staged in slices passes the kept stage's bound
#: (``CopyFollower._part_past_keep``): waiting for the writer's full, or keeping the stage for want of one
_PAST_KEEP_WAITS = "a copy follower's stage of a state staged in slices carries past its bound: it waits"
_PAST_KEEP_KEPT = "a copy follower's stage of a state staged in slices carries past its bound and has no full"


def _past_keep_said(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int, dict[str, Any]]]:
    """the copy's lines on a sliced state's stage past the kept bound: which, at what level, and what they held."""
    return [
        (message[: len(_PAST_KEEP_WAITS)], record.levelno, getattr(record, "extra_data", {}))
        for record in caplog.records
        for message in (record.getMessage(),)
        if message.startswith((_PAST_KEEP_WAITS, _PAST_KEEP_KEPT))
    ]


async def _sliced_va(world: _World, passes: int) -> None:
    """VA's twelve keys written in one load, past a pass's bound of five alone: staged a slice a pass, ``passes``
    passes."""
    world.write(_RESET, [("VA", 100 + i, 1) for i in range(12)])
    for _ in range(passes):
        await world.follower.catch_up()


async def test_a_stage_of_states_each_under_the_kept_bound_whose_sum_passes_it_waits_for_no_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a stage holding a state staged in slices waits for the writer's full because the stage's rows summed
    over every state pass ``KEPT_STAGE_ROWS``, none of them past it alone: a load's 1,100,000-key backlog over ten
    states of ~110,000 keys each waited for a full it never needed and asked the writer for every state (the held-cap
    test with records of the writer's bound, 2026-12-18). Only the sliced state's own rows are judged. IL's and TX's
    four keys each stay staged beside the copy (their scopes move while each pass reads), then VA's twelve keys are
    staged a slice of five a pass: thirteen rows against a bound of ten, VA's five. The stage is kept, VA applies whole
    once staged, and nothing waits for a full."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    monkeypatch.setattr(copy_follower, "KEPT_STAGE_ROWS", 10)
    world = _World(_volume)
    await world.started()
    caplog.set_level(logging.INFO, logger="threetears.core.collections")

    def moves() -> None:
        world.lock.commit("state:IL", "state:TX")

    for state in ("IL", "TX"):
        world.write(_RESET, [(state, 100 + i, 1) for i in range(4)])
        world.lock.on_read = (world.lock.reads + 2, moves)
        await world.follower.catch_up()
    world.lock.on_read = (world.lock.reads + 2, moves)
    await _sliced_va(world, 1)
    world.lock.on_read = None

    assert _RESET not in world.follower.status().waiting_for_full
    assert _past_keep_said(caplog) == []
    for _ in range(4):
        await world.follower.catch_up()
    assert world.same()
    assert _RESET not in world.follower.status().waiting_for_full
    assert world.l3.statements[_RESET] == 0


async def _il_tx_kept_then_va_sliced(world: _World) -> None:
    """IL's and TX's four keys each staged and kept beside the copy (their scopes move while each pass reads), then
    VA's twelve keys staged a slice of five, IL and TX still moving: thirteen rows on the stage, VA's five."""

    def moves() -> None:
        world.lock.commit("state:IL", "state:TX")

    for state in ("IL", "TX"):
        world.write(_RESET, [(state, 100 + i, 1) for i in range(4)])
        world.lock.on_read = (world.lock.reads + 2, moves)
        await world.follower.catch_up()
    world.lock.on_read = (world.lock.reads + 2, moves)
    await _sliced_va(world, 1)
    world.lock.on_read = None


async def test_a_stage_past_the_kept_bound_puts_back_its_other_states_and_keeps_the_sliced_states_slices(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a stage past ``KEPT_STAGE_ROWS`` that holds a state staged in slices within its own bound keeps every
    state's kept keys: the stage then grows past the bound with no limit while the state is sliced. As for any stage
    past the bound, the other states' kept keys go back pending (staged again from their files by key) and the sliced
    state keeps its slices. Thirteen rows against ten: IL's and TX's eight go back, VA's five stay; then every state
    applies, with no full and no L3 read."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    monkeypatch.setattr(copy_follower, "KEPT_STAGE_ROWS", 10)
    world = _World(_volume)
    await world.started()
    caplog.set_level(logging.INFO, logger="threetears.core.collections")
    await _il_tx_kept_then_va_sliced(world)

    said = [
        getattr(record, "extra_data", {})
        for record in caplog.records
        if record.getMessage().startswith("copy follower left scopes out of a change")
    ][-1]
    assert (said["kept_rows"], said["put_back_keys"]) == ({_RESET: 5}, {_RESET: 8}), said
    for _ in range(4):
        await world.follower.catch_up()
    assert world.same()
    assert _RESET not in world.follower.status().waiting_for_full
    assert world.l3.statements[_RESET] == 0


async def test_one_sliced_state_past_the_kept_bound_alone_waits_for_the_writers_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a table holding a state staged in slices whose own rows pass ``KEPT_STAGE_ROWS`` keeps staging it (its
    slices put back would start again from the first, never applied): with fulls for the table it waits for the
    writer's full of the states it holds, as before, reading nothing from L3, and says so at WARNING with the sliced
    state's rows. VA's first slice of five against a bound of four."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    monkeypatch.setattr(copy_follower, "KEPT_STAGE_ROWS", 4)
    world = _World(_volume)
    await world.started()
    caplog.set_level(logging.INFO, logger="threetears.core.collections")

    await _sliced_va(world, 1)

    assert _RESET in world.follower.status().waiting_for_full
    ((said, level, extra),) = _past_keep_said(caplog)
    assert (said, level) == (_PAST_KEEP_WAITS, logging.WARNING)
    assert (extra["table"], extra["sliced_rows"], extra["bound"]) == (_RESET, 5, 4), extra
    assert world.l3.statements[_RESET] == 0


async def test_one_sliced_state_past_the_kept_bound_of_a_table_without_fulls_is_kept_and_applied_whole(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a table with no fulls, holding a state staged in slices past ``KEPT_STAGE_ROWS`` alone, waits for a
    full that never comes, or puts the slices back (never applied): it keeps the stage past the bound, says so at
    WARNING each pass, and applies the state whole once staged. VA's twelve keys in slices of five against a bound of
    four, ``results`` absent from the volume's fulls."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    monkeypatch.setattr(copy_follower, "KEPT_STAGE_ROWS", 4)
    world = _World(_volume, fulls=VolumeFulls(_volume, [_followed(_OTHER)], poll_seconds=0.01))
    await world.started()
    caplog.set_level(logging.INFO, logger="threetears.core.collections")

    await _sliced_va(world, 3)

    said = _past_keep_said(caplog)
    assert said and all(
        (text, level) == (_PAST_KEEP_KEPT[: len(_PAST_KEEP_WAITS)], logging.WARNING) for text, level, _ in said
    ), said
    assert all(extra["sliced_rows"] > 4 for _, _, extra in said), said
    assert _RESET not in world.follower.status().waiting_for_full
    await world.follower.catch_up()
    assert world.same()
    assert world.l3.statements[_RESET] == 0
