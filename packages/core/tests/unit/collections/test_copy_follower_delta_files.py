"""a copy follower applies a table that opts in to delta files from the file each epoch's record names, never L3.

Election night failed with L3 on the hot path: every pod copy read each change's rows back from L3
(``docs/design-pod-delta-files.md``). The registry, the follower and the delta files are the real ones; L3 is a DuckDB that
counts every statement it answers, kept equal to what the writes would leave in L3, so "the copy equals L3" and "no
statement reached L3" are both checked. The contract this pins:

- an opted-in table's change (an update, an insert, a delete) is applied from its file with no L3 statement;
- an upsert that left a column out keeps the copy's value of it and the row's ``date_created`` (decision 19);
- a delete marker deletes the key;
- a record naming a file the volume does not hold reads nothing from L3: the table waits for the file, its changes
  held, until the writer saves it again (decision 29; the end-to-end round with the writer is in
  ``test_delta_recreate.py``);
- a table that does not opt in reads L3 as before, counted as no fallback;
- a key a pass leaves out (its scope moved under the read) is staged again from its files by the next pass, every
  epoch of it in order, with no L3 read;
- a commit too big to list its rows (keys unknown) whose record names its file is applied whole from the file, with
  no L3 statement and no read of the change notes; one whose record names none is named from the notes as before;
- a commit of several records, each naming its one file, is applied once;
- a load from files of an opted-in table (``load_files`` with its ``LoadDelta``) saves each request's file before the
  request and names it in the request's record; a copy applies it with no L3 statement;
- a load that replaces a key prefix clears the copy's rows under it first (a row no longer in the export leaves), and
  a key-prefix delete (``delete_prefixes``) deletes the copy's rows under its prefixes, both with no L3 statement
  (decision 23);
- a load on a direct pool that fails after committing some rows names its file unconfirmed in the record it advances
  (the file may hold rows L3 never took): copies wait with no L3 read, and are current once the writer confirms the
  file from L3 by key; a pod's failed request writes no record of its own (its broker owns it), a cancel with no
  answer none at all; a record naming no file of an opted-in table is refused by the copy, never read from L3 (ruling C
  of 2026-11-23).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
import tracemalloc
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator, Mapping
from sqlalchemy import BigInteger, Column as SaColumn, DateTime, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE
from threetears.core.testing.loop_lateness import turn_holds

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from prometheus_client import REGISTRY  # noqa: E402
from threetears.core.cache.duckdb import STAGE_PREFIX, DuckDBBackend  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.complete_copy import Unsettled  # noqa: E402
import threetears.core.arrow_keys as arrow_keys  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_key_work as copy_key_work  # noqa: E402
import threetears.core.collections.delta_files as delta_files  # noqa: E402
from threetears.core.collections.change_notes import NotedKeysPage  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.testing.published_copy import PublishedCopy  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_delta_file_keys,
    text_key_batch,
    write_delta_file,
)
from threetears.core.collections.delta_recreate import DeltaRecreator  # noqa: E402
import threetears.core.collections.delta_recreate as delta_recreate  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    EVERY_STATE_NAMED,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochWalk,
    walk_by_count,
)
from threetears.core.backends.broker_generation import (  # noqa: E402
    GENERATIONS_REPLY_FIELD,
    named_copy_prefixes,
    named_delta_files,
    note_load_answer,
    record_reply_generations,
)
from threetears.core.collections.base import NO_L2  # noqa: E402
from threetears.core.backends.protocol import (  # noqa: E402
    L3_RAIL_ROW_CAP,
    DurableStore,
    FileLoad,
    LoadAnswer,
    LoadFile,
    LoadOutcome,
    LoadResult,
)
from threetears.core.collections import WRITE_GENERATION  # noqa: E402
from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.delta_files import LoadDelta, read_volume_file  # noqa: E402
from threetears.core.testing.delta_files import read_delta_file  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
    rail_arrow_types,
)
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    current_full_manifest,
    publish_full_manifest,
)
from threetears.core.collections.registry import WantedFile  # noqa: E402
from threetears.core.collections.invalidation_rows import invalidation_batches  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
from threetears.core.config import DefaultCoreConfig  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS as _WORKERS, as_the_pool  # noqa: E402
from packages.core.tests.unit.collections.keys_only_files import keys_only_file  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.process_memory import MemoryReporter  # noqa: E402
from threetears.core.entities.base import BaseEntity  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE as _TEST_L1_TABLE  # noqa: E402

_TABLE = "results"
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
    Column(name="note", column_type=STRING_TYPE),
    Column(name="date_created", column_type=DATETIMETZ_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_TYPES = rail_arrow_types(_COLUMNS)
#: the table with its rows' L3 row epoch (``ddl/row_epoch.EPOCH_COLUMN``), held by the copy, as every reports
#: delta-file table's rows carry it: what a copy compares a file row with its held row by (2026-12-05)
_STAMPED_COLUMNS = (*_COLUMNS, Column(name="epoch", column_type=BIGINT_TYPE))
_STAMPED_TYPES = rail_arrow_types(_STAMPED_COLUMNS)

#: when the warm's rows were first inserted: the date_created an upsert of them keeps
_BORN = datetime(2026, 11, 3, 21, 45, tzinfo=UTC)
#: the date_created a later write carries for a row it inserts, and leaves out for a row L3 held
_LATER = datetime(2026, 11, 4, 3, 0, tzinfo=UTC)

_OPENED: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    """close every DuckDB the test opened (each runs a worker thread a core; test_copy_follower has the account)."""
    yield
    while _OPENED:
        _OPENED.pop()()
    _WORKERS.jobs.clear()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _metadata(*, stamped: bool = False) -> MetaData:
    metadata = MetaData()
    Table(
        _TABLE,
        metadata,
        SaColumn("state", String(8), primary_key=True),
        SaColumn("geo_id", BigInteger, primary_key=True),
        SaColumn("votes", BigInteger),
        SaColumn("note", String(32)),
        SaColumn("date_created", DateTime(timezone=True)),
        *([SaColumn("epoch", BigInteger)] if stamped else []),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    return metadata


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _L3:
    """L3 as a DuckDB answering ``fetch``; counts every statement that reads the table."""

    def __init__(self, *, stamped: bool = False) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        self.db.execute("SET TimeZone = 'UTC'")
        # stamped: each row's row epoch, the rows a test puts in at epoch 1 unless it sets one
        epoch = "epoch BIGINT DEFAULT 1, " if stamped else ""
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, note VARCHAR, "
            f"date_created TIMESTAMPTZ, {epoch}PRIMARY KEY (state, geo_id))"
        )
        self.statements = 0

    def insert(self, rows: Sequence[dict[str, Any]]) -> None:
        # one statement over the rows as an Arrow table, the last of a key winning as row-by-row upserts left it: a
        # statement a row binds each value from Python (a failed ``import pandas`` a value, under testament a stat of
        # every path), past the loop-stall guard's limit (threetears.core.testing.loop_stall)
        if not rows:
            return
        put = pa.Table.from_pylist(
            [{**{name: row[name] for name in _NAMES}, "at__": at} for at, row in enumerate(rows)],
            schema=pa.schema(
                [
                    ("state", pa.string()),
                    ("geo_id", pa.int64()),
                    ("votes", pa.int64()),
                    ("note", pa.string()),
                    ("date_created", pa.timestamp("us", tz="UTC")),
                    ("at__", pa.int64()),
                ]
            ),
        )
        self.db.register("_put", put)
        try:
            self.db.execute(
                f"INSERT OR REPLACE INTO {_TABLE} ({', '.join(_NAMES)}) SELECT {', '.join(_NAMES)} FROM _put "  # noqa: S608
                "QUALIFY row_number() OVER (PARTITION BY state, geo_id ORDER BY at__ DESC) = 1"
            )
        finally:
            self.db.unregister("_put")

    def update(self, key: tuple[str, int], **values: Any) -> None:
        # an upsert of a row L3 held: only the columns its write set
        sets = ", ".join(f"{name} = ?" for name in values)
        self.db.execute(
            f"UPDATE {_TABLE} SET {sets} WHERE state = ? AND geo_id = ?",  # noqa: S608
            [*values.values(), *key],
        )

    def delete(self, key: tuple[str, int]) -> None:
        self.db.execute(f"DELETE FROM {_TABLE} WHERE state = ? AND geo_id = ?", list(key))  # noqa: S608

    def delete_state(self, state: str) -> int:
        held = self.db.execute(f"SELECT count(*) FROM {_TABLE} WHERE state = ?", [state]).fetchone()  # noqa: S608
        self.db.execute(f"DELETE FROM {_TABLE} WHERE state = ?", [state])  # noqa: S608
        return int(held[0]) if held is not None else 0

    def held(self) -> list[tuple[Any, ...]]:
        return sorted(self.db.execute(f"SELECT {', '.join(_NAMES)} FROM {_TABLE}").fetchall())  # noqa: S608

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        # on a thread, as the real rail's reply is read off the loop: a whole read's 200,000 rows turned into dicts
        # held it 0.59 s (the loop-stall guard, 2026-11-25)
        rows = await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, _dict_rows)
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return rows


#: the most rows one epoch record lists, as the broker's record cap (256 KB) lets one list them: a commit of more is
#: recorded keys unknown, its keys in its delta file (decision 21). Why the fake keeps the cap: a record listing
#: 200,000 rows holds 400,000 Python objects (a row and its ids each), which the broker never records, and which made
#: every full collection of the loop-turn tests walk them (2026-11-23: 211-354 ms turns, decision 35)
_RECORD_ROWS = 5_000


class _Log:
    """the table's write generation and its change records, each naming the commit's delta file when it saved one."""

    def __init__(self) -> None:
        self.count = 0
        self.records: dict[str, EpochChange] = {}
        #: run once at the next read of the generation, before it answers: a commit landing between a pass's reads
        self.on_current: Callable[[], None] | None = None

    async def current(self, table: str) -> str:
        if self.on_current is not None:
            hook, self.on_current = self.on_current, None
            hook()
        return f"inc:{self.count}"

    def commit(
        self,
        keys: Sequence[tuple[str, int]],
        delta_file: str | None = None,
        *,
        part: tuple[int, int] | None = None,
        part_from: int | None = None,
    ) -> str:
        """one record listing ``keys``; ``part`` and ``part_from`` as the writer names them on each record of a commit
        it splits into runs naming the commit's one file (``generation``'s ``changed_row_runs``)."""
        if len(keys) > _RECORD_ROWS:
            # past the record cap the broker records the commit keys unknown, naming its file (decision 21)
            return self.too_large(delta_file)
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys],
            delta_file=delta_file,
            part=part,
            part_from=part_from,
        )
        return token

    def too_large(self, delta_file: str | None, scopes: Sequence[str] | None = None) -> str:
        """a commit the broker recorded keys unknown, with its notes bracket, naming its file when it saved one, and
        the states its commit touched when it names them (decision 31)."""
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            keys_unknown=True,
            noted_between=(_LATER, _LATER),
            delta_file=delta_file,
            scopes=list(scopes) if scopes is not None else None,
        )
        return token

    async def advance(self, table_name: str) -> str:
        self.count += 1
        return f"inc:{self.count}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        delta_file: str | None = None,
        unconfirmed_delta_file: str | None = None,
        unconfirmed_writer: str | None = None,
        copy_prefixes: Sequence[Mapping[str, str]] | None = None,
        unconfirmed_outcome: Mapping[str, Any] | None = None,
    ) -> str:
        """the writer's own advance (a load, a key-prefix delete), recorded as its broker would: its reach and its file,
        a failed load request's named unconfirmed (beside its outcome when the hub names it), a load's intent beside
        its loading writer's beat key, and the key prefixes a load's last request dropped from the copy only."""
        token = await self.advance(table_name)
        self.records[token] = EpochChange(
            table=table_name,
            token=token,
            whole_table=rows is None and not keys_unknown,
            keys_unknown=keys_unknown,
            rows=list(rows or []),
            prefixes=[dict(prefix) for prefix in prefixes] if prefixes else None,
            delta_file=delta_file if unconfirmed_delta_file is None else unconfirmed_delta_file,
            delta_file_unconfirmed=unconfirmed_delta_file is not None,
            unconfirmed_writer=unconfirmed_writer,
            copy_prefixes=[dict(prefix) for prefix in copy_prefixes] if copy_prefixes else None,
            unconfirmed_outcome=dict(unconfirmed_outcome) if unconfirmed_outcome is not None else None,
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record as ScopeEpochs answers it: each scope's epoch, and the scopes a write in progress holds."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs: dict[str, int] = {"state:VA": 1, "state:IL": 1}
        self.held: frozenset[str] | None = None
        self.on_read: Any = None
        self.reads = 0

    async def settled(self) -> Any:
        self.reads += 1
        if self.on_read is not None and self.on_read[0] == self.reads:
            self.on_read[1]()
        if self.held is None:
            return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())
        return Unsettled("a long write", epochs=dict(self.epochs), pending=self.held, version=self.version)

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


class _Notes:
    """the change notes as the broker's l3.noted_keys door answers them: one page of the keys given; counts each ask."""

    def __init__(self, keys: Sequence[tuple[str, ...]] = ()) -> None:
        self.keys = tuple(keys)
        self.asked = 0

    async def noted_keys(self, table: str, **_: Any) -> NotedKeysPage:
        self.asked += 1
        return NotedKeysPage(keys=self.keys, whole_table=False, next=None)


def _world(
    *,
    delta_files: bool = True,
    notes: _Notes | None = None,
    recreate: Any = None,
    key: tuple[str, ...] = _KEY,
    registry: CollectionRegistry | None = None,
    fulls: Any = None,
    page_size: int = 50,
    workers: ProcessWorkers | None = None,
    stamped: bool = False,
    log: _Log | None = None,
) -> tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower]:
    l3, log, lock = _L3(stamped=stamped), _Log() if log is None else log, _Scopes()
    backend = DuckDBBackend()
    _OPENED.append(backend.reset)
    backend.initialize(_metadata(stamped=stamped))
    registry = CollectionRegistry() if registry is None else registry
    registry.follow_generation(_TABLE)
    registry.set_noted_keys_reader(notes)
    # the copy holds the table by the follower's key, as a pod's copy does (the DuckDB's primary key may differ)
    published = PublishedCopy(backend, rules={_TABLE: PartRule(_TABLE, key)})
    follower = CopyFollower(
        registry,
        [
            FollowedTable(
                name=_TABLE,
                key=key,
                columns=_STAMPED_COLUMNS if stamped else _COLUMNS,
                scope=("state", "state:"),
                delta_files=delta_files,
            )
        ],
        published,
        l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=page_size,
        stamp_table="scope_epochs",
        recreate=recreate,
        fulls=fulls,
        drift_workers=_WORKERS if workers is None else workers,
        queries=published.queries,
    )
    follower.register()
    return l3, log, lock, backend, follower


class _HereWorkers(ProcessWorkers):
    """the copy's worker, but every job run here, on the caller's thread, each named: a test then sees inside a job
    (a file read, a merge) what it cannot see in another process."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test copy follower, here")
        self.jobs: list[str] = []

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        self.jobs.append(job.__name__)
        return await super().run(job, *args, inline=True)


def _row(state: str, geo_id: int, votes: int, note: str | None = "first", born: datetime = _BORN) -> dict[str, Any]:
    return {"state": state, "geo_id": geo_id, "votes": votes, "note": note, "date_created": born}


def _copy(backend: DuckDBBackend) -> list[tuple[Any, ...]]:
    with backend.read_snapshot() as cursor:
        return sorted(cursor.execute(f"SELECT {', '.join(_NAMES)} FROM {_TABLE}").fetchall())  # noqa: S608


def _instant(value: Any) -> datetime | None:
    """an instant in UTC, as the copy keeps it (its ISO text) or L3 answers it (a datetime)."""
    if value is None:
        return None
    return (datetime.fromisoformat(value) if isinstance(value, str) else value).astimezone(UTC)


def _instants(rows: Iterable[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """rows with their date_created as an instant: the copy keeps it as text, L3 answers a datetime."""
    return [(*row[:-1], _instant(row[-1])) for row in rows]


def _same(backend: DuckDBBackend, l3: _L3) -> bool:
    return _instants(_copy(backend)) == _instants(l3.held())


async def _same_now(backend: DuckDBBackend, l3: _L3) -> bool:
    """:func:`_same`, on a thread: both tables read into Python rows, 200,000 of them a large test's, held the loop
    0.56 s (the loop-stall guard, 2026-11-25)."""
    return await asyncio.to_thread(_same, backend, l3)


def _save_arrow(volume: Path, write: str, rows: Any, written: Sequence[str]) -> str:
    """save a commit's delta file of rows already Arrow, as a bulk writer does: no Python row a key."""
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.arrow(rows, written)
    return write_delta_file(volume, delta, write)


def _votes_plus_one(count: int) -> Any:
    """``count`` rows of VA, each key's votes one past its geo_id, written with votes alone (an upsert of a held row)."""
    return pa.table(
        {
            "state": pa.array(["VA"] * count, pa.string()),
            "geo_id": pa.array(range(count), pa.int64()),
            "votes": pa.array(range(1, count + 1), pa.int64()),
            # left out of the write: a held row keeps its own (decision 19)
            "note": pa.nulls(count, pa.string()),
            "date_created": pa.nulls(count, pa.string()),
        }
    )


def _save(volume: Path, write: str, *parts: tuple[str, Any, Any], types: Mapping[str, Any] = _TYPES) -> str:
    """save a commit's delta file, as the writer does before its commit; its name, as the record names it."""
    delta = TableDelta(name=_TABLE, types=types, key=_KEY)
    for kind, part, written in parts:
        if kind == "rows":
            delta.rows(part, written)
        else:
            delta.deletes(part)
    return write_delta_file(volume, delta, write)


def _fallbacks(why: str) -> float:
    return (
        REGISTRY.get_sample_value("copy_follower_delta_file_fallback_keys_total", {"table": _TABLE, "why": why}) or 0.0
    )


async def _warmed(world: tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower]) -> None:
    l3, log, _lock, backend, follower = world
    rows = [_row("VA", i, 10 + i) for i in range(5)] + [_row("IL", i, 20 + i) for i in range(5)]
    l3.insert(rows)
    log.commit([(row["state"], row["geo_id"]) for row in rows])
    await follower.warm()
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    l3.statements = 0


async def test_an_opted_in_tables_change_is_applied_from_its_file_with_no_l3_statement(_volume: Path) -> None:
    """Flips if a copy of an opted-in table reads a change's rows from L3: election night failed because every pod
    copy did, so L3's read load grew with the pods (docs/design-pod-delta-files.md, decision 3)."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    every = list(_NAMES)
    updated, inserted = _row("VA", 1, 99, "second"), _row("VA", 500, 7, "new", _LATER)
    name = _save(_volume, "w1", ("rows", [updated, inserted], every), ("deletes", [("VA", 4)], ()))
    l3.update(("VA", 1), votes=99, note="second")
    l3.insert([inserted])
    l3.delete(("VA", 4))
    log.commit([("VA", 1), ("VA", 500), ("VA", 4)], delta_file=name)
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 0
    assert follower.stamp.epochs == lock.epochs


async def test_a_change_committed_between_a_pass_s_stamp_and_its_generation_read_is_read_from_l3_once(
    _volume: Path,
) -> None:
    """Flips if a change committed while a pass reads (here: before its generation read answers) is read, left out when
    the stamp is seen to have moved, and read again next pass: two L3 reads of one changed row (reports'
    test_one_changed_row_reaches_the_other_replica_by_its_key_alone, 3 runs in 13, 2026-11-25). The pass reads each
    table's generation before its stamp, and a key heard past that generation waits for the next pass: one read."""
    world = _world(delta_files=False)
    l3, log, lock, backend, follower = world
    await _warmed(world)

    def commits() -> None:
        l3.update(("VA", 1), votes=77)
        log.commit([("VA", 1)])
        lock.commit("state:VA")

    log.on_current = commits
    for _ in range(3):
        await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 1, f"the changed row was read from L3 {l3.statements} times"
    assert follower.stamp.epochs == lock.epochs


async def test_an_upsert_that_left_a_column_out_keeps_the_copys_value_and_date_created(_volume: Path) -> None:
    """Flips if a column the write left out, or the row's date_created, is taken from the file (null there, as an
    insert would leave it) instead of from the row the copy holds: L3's upsert keeps both (decision 19)."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    # the write set votes alone; the file shows note and date_created as a fresh insert would, null and now
    name = _save(_volume, "w1", ("rows", [_row("VA", 2, 77, None, _LATER)], ["state", "geo_id", "votes"]))
    l3.update(("VA", 2), votes=77)
    log.commit([("VA", 2)], delta_file=name)
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    with backend.read_snapshot() as cursor:
        votes, note, born = cursor.execute(
            f"SELECT votes, note, date_created FROM {_TABLE} WHERE state = 'VA' AND geo_id = 2"  # noqa: S608
        ).fetchone()
    assert (votes, note, _instant(born)) == (77, "first", _BORN)
    assert l3.statements == 0


async def test_a_delete_marker_deletes_the_key(_volume: Path) -> None:
    """Flips if a file's delete marker is staged as a row (a row of nulls but its key) or skipped: the copy must lose
    the key, as L3 did."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    name = _save(_volume, "w1", ("deletes", [("IL", 3)], ()))
    l3.delete(("IL", 3))
    log.commit([("IL", 3)], delta_file=name)
    lock.commit("state:IL")
    assert await follower.catch_up()
    assert ("IL", 3) not in [row[:2] for row in _copy(backend)]
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_record_naming_a_file_the_volume_lost_reads_nothing_from_l3_and_waits_for_the_file(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy reads a lost file's keys from L3 (every pod at once: the load election night could not carry), or
    applies anything of the table while its file is missing, or never applies the held change once the file is back.
    The copy reads nothing from L3, says which file it waits for, and applies the change once the writer saves it again
    (decision 29, which amends decision 3)."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    held = _copy(backend)
    updated = _row("VA", 1, 61, "second")
    l3.update(("VA", 1), votes=61, note="second")
    lost = f"{_TABLE}/lost.arrow"
    log.commit([("VA", 1)], delta_file=lost)
    lock.commit("state:VA")

    await follower.catch_up()

    assert l3.statements == 0, "a copy never reads a lost file's change from L3"
    assert _copy(backend) == held, "nothing of the table is applied while its file is missing"
    assert lost in follower.status().waiting_for_file[_TABLE]

    # the writer saves the file again under its name (test_delta_recreate.py runs the writer's side)
    assert _save(_volume, "lost", ("rows", [updated], list(_NAMES))) == lost
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert l3.statements == 0


#: how long a wait in this file gives what it waits for before it is called a hang: every ``_until`` condition, every
#: fold's ``folds.wait()`` and ``_until_current``'s passes. It bounds nothing the tests claim: most of what they wait
#: for writes a file, and the write fsyncs the file and its directory, which on a runner whose disk other work shares
#: took past 5 s (stacks taken at the stall sat in ``os.fsync`` in ``write_table_file``)
_HANG_SECONDS = 60.0


async def _until(done: Callable[[], bool]) -> None:
    while not done():
        await asyncio.sleep(0.005)


async def test_a_table_that_does_not_opt_in_reads_l3_as_before(_volume: Path) -> None:
    """Flips if a table that does not opt in is applied from a file, or counted as falling back: L3 stays the default
    everywhere (decision 5), and its keyed read is that table's normal path."""
    world = _world(delta_files=False)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    before = {why: _fallbacks(why) for why in ("file_missing", "no_file_named", "no_epoch")}
    l3.update(("VA", 1), votes=88)
    log.commit([("VA", 1)])
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 1
    assert {why: _fallbacks(why) for why in before} == before


async def test_a_copy_keyed_by_a_timestamp_reads_its_own_rows_of_a_change_by_the_instant(_volume: Path) -> None:
    """Flips if the copy's own read of a change's rows by key (CopyFollower._copy_rows_of_keys, run for a table whose
    scope is in its rows only) compares the copy's timestamp text with the key's timestamp uncast: DuckDB's IN refuses
    VARCHAR against TIMESTAMPTZ (a Binder Error), so every pass failed and the copy never applied the change. Reports'
    result_snapshots_by_id is keyed by source_timestamp; its copy on a second replica stood current at the right epochs
    without ever answering (test_refresh_live::test_a_first_load_on_one_replica_reaches_the_others_copy, 2026-11-24).
    The key names the instant in another text form than the copy keeps (a space, ``+00``): it matches all the same."""
    world = _world(delta_files=False, key=("geo_id", "date_created"))
    l3, log, lock, backend, follower = world
    rows = [_row("VA", i, 10 + i) for i in range(5)] + [_row("IL", 10 + i, 20 + i) for i in range(5)]
    l3.insert(rows)
    log.commit([(str(row["geo_id"]), row["date_created"].isoformat()) for row in rows])
    await follower.warm()
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    l3.update(("VA", 1), votes=88)
    log.commit([("1", "2026-11-03 21:45:00+00")])  # type: ignore[list-item]
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert follower.status().failures == 0


async def test_a_copy_keyed_by_a_timestamp_merges_a_files_upsert_onto_the_row_it_holds(_volume: Path) -> None:
    """Flips if the copy's read of the rows it holds of a file's keys (the row an upsert that left columns out is
    merged onto, decision 19) compares the copy's timestamp text with the key's timestamp uncast: DuckDB's IN refuses
    VARCHAR against TIMESTAMPTZ (a Binder Error), so the pass fails and the change is never applied. Applied, the copy
    keeps the columns the write left out."""
    key = ("geo_id", "date_created")
    world = _world(key=key)
    l3, log, lock, backend, follower = world
    rows = [_row("VA", i, 10 + i) for i in range(3)]
    l3.insert(rows)
    log.commit([(str(row["geo_id"]), row["date_created"].isoformat()) for row in rows])
    await follower.warm()
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    l3.statements = 0
    # the write set votes alone: the copy keeps the row's state and note
    delta = TableDelta(name=_TABLE, types=_TYPES, key=key)
    delta.rows([{"state": None, "geo_id": 1, "votes": 77, "note": None, "date_created": _BORN}], key + ("votes",))
    name = write_delta_file(_volume, delta, "w1")
    l3.update(("VA", 1), votes=77)
    # the key as the file names it (TableDelta's text of an instant)
    log.commit([("1", "2026-11-03T21:45:00.000000+00:00")], delta_file=name)  # type: ignore[list-item]
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_key_left_out_of_a_change_is_staged_again_from_its_files_next_pass_with_no_l3_read(
    _volume: Path,
) -> None:
    """Flips if a key a pass leaves out (its scope moved while the pass read) is read from L3 next pass, or if its
    epochs are applied out of order or one is lost: the next pass stages it again from the copy's row and each of its
    epochs' files in order. Here the second epoch sets the note alone, so applying only the newest, or the two in the
    wrong order, leaves a value L3 does not hold."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    first = _save(
        _volume,
        "w1",
        ("rows", [_row("VA", 1, 40, None, _LATER), _row("IL", 2, 50, None, _LATER)], ["state", "geo_id", "votes"]),
    )
    l3.update(("VA", 1), votes=40)
    l3.update(("IL", 2), votes=50)
    log.commit([("VA", 1), ("IL", 2)], delta_file=first)
    lock.commit("state:VA", "state:IL")
    settled_va = [row for row in _copy(backend) if row[0] == "VA"]

    def moves() -> None:
        # between the pass's two reads of the stamp, another load commits VA: its own file, setting the note alone
        second = _save(_volume, "w2", ("rows", [_row("VA", 1, 0, "late", _LATER)], ["state", "geo_id", "note"]))
        l3.update(("VA", 1), note="late")
        log.commit([("VA", 1)], delta_file=second)
        lock.commit("state:VA")

    lock.on_read = (lock.reads + 2, moves)
    assert await follower.catch_up()
    stamp = follower.stamp
    assert isinstance(stamp, PartialStamp) and "state:VA" in stamp.held
    assert [row for row in _copy(backend) if row[0] == "VA"] == settled_va
    assert _instants(row for row in _copy(backend) if row[0] == "IL") == _instants(
        row for row in l3.held() if row[0] == "IL"
    )
    lock.on_read = None
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    with backend.read_snapshot() as cursor:
        assert cursor.execute(
            f"SELECT votes, note FROM {_TABLE} WHERE state = 'VA' AND geo_id = 1"  # noqa: S608
        ).fetchone() == (40, "late")
    assert l3.statements == 0
    assert follower.stamp.epochs == lock.epochs


def _kept_said(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """what each pass's line on the stages it kept beside the copy said (:meth:`CopyFollower._leave_out`)."""
    return [
        getattr(record, "extra_data", {})
        for record in caplog.records
        if record.getMessage().startswith("copy follower left scopes out of a change")
    ]


def _stage_rows_and_keys(backend: DuckDBBackend) -> tuple[int, int]:
    """the rows the table's rows stage holds, and its distinct keys."""
    stage = f"{STAGE_PREFIX}{_TABLE}__rows"
    with backend.read_snapshot() as cursor:
        held = cursor.execute(
            f'SELECT count(*), count(DISTINCT (state, geo_id)) FROM "{stage}"'  # noqa: S608
        ).fetchone()
    assert held is not None
    return int(held[0]), int(held[1])


def _va_load(volume: Path, l3: _L3, log: _Log, lock: _Scopes, write: str, keys: int) -> None:
    """a load setting the note of VA's ``keys`` keys from 100: its own file, one record, L3 as it merged it."""
    rows = [_row("VA", 100 + i, 40, write, _LATER) for i in range(keys)]
    name = _save(volume, write, ("rows", rows, ["state", "geo_id", "note"]))
    l3.insert(rows)
    log.commit([("VA", 100 + i) for i in range(keys)], delta_file=name)
    lock.commit("state:VA")


@pytest.mark.parametrize("keys", [6, 3_000])
async def test_a_kept_stage_topped_up_pass_after_pass_holds_each_key_once_and_each_epoch_of_it_once(
    _volume: Path, caplog: pytest.LogCaptureFixture, keys: int
) -> None:
    """Flips if a stage kept beside the copy (its scope moved while a pass read) holds a key again each time a pass tops
    it up: each top-up merges a key heard again from every epoch staged (:func:`taken_of`), and its keys were added to
    the stage's keys and scopes beside the ones already there, so three passes of one moving state held 3,000 keys as
    9,000 scope rows and 18,000 keys at epochs (2026-12-18), counted against :data:`KEPT_STAGE_ROWS` as if they were
    that many keys. Here VA's keys are loaded again while each of three passes reads, so each pass keeps VA's stage and
    tops it up with the epoch before: after each, the kept stage holds each key once (its rows, its scope rows) and each
    key at each epoch it was staged from once; then the copy is L3's, with no L3 read. Two sizes: one on the loop, one
    past ``INLINE_KEYS`` in the copy's worker."""
    world = _world(page_size=5_000)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    caplog.set_level(logging.INFO, logger="threetears.core.collections")
    _va_load(_volume, l3, log, lock, "w1", keys)
    loads = iter(range(2, 5))

    def moves() -> None:
        _va_load(_volume, l3, log, lock, f"w{next(loads)}", keys)

    for done in range(1, 4):
        caplog.clear()
        lock.on_read = (lock.reads + 2, moves)
        # nothing applies: VA's every key is left out
        await follower.catch_up()
        (said,) = _kept_said(caplog)
        assert said["kept_whole"] == [_TABLE], said
        assert said["kept_keys"] == {_TABLE: keys * done}, (
            f"pass {done}: each key at each of {done} epochs once: {said}"
        )
        assert said["kept_rows"] == {_TABLE: keys}, f"pass {done}: each key once: {said}"
        assert _stage_rows_and_keys(backend) == (keys, keys), f"pass {done}"
    lock.on_read = None
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 0
    assert follower.stamp.epochs == lock.epochs


async def test_a_kept_stage_of_keys_changed_at_two_epochs_carries_its_keys_not_its_epochs(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a kept stage's carry counts each key once an epoch it was staged from: ``KEPT_STAGE_ROWS`` is the keys
    staged since the stage last applied whole, and a backlog's keys each changed by two loads counted twice (the
    held-cap test's 1,320,010 for 1,100,010 keys, 2026-12-18), so a stage under the bound was put back. Six keys of VA,
    each changed by two loads, stay moving under a bound of 8: twelve keys at epochs, six keys, kept."""
    monkeypatch.setattr(copy_follower, "KEPT_STAGE_ROWS", 8)
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    caplog.set_level(logging.INFO, logger="threetears.core.collections")
    _va_load(_volume, l3, log, lock, "w1", 6)
    _va_load(_volume, l3, log, lock, "w2", 6)
    lock.on_read = (lock.reads + 2, lambda: _va_load(_volume, l3, log, lock, "w3", 6))
    await follower.catch_up()
    (said,) = _kept_said(caplog)
    assert said["kept_whole"] == [_TABLE] and said["put_back_keys"] == {}, said
    assert (said["kept_rows"], said["kept_keys"]) == ({_TABLE: 6}, {_TABLE: 12}), said
    lock.on_read = None
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 0


#: the first geo_id of the held kept stage's keys (past the warmed rows')
_HELD_FROM = 1_000
#: the worker jobs a pass hands the stage to by design, to look keys up in it: the take (a key at an epoch staged
#: already is not read again) and a moved scope's keys found among those staged
_STAGE_LOOKUPS = frozenset({"taken_job", "leaving_keys_job"})


def _held_va(volume: Path, l3: _L3, keys: int) -> str:
    """VA's ``keys`` keys from :data:`_HELD_FROM` loaded in one commit: its file and L3's rows as Arrow (no Python row a
    key). Blocking: run it on a thread."""
    rows = pa.table(
        {
            "state": pa.array(["VA"] * keys, pa.string()),
            "geo_id": pa.array(range(_HELD_FROM, _HELD_FROM + keys), pa.int64()),
            "votes": pa.array(range(keys), pa.int64()),
            "note": pa.array(["held"] * keys, pa.string()),
            "date_created": pa.array([_LATER] * keys, pa.timestamp("us", tz="UTC")),
        }
    )
    name = _save_arrow(volume, f"held{keys}", rows, list(_NAMES))
    l3.db.register("_held", rows)
    try:
        l3.db.execute(f"INSERT INTO {_TABLE} ({', '.join(_NAMES)}) SELECT {', '.join(_NAMES)} FROM _held")  # noqa: S608
    finally:
        l3.db.unregister("_held")
    return name


def _top_up(volume: Path, l3: _L3, log: _Log, lock: _Scopes, write: str, keys: int) -> None:
    """a load setting the note of the held stage's first ``keys`` keys: its own file, keys unknown (one record past the
    record cap), L3 as it merged it."""
    rows = pa.table(
        {
            "state": pa.array(["VA"] * keys, pa.string()),
            "geo_id": pa.array(range(_HELD_FROM, _HELD_FROM + keys), pa.int64()),
            "note": pa.array([write] * keys, pa.string()),
        }
    )
    name = _save_arrow(volume, write, rows, ["state", "geo_id", "note"])
    l3.db.execute(
        f"UPDATE {_TABLE} SET note = ? WHERE state = 'VA' AND geo_id >= ? AND geo_id < ?",  # noqa: S608
        [write, _HELD_FROM, _HELD_FROM + keys],
    )
    log.too_large(name, scopes=["state:VA"])
    lock.commit("state:VA")


@pytest.mark.parametrize("held", [100_000, 1_000_000])
async def test_a_kept_stage_topped_up_costs_the_change_not_the_stage(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, held: int
) -> None:
    """Flips if a pass topping up a kept stage works its bookkeeping out again whole (every key at every epoch and every
    scope row it holds, joined and made distinct in the copy's worker each pass: cost grew with the stage, 1,000,000
    rows a pass for a load of 5,000), or adds again what the stage holds. A stage of ``held`` keys of VA kept beside the
    copy (VA moves while each pass reads) is topped up by a load of 5,000 of its keys a pass: each pass stages 5,000
    rows, adds 5,000 keys at their new epoch to the stage and no scope row, and the stage holds each key once and each
    key at each epoch once; then the copy is L3's, with no L3 read."""
    changed = 5_000
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 2 * held)
    monkeypatch.setattr(copy_follower, "KEPT_STAGE_ROWS", 2 * held)
    world = _world(page_size=50_000)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    name = await asyncio.to_thread(_held_va, _volume, l3, held)
    log.too_large(name, scopes=["state:VA"])
    lock.commit("state:VA")
    loads = iter(range(1, 5))

    def moves() -> None:
        _top_up(_volume, l3, log, lock, f"top{next(loads)}", changed)

    staged_rows: list[int] = []
    stage_rows = backend.stage_rows

    def counted(stage: str, table: str, rows: Any, key: Sequence[str], **kwargs: Any) -> int:
        staged_rows.append(rows.num_rows)
        return int(stage_rows(stage, table, rows, key, **kwargs))

    monkeypatch.setattr(backend, "stage_rows", counted)
    # each job's hand-off to the copy's worker this pass: its name and the bytes it was given
    handed: list[tuple[str, int]] = []
    run = _WORKERS.run

    async def handing(job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        handed.append((job.__name__, sum(len(arg) for arg in args if isinstance(arg, bytes | bytearray))))
        return await run(job, *args, inline=inline)

    monkeypatch.setattr(_WORKERS, "run", handing)
    caplog.set_level(logging.INFO, logger="threetears.core.collections")
    kept: list[tuple[int, int]] = []
    per_pass: list[int] = []
    largest: list[dict[str, int]] = []
    for _ in range(3):
        caplog.clear()
        staged_rows.clear()
        handed.clear()
        lock.on_read = (lock.reads + 2, moves)
        # nothing applies: VA's every key is left out
        await follower.catch_up()
        (said,) = _kept_said(caplog)
        kept.append((said["kept_keys"][_TABLE], said["kept_rows"][_TABLE]))
        per_pass.append(sum(staged_rows))
        jobs: dict[str, int] = {}
        for job, size in handed:
            jobs[job] = max(jobs.get(job, 0), size)
        largest.append(jobs)
    lock.on_read = None

    # the first pass stages the held keys; each top-up after stages the change alone
    assert per_pass == [held, changed, changed], per_pass
    # each key at each epoch once: the held keys at their load, the changed ones at each top-up since; each key once
    assert kept == [(held, held), (held + changed, held), (held + 2 * changed, held)], kept
    # what a top-up hands the copy's worker is the change's size, whatever the stage holds: the take's lookup of the
    # stage's keys (taken_job) and the moved scope's keys found in the stage (leaving_keys_job) are its only lookups of
    # the stage, by key; nothing works the stage's bookkeeping out again (500 bytes a key changed: the merge's keys,
    # rows and plan of a key at its three epochs are under 100)
    for jobs in largest[1:]:
        over = {job: size for job, size in jobs.items() if job not in _STAGE_LOOKUPS and size > 500 * changed}
        assert not over, f"a top-up handed the worker the stage's size: {over} (held {held})"
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_commit_too_big_to_list_is_applied_whole_from_its_file_reading_neither_l3_nor_the_notes(
    _volume: Path,
) -> None:
    """Flips if a keys-unknown commit whose record names its file is named from the change notes, or any of its rows
    read from L3: the notes expire, which left a restarted copy behind on 2026-11-23, and L3 is what election night
    could not carry. Every row and delete marker of the file is applied, merged onto the copy's rows (decision 21)."""
    notes = _Notes()
    world = _world(notes=notes)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    updated, inserted = _row("VA", 1, 99, None, _LATER), _row("IL", 700, 7, "new", _LATER)
    name = _save(
        _volume,
        "big",
        ("rows", [updated], ["state", "geo_id", "votes"]),
        ("rows", [inserted], list(_NAMES)),
        ("deletes", [("VA", 4), ("IL", 0)], ()),
    )
    l3.update(("VA", 1), votes=99)
    l3.insert([inserted])
    l3.delete(("VA", 4))
    l3.delete(("IL", 0))
    log.too_large(name)
    lock.commit("state:VA", "state:IL")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert (l3.statements, notes.asked) == (0, 0)
    assert follower.status().behind == {}
    assert follower.stamp.epochs == lock.epochs


async def test_a_lost_file_of_a_commit_too_big_to_list_naming_its_states_reads_neither_l3_nor_the_notes(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy, finding the file of a keys-unknown commit whose record names its states lost, reads those
    states (or the notes' keys) from L3 itself: only the writer recovers such a commit (decision 31), once; every copy
    reads nothing, holds the table, and waits for the writer."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    notes = _Notes([("VA", "1")])
    world = _world(notes=notes)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    held = _copy(backend)
    l3.update(("VA", 1), votes=71)
    lost = f"{_TABLE}/lost-big.arrow"
    log.too_large(lost, scopes=["state:VA"])
    lock.commit("state:VA")

    await follower.catch_up()

    assert (l3.statements, notes.asked) == (0, 0), "a copy reads neither L3 nor the notes for a lost file"
    assert _copy(backend) == held
    assert lost in follower.status().waiting_for_file[_TABLE]


def _told_wanted() -> tuple[CollectionRegistry, list[WantedFile]]:
    """a registry, and every delta file it tells the copies of the table it could not apply, in order: told to a cache
    of its own that waits for files beside the copy's."""
    registry = CollectionRegistry()
    told: list[WantedFile] = []
    registry.register_derived_cache(
        _TABLE,
        on_row=lambda _message: None,
        on_table_dropped=lambda: None,
        on_partition=lambda _prefix: None,
        on_file_wanted=told.append,
    )
    return registry, told


async def test_a_lost_file_of_a_commit_too_big_to_list_reaches_the_copy_with_the_states_its_record_names(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the states a keys-unknown record names its commit touched (decision 31) are dropped on the way to the
    copy's wait for its lost file: a copy whose file the current full covers could then load only the whole table, not
    the touched states' parts (decision 54 (c)). The registry tells them with the file, and the wait holds them."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    registry, told = _told_wanted()
    world = _world(notes=_Notes(), registry=registry)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    lost = f"{_TABLE}/lost-big.arrow"
    log.too_large(lost, scopes=["state:IL", "state:VA", EVERY_STATE_NAMED])
    lock.commit("state:VA", "state:IL")

    await follower.catch_up()

    assert [(file.file, file.keys_unknown, file.scopes) for file in told] == [(lost, True, ("state:IL", "state:VA"))]
    assert "its commit touched state:IL, state:VA" in follower.status().waiting_for_file[_TABLE]
    assert l3.statements == 0
    follower.stop()


async def test_a_lost_files_states_not_marked_complete_reach_the_copy_as_none(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a record naming its states without the mark that they are every state its commit wrote
    (EVERY_STATE_NAMED, read off its file's rows) is told to the copy with them: such a record (an older writer's, a
    table declaring no state scope) may name a strict subset, and a copy reloading only those states from the full
    would keep the old rows of the rest (decision 54 (c)). It is told with none, so the copy reloads the whole table."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    registry, told = _told_wanted()
    world = _world(notes=_Notes(), registry=registry)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    lost = f"{_TABLE}/lost-unmarked.arrow"
    log.too_large(lost, scopes=["state:VA"])
    lock.commit("state:VA", "state:IL")

    await follower.catch_up()

    assert [(file.file, file.keys_unknown, file.scopes) for file in told] == [(lost, True, None)]
    assert "touched" not in follower.status().waiting_for_file[_TABLE]
    follower.stop()


async def test_a_keyed_records_lost_file_holds_its_keys_and_a_loads_names_no_states(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a keyed record's lost file stops holding the keys heard at its epoch (what the file brings once it
    reads), or a record that lists its rows or prefixes is told with states: only a commit too big to list names them
    (decision 31). A load's lost file is told with its prefixes' reach and no states."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    registry, told = _told_wanted()
    world = _world(registry=registry)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    keyed = f"{_TABLE}/lost.arrow"
    log.commit([("VA", 1)], delta_file=keyed)
    lock.commit("state:VA")
    await follower.catch_up()
    status = follower.status()
    assert keyed in status.waiting_for_file[_TABLE] and "touched" not in status.waiting_for_file[_TABLE]
    assert status.pending[_TABLE] == 1, "the key heard at the epoch is held for the file"
    assert told == [], "a keyed record's file is found missing by the copy's pass, not told by the registry"
    follower.stop()

    registry, told = _told_wanted()
    world = _world(registry=registry)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    loaded = f"{_TABLE}/lost-load.arrow"
    await log.advance_with_change(_TABLE, None, prefixes=[{"state": "VA"}], delta_file=loaded)
    lock.commit("state:VA")
    await follower.catch_up()
    assert [(file.file, file.keys_unknown, file.scopes) for file in told] == [(loaded, False, None)]
    assert "touched" not in follower.status().waiting_for_file[_TABLE]
    assert l3.statements == 0
    follower.stop()


async def test_lost_files_of_commits_too_big_to_list_carry_their_states_to_the_full_the_table_waits_for(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a lost file's states are dropped once the table waits for a full holding its change (decision 28's
    recovery, or ``covered``: a fold that deletes took the file, decision 54): that full must know which states' parts
    it reaches (decision 54 (c)). A second lost file's states join the first's; one whose record names none makes the
    full the whole table's."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    asked: list[str] = []

    async def covered(table: str, file: str, epoch: str) -> str:
        asked.append(file)
        return "covered"

    followed = [FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)]
    world = _world(notes=_Notes(), recreate=covered, fulls=VolumeFulls(_volume, followed, poll_seconds=0.01))
    l3, log, lock, backend, follower = world
    await _warmed(world)
    try:
        log.too_large(f"{_TABLE}/a.arrow", scopes=["state:VA", EVERY_STATE_NAMED])
        lock.commit("state:VA")
        await follower.catch_up()
        assert follower.status().full_reach == {_TABLE: ("state:VA",)}
        await asyncio.wait_for(_until(lambda: f"{_TABLE}/a.arrow" in asked), timeout=_HANG_SECONDS)
        await asyncio.wait_for(
            _until(lambda: "file_covered" in follower.status().waiting_for_full.get(_TABLE, "")), timeout=_HANG_SECONDS
        )
        # once a look found no full, the status still says what the table waits for: a status read a poll late lost
        # it (8 of 54 runs on the pool, 2026-11-25)
        await asyncio.wait_for(
            _until(lambda: "no full on the volume" in follower.status().waiting_for_full.get(_TABLE, "")),
            timeout=_HANG_SECONDS,
        )
        assert "file_covered" in follower.status().waiting_for_full[_TABLE]
        assert follower.status().full_reach == {_TABLE: ("state:VA",)}, "the writer's covered answer keeps them"

        log.too_large(f"{_TABLE}/b.arrow", scopes=["state:IL", EVERY_STATE_NAMED])
        lock.commit("state:IL")
        await follower.catch_up()
        assert follower.status().full_reach == {_TABLE: ("state:IL", "state:VA")}

        log.too_large(f"{_TABLE}/c.arrow")
        lock.commit("state:IL")
        await follower.catch_up()
        assert _TABLE in follower.status().waiting_for_full
        assert follower.status().full_reach == {}, "a change of unknown states needs the whole table's full"
        assert l3.statements == 0
    finally:
        follower.stop()


async def test_a_commit_of_several_records_naming_one_file_is_applied_once(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a key heard at two records of one commit (each record of a commit names its one file) has the file
    read, or its changes applied, once per record: the commit would be replayed over itself, a pass's work doubled.
    The file is read once, and each change of it applied once."""
    here = _HereWorkers()
    world = _world(workers=here)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    name = _save(
        _volume,
        "runs",
        ("rows", [_row("VA", 1, 51, None, _LATER), _row("VA", 2, 52, None, _LATER)], ["state", "geo_id", "votes"]),
        ("rows", [_row("VA", 1, 0, "again", _LATER)], ["state", "geo_id", "note"]),
    )
    l3.update(("VA", 1), votes=51, note="again")
    l3.update(("VA", 2), votes=52)
    # the commit's rows in two runs, each its own record naming the one file, as the writer names them; VA 1 is in both
    log.commit([("VA", 1)], delta_file=name, part=(0, 2))
    log.commit([("VA", 1), ("VA", 2)], delta_file=name, part=(1, 2), part_from=log.count)
    lock.commit("state:VA")
    reads: list[Path] = []
    merges: list[Any] = []
    heard: list[int] = []
    held = copy_key_work.held_files_job

    @functools.wraps(held)
    def counted_held(*args: Any) -> Any:
        answer = held(*args)
        heard.append(copy_key_work.from_ipc(answer[0]).num_rows)
        return answer

    monkeypatch.setattr(copy_follower, "held_files_job", counted_held)
    read = delta_files.read_delta_table

    def counted_read(path: Path, **checks: Any) -> Any:
        reads.append(path)
        return read(path, **checks)

    class CountedRows(delta_files.HeldDeltaRows):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            merges.append(self)

    # the merge's own module: it runs in the copy's worker, here on the caller's thread so its reads are seen
    monkeypatch.setattr(copy_key_work, "read_delta_table", counted_read)
    monkeypatch.setattr(copy_key_work, "HeldDeltaRows", CountedRows)

    assert await follower.catch_up()
    assert "merged_job" in here.jobs

    assert await _same_now(backend, l3)
    assert l3.statements == 0
    assert len(reads) == 1
    assert sum(merge.applied for merge in merges) == 3, "VA 1's two changes and VA 2's one, each once"
    # each record heard its own keys from the file at its epoch: VA 1 at both, VA 2 at the second; never the file's
    # every key once a record (4)
    assert sum(heard) == 3, heard


def _listed(keys: Sequence[tuple[str, int]]) -> bytes:
    """a record's listed keys as the copy hands them to its worker (``_records_keys``: text by position, IPC)."""
    return copy_key_work.ipc_bytes(text_key_batch([[state, str(geo)] for state, geo in keys]))


def _heard_of_runs(
    volume: Path, name: str, runs: Sequence[Sequence[tuple[str, int]]], *, shared: bool = True
) -> tuple[Any, int, str | None]:
    """the worker's read of one file named by ``runs``' records (epochs inc:1, inc:2, ...), each listing its run."""
    files = tuple((name, f"inc:{at + 1}", (), None) for at in range(len(runs)))
    blob, read, why, _ = as_the_pool(
        copy_key_work.held_files_job,
        _TABLE,
        _KEY,
        frozenset(),
        str(volume),
        files,
        None,
        None,
        None,
        None,
        tuple(_listed(run) for run in runs),
        (shared,) * len(runs),
    )
    heard = copy_key_work.from_ipc(blob)
    return heard, read, why


def _keys_and_epochs(heard: Any) -> list[tuple[str, str, str]]:
    return sorted(zip(*(heard.column(column).to_pylist() for column in (*_KEY, "__epoch")), strict=True))


@pytest.mark.parametrize("keys", [6, 9_000])
def test_a_split_commits_records_each_hear_only_their_own_keys_from_its_file(_volume: Path, keys: int) -> None:
    """Flips if a record of a commit split into runs (each naming the commit's one file, ``part`` of several) hears
    every key of the file at its epoch: a commit of N keys in R records was heard R x N times, staged that many rows
    (a 100,000-key commit in ~25 records: 250,000, then 750,000 and 1,500,000 rows of 100,000 keys, 2026-12-18). Each
    key is heard once, at the epoch of the record that lists it."""
    rows = [_row("VA", geo, geo) for geo in range(keys)]
    name = _save(_volume, "split", ("rows", rows, ["state", "geo_id", "votes"]))
    every = [("VA", geo) for geo in range(keys)]
    runs = [every[0 : keys // 3], every[keys // 3 : 2 * keys // 3], every[2 * keys // 3 :]]
    heard, read, why = _heard_of_runs(_volume, name, runs)
    assert (read, why) == (3, None)
    assert heard.num_rows == keys, f"{heard.num_rows} keys heard of a commit of {keys}"
    expected = sorted((state, str(geo), f"inc:{at + 1}") for at, run in enumerate(runs) for state, geo in run)
    assert _keys_and_epochs(heard) == expected


def test_a_split_commits_file_is_read_once_for_all_its_records(_volume: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the worker reads a file once a record of its commit rather than once a read: three records naming
    the one file read it three times."""
    name = _save(_volume, "split", ("rows", [_row("VA", geo, geo) for geo in range(6)], ["state", "geo_id", "votes"]))
    reads: list[Path] = []
    read = read_delta_file_keys

    def counted(path: Path, **checks: Any) -> Any:
        reads.append(path)
        return read(path, **checks)

    monkeypatch.setattr(copy_key_work, "read_delta_file_keys", counted)
    _heard_of_runs(_volume, name, [[("VA", 0), ("VA", 1)], [("VA", 2), ("VA", 3)], [("VA", 4), ("VA", 5)]])
    assert len(reads) == 1


def test_a_split_commits_delete_is_heard_at_the_record_listing_it(_volume: Path) -> None:
    """Flips if a delete inside a commit split into runs is heard at another record's epoch, or twice: VA 2's delete is
    listed by the second record alone, VA 1's update by the first."""
    name = _save(
        _volume, "split", ("rows", [_row("VA", 1, 11)], ["state", "geo_id", "votes"]), ("deletes", [("VA", 2)], ())
    )
    heard, read, why = _heard_of_runs(_volume, name, [[("VA", 1)], [("VA", 2)]])
    assert (read, why) == (2, None)
    assert _keys_and_epochs(heard) == [("VA", "1", "inc:1"), ("VA", "2", "inc:2")]


def test_a_single_record_commit_and_a_keys_unknown_record_hear_their_whole_file(_volume: Path) -> None:
    """Flips if a commit of one record (``part`` (0, 1)) or a commit too big to list (keys unknown: no listed keys)
    hears less than its file: their file is their keys' only full source, taken whole as before."""
    name = _save(_volume, "one", ("rows", [_row("VA", geo, geo) for geo in range(4)], ["state", "geo_id", "votes"]))
    heard, read, why = _heard_of_runs(_volume, name, [[("VA", geo) for geo in range(4)]], shared=False)
    assert (read, why, heard.num_rows) == (1, None, 4)
    blob, read, why, _ = as_the_pool(
        copy_key_work.held_files_job,
        _TABLE,
        _KEY,
        frozenset(),
        str(_volume),
        ((name, "inc:1", (), None),),
        None,
        None,
        None,
        None,
        (None,),
        (False,),
    )
    unknown = copy_key_work.from_ipc(blob)
    assert (read, why, unknown.num_rows) == (1, None, 4)


def test_a_split_commits_record_listing_a_key_its_file_lacks_still_waits(_volume: Path) -> None:
    """Flips if hearing a split commit's own keys hides a file short of its record: the record lists VA 9, the file
    holds no change of it, and the read stops there for the writer to recreate the file (``key_not_in_file``)."""
    name = _save(_volume, "short", ("rows", [_row("VA", 1, 11)], ["state", "geo_id", "votes"]))
    heard, read, why = _heard_of_runs(_volume, name, [[("VA", 1)], [("VA", 9)]])
    assert (read, why) == (1, "key_not_in_file")
    assert _keys_and_epochs(heard) == [("VA", "1", "inc:1")]


def _whole_work(table: str = _TABLE) -> float:
    """every whole read and whole reload of ``table`` the process counted (``copy_follower_whole_reads_total``,
    ``collection_whole_reloads_total``), whatever the why."""
    total = 0.0
    for metric in REGISTRY.collect():
        if metric.name not in ("copy_follower_whole_reads", "collection_whole_reloads"):
            continue
        for sample in metric.samples:
            if sample.name.endswith("_total") and sample.labels.get("table") == table:
                total += sample.value
    return total


def _resets_from_file() -> float:
    return REGISTRY.get_sample_value("copy_follower_resets_from_file_total", {"table": _TABLE}) or 0.0


def _held_files(
    volume: Path,
    files: Sequence[tuple[str, str, tuple[str, ...], tuple[str, ...] | None]],
    listed: Sequence[bytes | None],
    shared: Sequence[int],
    states: tuple[str, str | None, str] | None = None,
) -> tuple[Any, int, str | None, Any]:
    """the worker's read of ``files`` (each a file, its epoch, the states left in it, those taken alone), as the pool
    runs it."""
    blob, read, why, left = as_the_pool(
        copy_key_work.held_files_job,
        _TABLE,
        _KEY,
        frozenset(),
        str(volume),
        tuple(files),
        None,
        None,
        None,
        states,
        tuple(listed),
        tuple(shared),
    )
    return copy_key_work.from_ipc(blob), read, why, left


def test_a_read_of_several_files_holds_one_files_keys_at_a_time(_volume: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the worker's read keeps every file's keys it read until the read ends (a take of many files held them
    all at once): only the last file read is kept, for the next record of its commit (a commit's records are adjacent).
    A, A, B reads A once and B once; A, B, A reads A again, since B's read let A go."""
    one = _save(_volume, "one", ("rows", [_row("VA", 1, 1)], ["state", "geo_id", "votes"]))
    two = _save(_volume, "two", ("rows", [_row("VA", 2, 2)], ["state", "geo_id", "votes"]))
    reads: list[str] = []
    read = read_delta_file_keys

    def counted(path: Path, **checks: Any) -> Any:
        reads.append(path.name)
        return read(path, **checks)

    monkeypatch.setattr(copy_key_work, "read_delta_file_keys", counted)
    for order in ((one, one, two), (one, two, one)):
        reads.clear()
        files = [(name, f"inc:{at + 1}", (), None) for at, name in enumerate(order)]
        _, read_count, why, _ = _held_files(_volume, files, [None] * 3, [0] * 3)
        assert (read_count, why) == (3, None)
        held_one_at_a_time = [Path(name).name for at, name in enumerate(order) if not at or order[at - 1] != name]
        assert reads == held_one_at_a_time, (order, reads)


def test_a_split_commits_file_is_read_for_its_states_once_for_all_its_records(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a commit split into records, read for a table whose state is judged from its rows with a state left in
    the file (a write holds IL), has its file's states read once a record: three records read it three times. Read once,
    each record keeps its own VA keys and leaves IL's in the file."""
    rows = [_row("VA", geo, geo) for geo in range(3)] + [_row("IL", geo, geo) for geo in range(3)]
    name = _save(_volume, "split", ("rows", rows, ["state", "geo_id", "votes"]))
    runs = [[("VA", 0), ("IL", 0)], [("VA", 1), ("IL", 1)], [("VA", 2), ("IL", 2)]]
    reads: list[Path] = []
    read = delta_files.read_delta_file_key_scopes

    def counted(path: Path, **checks: Any) -> Any:
        reads.append(path)
        return read(path, **checks)

    monkeypatch.setattr(copy_key_work, "read_delta_file_key_scopes", counted)
    files = [(name, f"inc:{at + 1}", ("state:IL",), None) for at in range(3)]
    heard, read_count, why, left = _held_files(
        _volume, files, [_listed(run) for run in runs], [1] * 3, ("state", None, "state:")
    )
    assert (read_count, why) == (3, None)
    assert len(reads) == 1, f"the file's states read {len(reads)} times"
    assert _keys_and_epochs(heard) == [("VA", str(at), f"inc:{at + 1}") for at in range(3)]
    assert list(left) == [(("state:IL",), 1)] * 3


@pytest.mark.parametrize("keys", [6, 9_000])
async def test_a_split_prefix_runs_file_is_heard_once_at_its_last_records_epoch(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, keys: int
) -> None:
    """Flips if each record of a whole-table change split into prefix runs (each naming the commit's one file, ``part``
    of several, listing no key) hears every key of the file at its own epoch: a load replacing VA in three runs was
    heard three times, staged three times over (as a split commit of rows was, 2026-12-18). The file is heard once, at
    the last record's epoch (the write's), and the copy ends equal to L3 with no L3 read."""
    world = _world(page_size=5_000, workers=_HereWorkers())
    l3, log, lock, backend, follower = world
    await _warmed(world)
    rows = [_row("VA", 100 + geo, geo, "load", _LATER) for geo in range(keys)]
    name = _save(_volume, "load", ("rows", rows, list(_NAMES)))
    l3.insert(rows)
    runs = 3
    first: int | None = None
    for index in range(runs):
        token = await log.advance(_TABLE)
        log.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            whole_table=True,
            prefixes=[{"state": "VA", "geo_id": str(100 + index)}],
            delta_file=name,
            part=(index, runs),
            part_from=first,
        )
        first = first if first is not None else log.count
    lock.commit("state:VA")
    heard: list[list[tuple[str, str, str]]] = []
    held = copy_key_work.held_files_job

    @functools.wraps(held)
    def counted_held(*args: Any) -> Any:
        answer = held(*args)
        heard.append(_keys_and_epochs(copy_key_work.from_ipc(answer[0])))
        return answer

    monkeypatch.setattr(copy_follower, "held_files_job", counted_held)

    assert await follower.catch_up()

    every = [key for batch in heard for key in batch]
    assert len(every) == keys, f"{len(every)} keys heard of a file of {keys}"
    assert {epoch for _, _, epoch in every} == {f"inc:{log.count}"}
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_reset_naming_its_file_is_applied_from_it_with_no_reload_and_no_l3_statement(_volume: Path) -> None:
    """Flips if a copy meets a reset whose record names its delta file (the clear, the one empty prefix, then the three
    rows the reset's transaction wrote) and reloads the table whole, reads L3, keeps a row of the old table, keeps a
    change heard before the reset, or misses the commit after it (an update and a delete of the reset's own rows).
    Study of unknown keys, 2026-12-02, cause 2: a reset's record named no file and every copy reloaded the table."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    every = list(_NAMES)
    # a commit before the reset, heard in the same catch-up: the reset leaves nothing of it
    before = _save(_volume, "w1", ("rows", [_row("VA", 1, 99, "second")], every))
    l3.update(("VA", 1), votes=99, note="second")
    log.commit([("VA", 1)], delta_file=before)
    # the reset and its three rows, one transaction, one record naming its file
    cleared = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    cleared.clears_table()
    reset_rows = [
        _row("VA", 1, 5, "after", _LATER),
        _row("IL", 7, 6, "after", _LATER),
        _row("OH", 2, 8, "after", _LATER),
    ]
    cleared.rows(reset_rows, every)
    reset_file = write_delta_file(_volume, cleared, "w2")
    l3.db.execute(f"DELETE FROM {_TABLE}")  # noqa: S608
    l3.insert(reset_rows)
    log.count += 1
    reset = f"inc:{log.count}"
    log.records[reset] = EpochChange(
        table=_TABLE, token=reset, whole_table=True, reason=RESET_REASON, delta_file=reset_file
    )
    # a commit after it: one of the reset's rows updated, another deleted
    after = _save(_volume, "w3", ("rows", [_row("IL", 7, 60, "later", _LATER)], every), ("deletes", [("OH", 2)], ()))
    l3.update(("IL", 7), votes=60, note="later")
    l3.delete(("OH", 2))
    log.commit([("IL", 7), ("OH", 2)], delta_file=after)
    lock.commit("state:VA", "state:IL", "state:OH")
    whole_before, resets_before = _whole_work(), _resets_from_file()
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert sorted(row[:3] for row in _copy(backend)) == [("IL", 7, 60), ("VA", 1, 5)]
    assert l3.statements == 0, "nothing read from L3"
    assert _whole_work() == whole_before, "no whole read and no whole reload"
    assert _resets_from_file() == resets_before + 1


async def test_a_reset_naming_its_file_alone_empties_the_copy(_volume: Path) -> None:
    """Flips if a reset that wrote no row (its file the clear alone) leaves any row of the old table in the copy, or is
    answered by a reload."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    cleared = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    cleared.clears_table()
    reset_file = write_delta_file(_volume, cleared, "w1")
    l3.db.execute(f"DELETE FROM {_TABLE}")  # noqa: S608
    log.count += 1
    reset = f"inc:{log.count}"
    log.records[reset] = EpochChange(
        table=_TABLE, token=reset, whole_table=True, reason=RESET_REASON, delta_file=reset_file
    )
    lock.commit("state:VA", "state:IL")
    whole_before = _whole_work()
    assert await follower.catch_up()
    assert _copy(backend) == []
    assert l3.statements == 0
    assert _whole_work() == whole_before


#: the rows of the bounded-memory pass below: a tenth of the audit's 200,000, enough that a Python object a row stands
#: well clear of everything else a stage allocates
_BIG_ROWS = 20_000

#: the most Python memory (tracemalloc, numpy's arrays counted, Arrow's buffers not) a pass applying a 20,000-row
#: file's change may allocate at its peak, per row: the whole pass, the keys' hearing with the stage. Measured
#: 2026-11-23 (macOS arm64, Python 3.14), the stage alone: the old apply (the file's rows as dicts, its changes grouped
#: by key, the copy's rows as dicts, each key's row merged into a dict) 1,447 bytes a row; the Arrow apply 561 bytes a
#: row, all of it the stage's bookkeeping a key (the staged set, each key's scopes and epochs). The whole pass with
#: every key Arrow (decision 35): 210 bytes a row, numpy's position arrays. The bound sits between: a Python object a
#: key kept anywhere in the pass trips it.
_STAGE_BYTES_PER_ROW = 400


async def test_a_large_files_pass_builds_no_python_row_and_applies_it_exactly(_volume: Path) -> None:
    """Flips if a copy applies a delta file by turning its rows into Python objects (the old to_pylist, a dict a key:
    1,447 bytes of Python a row here; 450 MB at 200,000 rows of 15 text columns), or keeps a Python object a key heard
    or staged (a tuple and a set a key: 561 bytes a row; 210 now, the pass's numpy positions), or if the applied
    rows differ from L3's: half the rows updated with every column set, half with votes alone (note and date_created
    kept), every hundredth key deleted."""

    world = _world()
    l3, log, lock, backend, follower = world

    def born() -> None:
        rows = pa.table({"state": ["VA"] * _BIG_ROWS, "geo_id": list(range(_BIG_ROWS))})
        l3.db.register("born", rows)
        l3.db.execute(f"INSERT INTO {_TABLE} SELECT state, geo_id, geo_id, 'first', ? FROM born", [_BORN])  # noqa: S608
        l3.db.unregister("born")
        log.commit([("VA", i) for i in range(_BIG_ROWS)])

    half = _BIG_ROWS // 2

    def changed() -> None:
        full = [_row("VA", i, i + 1, "second", _LATER) for i in range(half)]
        votes = [_row("VA", i, i + 2, None, _LATER) for i in range(half, _BIG_ROWS)]
        gone = [("VA", i) for i in range(0, _BIG_ROWS, 100)]
        name = _save(
            _volume,
            "big",
            ("rows", full, list(_NAMES)),
            ("rows", votes, ["state", "geo_id", "votes"]),
            ("deletes", gone, ()),
        )
        l3.db.execute(
            f"UPDATE {_TABLE} SET votes = geo_id + 1, note = 'second', date_created = ? WHERE geo_id < ?",
            [_LATER, half],
        )  # noqa: S608
        l3.db.execute(f"UPDATE {_TABLE} SET votes = geo_id + 2 WHERE geo_id >= ?", [half])  # noqa: S608
        l3.db.execute(f"DELETE FROM {_TABLE} WHERE geo_id % 100 = 0")  # noqa: S608
        log.commit([("VA", i) for i in range(_BIG_ROWS)], delta_file=name)

    # the test's own setup, 20,000 rows of it, runs on a thread: its Python rows, delta file and L3 statements in one
    # turn are the setup's, never the copy's, and on the loop they reach toward the loop-stall guard's limit
    await asyncio.to_thread(born)
    await follower.warm()
    assert await follower.catch_up()
    l3.statements = 0
    await asyncio.to_thread(changed)
    lock.commit("state:VA")
    # the whole pass: the keys' hearing (one Arrow batch from the registry) with the stage
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        assert await follower.catch_up()
        peaks = [tracemalloc.get_traced_memory()[1]]
    finally:
        tracemalloc.stop()
    peak = max(peaks)
    assert peak / _BIG_ROWS < _STAGE_BYTES_PER_ROW, f"the pass allocated {peak / _BIG_ROWS:.0f} bytes of Python a row"
    assert l3.statements == 0
    assert await _same_now(backend, l3)


#: the audit's real size for a loop bound: a 200,000-row commit applied from its file
_LOOP_ROWS = 200_000


def _born(l3: Any, log: Any, keys: Sequence[tuple[Any, ...]]) -> None:
    """L3's ``_LOOP_ROWS`` rows of VA and the commit naming ``keys``: a test's own setup, run on a thread (on the loop
    its Python rows and record held one turn past the loop-stall guard's limit on a loaded pool host, 2026-11-25)."""
    born = pa.table({"state": ["VA"] * _LOOP_ROWS, "geo_id": list(range(_LOOP_ROWS))})
    l3.db.register("born", born)
    l3.db.execute(f"INSERT INTO {_TABLE} SELECT state, geo_id, geo_id, 'first', ? FROM born", [_BORN])  # noqa: S608
    l3.db.unregister("born")
    log.commit(keys)


#: the longest one turn of the loop may run (CPU time, turn_holds) while a pass applies a 200,000-row commit from its
#: file, the collector on (decision 35: a few ms, under the SDK watchdog's 50 ms stall alarm). Measured 2026-11-23
#: (macOS arm64, Python 3.14), the stage alone: with the file's changes grouped and each key merged on the loop, 125.6
#: ms; with the merge on a thread but a Python tuple and set a key heard (and the fake log's 400,000 record objects),
#: 211-375 ms turns, every one a full collection walking them. The whole pass, the keys' hearing with it: a row message,
#: a tuple and a set a key, 135 ms; every key Arrow (registry, follower and fixture), 0.9 ms
_LOOP_TURN_SECONDS = 0.010


# bounds its own time on the host (turn_holds): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_large_files_pass_holds_no_turn_of_the_loop_long(_volume: Path) -> None:
    """Flips if a pass applying a 200,000-row commit from its file holds one turn of the event loop past 10 ms, the
    collector on (decision 35): the keys heard a Python object each (a row message a key from the registry, a tuple and
    a set of epochs a key in the follower, each walked by every full collection), or the file's changes grouped and
    each key merged on the loop. The whole pass is timed, the keys' hearing with it: the registry hands the file's keys
    as one Arrow batch, the follower keeps them so, and the merge runs on a thread."""
    world = _world()
    l3, log, lock, backend, follower = world
    await asyncio.to_thread(lambda: _born(l3, log, [("VA", i) for i in range(_LOOP_ROWS)]))
    await follower.warm()
    assert await follower.catch_up()

    def changed() -> None:
        name = _save_arrow(_volume, "loop", _votes_plus_one(_LOOP_ROWS), ["state", "geo_id", "votes"])
        l3.db.execute(f"UPDATE {_TABLE} SET votes = geo_id + 1")  # noqa: S608
        log.commit([("VA", i) for i in range(_LOOP_ROWS)], delta_file=name)

    await asyncio.to_thread(changed)
    lock.commit("state:VA")
    with turn_holds() as holds:
        assert await follower.catch_up()
    longest = max(seconds for seconds, _ in holds)
    assert longest < _LOOP_TURN_SECONDS, f"a turn held the loop {longest * 1000:.1f} ms during the pass"
    assert await _same_now(backend, l3)


# bounds its own time on the host (turn_holds): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_large_pass_of_a_table_whose_scope_is_in_its_rows_stages_its_keys_off_the_loop(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass staging a table whose scope is in its rows alone (reports' snapshots and results, keyed by the
    race) works out its keys' scopes on the event loop: the copy's held rows beside the rows read, made distinct and
    matched to the page by Arrow kernels on the loop, held it 12.2 s in one page (``distinct_keys`` under
    ``_stage_keyed``), and the keys heard 24.3 s more (``_heard_batch`` under ``_drained``), in the local burst replay of
    2026-11-25. CPU belongs in a worker process: each runs in the copy's, and no turn holds the loop past 10 ms."""
    key = ("geo_id", "date_created")
    world = _world(key=key, page_size=_LOOP_ROWS)
    l3, log, lock, backend, follower = world
    instant = "2026-11-03T21:45:00.000000+00:00"  # the key's instant as a delta file names it
    await asyncio.to_thread(lambda: _born(l3, log, [(str(i), instant) for i in range(_LOOP_ROWS)]))
    await follower.warm()
    assert await follower.catch_up()

    def changed() -> None:
        delta = TableDelta(name=_TABLE, types=_TYPES, key=key)
        delta.arrow(
            pa.table(
                {
                    "state": pa.nulls(_LOOP_ROWS, pa.string()),
                    "geo_id": pa.array(range(_LOOP_ROWS), pa.int64()),
                    "votes": pa.array(range(1, _LOOP_ROWS + 1), pa.int64()),
                    "note": pa.nulls(_LOOP_ROWS, pa.string()),
                    "date_created": pa.repeat(pa.scalar(_BORN, _TYPES["date_created"]), _LOOP_ROWS),
                }
            ),
            [*key, "votes"],
        )
        name = write_delta_file(_volume, delta, "scoped")
        l3.db.execute(f"UPDATE {_TABLE} SET votes = geo_id + 1")  # noqa: S608
        log.commit([(str(i), instant) for i in range(_LOOP_ROWS)], delta_file=name)  # type: ignore[misc]

    await asyncio.to_thread(changed)
    lock.commit("state:VA")
    loop_thread = threading.get_ident()
    on_loop: list[str] = []
    # the public kernels the key work runs through, wherever it runs: distinct_keys (made distinct, matched) and
    # key_text_table (the keys heard, spelled as text). Seen here only when called in this process, on the loop
    distinct, texts = arrow_keys.distinct_keys, delta_files.key_text_table

    def watched_distinct(rows: Any, columns: Sequence[str]) -> Any:
        if threading.get_ident() == loop_thread:
            on_loop.append(f"distinct_keys of {rows.num_rows} rows")
        return distinct(rows, columns)

    def watched_texts(rows: Any, key: Sequence[str], instants: Any = frozenset()) -> Any:
        if threading.get_ident() == loop_thread:
            on_loop.append(f"key_text_table of {rows.num_rows} keys")
        return texts(rows, key, instants)

    monkeypatch.setattr(copy_key_work, "distinct_keys", watched_distinct)
    monkeypatch.setattr(copy_key_work, "key_text_table", watched_texts)
    l3.statements = 0
    with turn_holds() as holds:
        assert await follower.catch_up()
    assert on_loop == [], f"the pass ran its keys' Arrow work on the event loop: {on_loop}"
    assert {"heard_job", "held_scopes_job", "page_scopes_job"} <= set(_WORKERS.jobs), (
        f"the key work did not run in the copy's worker process: {_WORKERS.jobs}"
    )
    longest = max(seconds for seconds, _ in holds)
    assert longest < _LOOP_TURN_SECONDS, f"a turn held the loop {longest * 1000:.1f} ms during the pass"
    assert await _same_now(backend, l3)
    assert l3.statements == 0


#: the longest one turn of the loop may run (CPU time) while a table waiting for a 200,000-key commit too big to list
#: hears its file's keys, the collector on (decision 35). Measured 2026-11-23 (macOS arm64, Python 3.14): the file read
#: whole and every key heard in one turn, 255 ms; the reach read on a thread and the keys heard in runs of 2,000, 32 ms
#: (222 ms on the pool), all of it one collection of the collector the keys' new tuples set off; the keys kept as the
#: file's one Arrow batch, 0.8-0.9 ms at 200,000 keys
_WAIT_TURN_SECONDS = 0.010


# bounds its own time on the host (turn_holds): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_waited_for_commit_too_big_to_list_hears_its_keys_in_short_turns(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table waiting for a commit too big to list hears its file's keys in one turn of the loop once it
    reads (the audit's 337,000 keys, the copy answering nothing else meanwhile), or reads the file's rows on the loop:
    the reach is read on a thread, and the keys spelled and the states they name found in the copy's worker process.
    The change then applies whole, with no L3 statement."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    world = _world()
    l3, log, lock, backend, follower = world
    await asyncio.to_thread(lambda: _born(l3, log, [("VA", i) for i in range(_LOOP_ROWS)]))
    await follower.warm()
    assert await follower.catch_up()
    l3.statements = 0
    lost = f"{_TABLE}/big.arrow"
    log.too_large(lost)
    lock.commit("state:VA")
    await follower.catch_up()
    assert lost in follower.status().waiting_for_file[_TABLE]
    l3.db.execute(f"UPDATE {_TABLE} SET votes = geo_id + 1")  # noqa: S608
    staging = _volume / "staging"
    staging.mkdir()
    saved = await asyncio.to_thread(
        _save_arrow, staging, "big", _votes_plus_one(_LOOP_ROWS), ["state", "geo_id", "votes"]
    )
    assert saved == lost
    (_volume / lost).parent.mkdir(exist_ok=True)
    # the file's keys spelled in this process are seen here (key_text_table, under _heard_batch): on the loop they held
    # one turn 11.1 ms (past the bar, the pool host brooks-14th-mbp, 2026-11-25); they belong in the worker process
    loop_thread = threading.get_ident()
    on_loop: list[int] = []
    texts = delta_files.key_text_table

    def watched_texts(rows: Any, key: Sequence[str], instants: Any = ()) -> Any:
        if threading.get_ident() == loop_thread:
            on_loop.append(rows.num_rows)
        return texts(rows, key, instants)

    monkeypatch.setattr(copy_key_work, "key_text_table", watched_texts)
    # the states the file's keys name, found here (heard_scopes_of, under _files_named): on the loop they held one turn
    # 9.5 ms of the 10 ms bar (the pool host brooks-nas, 2026-12-24); they belong in the worker process
    named_on_loop: list[int] = []
    scopes_of = copy_key_work.heard_scopes_of

    def watched_scopes(prefix: str, column: Any) -> tuple[str, ...]:
        if threading.get_ident() == loop_thread:
            named_on_loop.append(len(column))
        return scopes_of(prefix, column)

    monkeypatch.setattr(copy_follower, "heard_scopes_of", watched_scopes)
    with turn_holds() as holds:
        # the writer's file lands whole under its name, as its rename lands it
        (staging / lost).replace(_volume / lost)
        await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert on_loop == [], f"the file's keys were spelled on the event loop: {on_loop}"
    assert "heard_job" in _WORKERS.jobs, (
        f"the file's keys were not spelled in the copy's worker process: {_WORKERS.jobs}"
    )
    assert named_on_loop == [], f"the states the file's keys name were found on the event loop: {named_on_loop}"
    assert "heard_scopes_job" in _WORKERS.jobs, (
        f"the states the file's keys name were not found in the copy's worker process: {_WORKERS.jobs}"
    )
    longest, held_by = max(holds)
    assert longest < _WAIT_TURN_SECONDS, (
        f"a turn held the loop {longest * 1000:.1f} ms hearing the file's keys ({held_by})"
    )
    assert await follower.catch_up()
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_commit_too_big_to_list_whose_record_names_no_file_is_named_from_the_notes() -> None:
    """Flips if a keys-unknown record that names no file (a writer before delta files) stops being named from the
    change notes: its keys come from them, with no epoch, and are read from L3 by key, counted ``no_epoch``."""
    notes = _Notes([("VA", "1"), ("VA", "3")])
    world = _world(notes=notes)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    before = _fallbacks("no_epoch")
    l3.update(("VA", 1), votes=31)
    l3.update(("VA", 3), votes=33)
    log.too_large(None)
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert notes.asked == 1
    assert l3.statements == 1
    assert _fallbacks("no_epoch") - before == 2
    assert follower.status().behind == {}


async def _keys_only(volume: Path, keys: Sequence[tuple[str, int]]) -> str:
    """a keys-only file of ``keys`` (lost-write recovery's, a log restore's): the keys, typed as the table's, alone,
    written as the table's owner writes an owed file of listed keys."""
    table = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
    return await keys_only_file(volume, table, [(state, str(geo)) for state, geo in keys])


@pytest.mark.parametrize("keyed", [False, True], ids=["keys_unknown", "rows_listed"])
async def test_a_record_naming_a_keys_only_file_reads_its_keys_from_l3_by_key_and_never_applies_nulls(
    _volume: Path, keyed: bool
) -> None:
    """Flips if a copy merges a keys-only file's rows (its columns but the key are null: a row of nulls) or stops
    reading its keys' current rows from L3 by key: found upserted, absent deleted, a key named that did not change read
    back as it was (lost-write recovery names more keys than moved). 3 keys are one statement of the page size (999 a
    statement: 100,000 keys are 101), its rows the keys found, never the table; counted ``keys_only_file``. Neither
    the notes nor the table whole are read."""
    notes = _Notes()
    world = _world(notes=notes)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    before = _fallbacks("keys_only_file")
    l3.update(("VA", 1), votes=99, note="moved")
    l3.delete(("VA", 4))
    keys = [("VA", 1), ("VA", 4), ("IL", 2)]  # IL 2 did not change: named, read back as it was
    name = await _keys_only(_volume, keys)
    log.count += 1
    token = f"inc:{log.count}"
    log.records[token] = EpochChange(
        table=_TABLE,
        token=token,
        keys_unknown=not keyed,
        rows=[ChangedRow(ids=[state, str(geo)]) for state, geo in keys] if keyed else [],
        delta_file=name,
        delta_file_keys_only=True,
    )
    lock.commit("state:VA", "state:IL")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert all(row[2] is not None and row[4] is not None for row in _copy(backend))  # no null votes or date_created
    assert (l3.statements, notes.asked) == (1, 0)
    assert _fallbacks("keys_only_file") - before == 3
    assert follower.status().behind == {}


# --- the writer's side: a load from files and a key-prefix delete of the opted-in table -------------------------------

_WRITER_SCHEMA = TableSchema(
    name=_TABLE,
    primary_key=_KEY,
    columns=list(_COLUMNS),
    l1_eviction=_TEST_L1_TABLE,
    delta_files=True,
)


class _Result(BaseEntity):
    primary_key_field = "geo_id"


class _Results(collection_for_schema(_WRITER_SCHEMA, entity_class=_Result)):  # type: ignore[misc]
    write_generation = WRITE_GENERATION


class _Store(DurableStore):
    """L3 as the writer reaches it: a load from files (the hub's broker copies each file's rows itself) and a key-prefix
    delete on a caller's transaction, both into the DuckDB the copy's keyed reads would read. It notes, at each load
    and each commit, which delta files the volume already held."""

    def __init__(self, l3: _L3, volume: Path) -> None:
        self.l3 = l3
        self.volume = volume
        #: each file's rows, by url, as the export wrote them (no constant column)
        self.contents: dict[str, list[dict[str, Any]]] = {}
        #: per load request, the file it named and whether the volume held it when the request was sent
        self.loads: list[tuple[str | None, bool]] = []
        #: per commit of a caller's transaction, the delta files the volume held as it committed
        self.commits: list[set[str]] = []

    async def fetch_one(self, table: str, pk: Mapping[str, Any], *, conn: Any = None) -> dict[str, Any] | None:
        raise AssertionError("the writer reads no row")

    async def upsert(self, table: str, row: Any, **kwargs: Any) -> int:
        raise AssertionError("the writer upserts no row here")

    async def delete(self, table: str, pk: Any, *, conn: Any = None) -> None:
        raise AssertionError("the writer deletes no row by key here")

    async def scan(self, table: str, filters: Any = None) -> list[dict[str, Any]]:
        raise AssertionError("the writer scans nothing")

    async def load_files(
        self,
        table: str,
        files: Sequence[LoadFile],
        *,
        columns: Sequence[str],
        constants: Mapping[str, Any],
        rows_per_transaction: int,
        timeout_ms: int,
        key_prefixes: Sequence[Mapping[str, Any]] | None = None,
    ) -> LoadResult:
        named = named_delta_files().get(table)
        self.loads.append((named, named is not None and (self.volume / named).is_file()))
        loaded = []
        for index, file in enumerate(files):
            self.l3.insert([{**row, **constants} for row in self.contents[file.url]])
            loaded.append(FileLoad(index=index, rows_loaded=file.rows))
        return LoadResult(row_count=sum(file.rows for file in files), files=tuple(loaded))

    async def delete_prefixes(self, table: str, prefixes: Sequence[Mapping[str, Any]], *, conn: Any) -> int:
        return sum(self.l3.delete_state(str(prefix["state"])) for prefix in prefixes)

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        yield
        self.commits.append({str(path.relative_to(self.volume)) for path in self.volume.rglob("*.arrow")})

    def transaction(self, **options: Any) -> Any:
        return self._transaction()

    @asynccontextmanager
    async def _acquired(self) -> AsyncIterator[Any]:
        yield self

    def acquire(self) -> Any:
        return self._acquired()


def _writer(l3: _L3, log: _Log, volume: Path) -> tuple[_Results, _Store]:
    """the writing pod: its own registry, advancing through the epoch log the copy reads."""
    registry = CollectionRegistry()
    registry.set_generation_source(log)
    results = _Results(registry, DefaultCoreConfig(), None)
    store = _Store(l3, volume)
    results.l3_pool = store
    return results, store


def _export(store: _Store, url: str, rows: Sequence[dict[str, Any]]) -> tuple[LoadFile, Any]:
    """one export file of a state's rows (no state column: the load's constant), and the rows the pod read from it."""
    exported = [{name: row[name] for name in _NAMES if name != "state"} for row in rows]
    store.contents[url] = exported
    return LoadFile(url=url, rows=len(exported)), pa.Table.from_pylist(exported)


async def test_a_load_from_files_saves_its_file_before_the_load_and_the_copy_applies_it_with_no_l3_statement(
    _volume: Path,
) -> None:
    """Flips if a load of an opted-in table sends a request before that request's delta file is on the volume, names no
    file in its record, or a copy reads the load's rows back from L3 (decisions 11 and 17). Two files in two requests:
    each request's record names the file of its own rows."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    results, store = _writer(l3, log, _volume)
    first, first_rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    second, second_rows = _export(
        store, "https://bucket/va-1.parquet", [_row("VA", 101, 2, "new", _LATER), _row("VA", 102, 3, None, _LATER)]
    )
    loaded = await results.load_files(
        [first, second],
        columns=[name for name in _NAMES if name != "state"],
        constants={"state": "VA"},
        connections=2,
        delta=LoadDelta(rows=[first_rows, second_rows]),
    )
    assert loaded == 3
    assert len(store.loads) == 2 and all(saved for _, saved in store.loads), "each file saved before its request"
    named = {name for name, _ in store.loads}
    recorded = {record.delta_file for record in list(log.records.values())[-2:]}
    assert recorded == named and None not in named
    assert sorted(len(read_delta_file(_volume / str(name)).changes) for name in named) == [1, 2]
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert l3.statements == 0
    assert follower.stamp.epochs == lock.epochs


class _BrokerStore(_Store):
    """L3 as a pod reaches it: its broker loads the request, advances the table, records the epoch naming the
    request's file and its prefixes, and names the epoch in its reply (``record_reply_generations``)."""

    def __init__(self, l3: _L3, volume: Path, log: _Log) -> None:
        super().__init__(l3, volume)
        self.log = log

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        result = await super().load_files(table, files, **kwargs)
        prefixes = [{column: str(value) for column, value in prefix.items()} for prefix in kwargs["key_prefixes"]]
        token = await self.log.advance_with_change(
            table, None, prefixes=prefixes, delta_file=named_delta_files().get(table)
        )
        record_reply_generations({GENERATIONS_REPLY_FIELD: {table: token}}, ends_write=True)
        return result


def _refused_prefixes() -> float:
    return REGISTRY.get_sample_value("copy_follower_partition_refused_total", {"table": _TABLE}) or 0.0


async def test_a_pods_own_load_reaches_its_own_copy_from_the_file_its_broker_named(_volume: Path) -> None:
    """Flips if a writing pod's own copy is told its own load's prefixes with no file: a collection that advances no
    generation of its own (a pod's table built without L2, its broker advancing it) dropped the prefixes here, and the
    pod's copy of a table that opts in refused them (and with fulls, waited for the next full) on every load it made
    (2026-11-24, reports' LSF loads). The epoch the broker's reply names is applied here from the file, accounted as
    this pod's own: no refusal, no L3 statement, the copy equal to L3 once the pass runs."""
    registry = CollectionRegistry()
    world = _world(registry=registry)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    results = _Results(registry, DefaultCoreConfig(), NO_L2)
    store = _BrokerStore(l3, _volume, log)
    results.l3_pool = store
    file, rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    refused = _refused_prefixes()

    await results.load_files(
        [file],
        columns=[name for name in _NAMES if name != "state"],
        constants={"state": "VA"},
        delta=LoadDelta(rows=[rows]),
    )
    lock.commit("state:VA")
    assert await follower.catch_up()

    assert _refused_prefixes() == refused, "the pod's own copy refused its own load's prefixes"
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_pods_own_prefix_delete_in_a_transaction_reaches_its_own_copy_from_the_file(_volume: Path) -> None:
    """Flips if a writing pod's own copy is told the key prefixes its own transaction deleted with no file: a
    collection that advances no generation of its own (a pod's table built without L2, its broker advancing it) finds
    no generation for a transaction's commit and dropped the prefixes here, and the pod's copy of a table that opts in
    refused them as an older writer's and waited for the next full (replay of 2026-11-03, run 2026-11-27: every LSF
    static table's replace of its national part, an ERROR each). The record names the file; the copy applies it."""
    registry = CollectionRegistry()
    world = _world(registry=registry)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    results = _Results(registry, DefaultCoreConfig(), NO_L2)
    store = _BrokerStore(l3, _volume, log)
    results.l3_pool = store
    refused = _refused_prefixes()

    async with store.acquire() as conn, CallerTransaction(conn) as transaction:
        await results.delete_prefixes([{"state": "IL"}], conn=conn)
    # the broker's commit, as the hub's: the table advanced, its record naming the transaction's file and prefixes,
    # and no generation named in a transaction's reply
    (name,) = transaction.delta_files.values()
    await log.advance_with_change(_TABLE, None, prefixes=[{"state": "IL"}], delta_file=name)
    lock.commit("state:IL")
    assert await follower.catch_up()

    assert _refused_prefixes() == refused, "the pod's own copy refused its own transaction's prefixes"
    assert [row for row in _copy(backend) if row[0] == "IL"] == []
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_load_that_replaces_a_prefix_clears_the_copys_rows_under_it_with_no_l3_statement(
    _volume: Path,
) -> None:
    """Flips if a row no longer in the export stays in the copy after a load that replaces its prefix, or the copy
    reads L3 for it (decision 23): L3 deleted the prefix's rows before the load, so the copy's must go too, cleared
    from the delete's file; a row the export holds again is the export's."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    results, store = _writer(l3, log, _volume)
    file, rows = _export(
        store, "https://bucket/va.parquet", [_row("VA", 1, 70, "again", _LATER), _row("VA", 9, 90, "new", _LATER)]
    )
    await results.load_files(
        [file],
        columns=[name for name in _NAMES if name != "state"],
        constants={"state": "VA"},
        delta=LoadDelta(rows=[rows], replaces=[{"state": "VA"}]),
    )
    assert sorted(row[:2] for row in l3.held() if row[0] == "VA") == [("VA", 1), ("VA", 9)]
    (delete_files,) = store.commits
    assert delete_files, "the delete's file was on the volume before its commit"
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert sorted(row[:2] for row in _copy(backend) if row[0] == "VA") == [("VA", 1), ("VA", 9)]
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_key_prefix_delete_deletes_the_copys_rows_under_it_with_no_l3_statement(_volume: Path) -> None:
    """Flips if ``delete_prefixes`` of an opted-in table is refused, commits before its file is saved, or leaves the
    copy holding the prefix's rows, or reads L3 to find them (decision 23): the file names the prefix and no row."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    results, store = _writer(l3, log, _volume)
    async with store.acquire() as conn, CallerTransaction(conn) as transaction:
        await results.delete_prefixes([{"state": "IL"}], conn=conn)
    (name,) = transaction.delta_files.values()
    assert store.commits == [{name}], "the file was saved before the commit"
    deleted = read_delta_file(_volume / name)
    assert (deleted.changes, deleted.prefixes) == ([], ({"state": "IL"},))
    assert list(log.records.values())[-1].delta_file == name
    lock.commit("state:IL")

    assert await follower.catch_up()

    assert [row for row in _copy(backend) if row[0] == "IL"] == []
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_key_prefix_delete_of_many_rows_reaches_its_keys_in_the_worker_process(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the keys a cleared prefix reaches (the copy's rows under it beside every key heard or staged, matched,
    made distinct and spelled) are worked out in the serving process past the bound: the match alone took a thread
    20 ms at 1,000,000 keys heard (2026-11-25). The copy still loses every row under the prefix, reading no L3."""
    count = copy_key_work.INLINE_KEYS * 2
    world = _world()
    l3, log, lock, backend, follower = world

    def born() -> None:
        rows = [_row("IL", i, i) for i in range(count)] + [_row("VA", i, i) for i in range(5)]
        l3.insert(rows)
        log.commit([(row["state"], row["geo_id"]) for row in rows])

    await asyncio.to_thread(born)
    await follower.warm()
    assert await follower.catch_up()
    l3.statements = 0
    here: list[int] = []
    reach = copy_key_work.cleared_reach_of

    def watched(key: Any, instants: Any, held: Sequence[Any], known: Any, *rest: Any) -> Any:
        here.append(sum(rows.num_rows for rows in held) + known.num_rows)
        return reach(key, instants, held, known, *rest)

    monkeypatch.setattr(copy_follower, "cleared_reach_of", watched)
    results, store = _writer(l3, log, _volume)
    async with store.acquire() as conn, CallerTransaction(conn):
        await results.delete_prefixes([{"state": "IL"}], conn=conn)
    lock.commit("state:IL")
    assert await follower.catch_up()
    assert "cleared_reach_job" in _WORKERS.jobs, f"the prefix's keys were found in the serving process: {_WORKERS.jobs}"
    assert not [keys for keys in here if keys >= copy_key_work.INLINE_KEYS], f"found here: {here}"
    assert [row for row in await asyncio.to_thread(_copy, backend) if row[0] == "IL"] == []
    assert await _same_now(backend, l3)
    assert l3.statements == 0


class _FailingAfterAFileStore(_Store):
    """a direct pool's load that commits its first file's rows and then fails, as the store's ``COPY`` of a later file
    does: the request's rows are partly in L3."""

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        named = named_delta_files().get(table)
        self.loads.append((named, named is not None and (self.volume / named).is_file()))
        self.l3.insert([{**row, **kwargs["constants"]} for row in self.contents[files[0].url]])
        raise RuntimeError("the second file's copy failed; the first file's rows stay committed")


async def test_a_direct_pool_load_failing_after_some_rows_names_its_delta_file_unconfirmed(_volume: Path) -> None:
    """Flips if a load from files on a direct pool that fails after committing some of its rows names its request's
    delta file as a whole load's (the file holds rows L3 never took, the failed file's, which a copy applying it would
    hold), or names none (every copy would read the load's prefixes back from L3). Its record names the file
    unconfirmed, on the load's prefixes (ruling C of 2026-11-23); the hub's broker keeps the same rule for a pod's
    load."""
    world = _world()
    l3, log, _lock, _backend, _follower = world
    await _warmed(world)
    results, _ = _writer(l3, log, _volume)
    store = _FailingAfterAFileStore(l3, _volume)
    results.l3_pool = store
    first, first_rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    second, second_rows = _export(store, "https://bucket/va-1.parquet", [_row("VA", 101, 2, "new", _LATER)])
    before = log.count
    with pytest.raises(RuntimeError, match="second file"):
        await results.load_files(
            [first, second],
            columns=[name for name in _NAMES if name != "state"],
            constants={"state": "VA"},
            delta=LoadDelta(rows=[first_rows, second_rows]),
        )
    (sent,) = store.loads
    assert sent[0] is not None and sent[1], "the request's file was saved and named before the load"
    advanced = [log.records[f"inc:{count}"] for count in range(before + 1, log.count + 1)]
    assert len(advanced) == 1, "the failed load advanced the table once"
    (record,) = advanced
    assert (record.delta_file, record.delta_file_unconfirmed) == (sent[0], True), "named, and unconfirmed"
    assert record.prefixes == [{"state": "VA"}]


class _Told:
    """what a load hands its caller for each request that committed: the files and the generations, as a commit's
    CallerTransaction names them (delta_files, committed_generations)."""

    def __init__(self) -> None:
        self.commits: list[tuple[dict[str, str], dict[str, str]]] = []

    def __call__(self, files: Mapping[str, str], generations: Mapping[str, str]) -> None:
        self.commits.append((dict(files), dict(generations)))


def _token_of(log: _Log, file: str) -> str:
    (token,) = [token for token, record in log.records.items() if record.delta_file == file]
    return token


async def test_a_load_from_files_hands_each_committed_request_its_file_and_generation_and_a_fold_fed_them_holds_its_rows(
    _volume: Path,
) -> None:
    """Flips if a load of an opted-in table does not hand its caller each committed request's delta file and the
    generation its advance wrote, in the shapes a CallerTransaction names them: the writer's fold never hears of the
    load (nearly every LSF write), folds a state past it, and publishes a full missing its rows. Fed what the load
    handed, the fold's full holds the loaded rows."""
    world = _world()
    l3, log, _lock, _backend, _follower = world
    await _warmed(world)
    results, store = _writer(l3, log, _volume)
    before = f"inc:{log.count}"
    first, first_rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    second, second_rows = _export(
        store, "https://bucket/va-1.parquet", [_row("VA", 101, 2, "new", _LATER), _row("VA", 102, 3, None, _LATER)]
    )
    told = _Told()
    await results.load_files(
        [first, second],
        columns=[name for name in _NAMES if name != "state"],
        constants={"state": "VA"},
        connections=2,
        delta=LoadDelta(rows=[first_rows, second_rows]),
        on_commit=told,
    )
    named = sorted(str(name) for name, _ in store.loads)
    assert sorted(files[_TABLE] for files, _ in told.commits) == named
    for files, generations in told.commits:
        assert set(files) == set(generations) == {_TABLE}
        assert generations[_TABLE] == _token_of(log, files[_TABLE])
    workers = ProcessWorkers(workers=1, name="test load folds")
    try:
        publish_full_manifest(_volume, term=1, tables={_TABLE: FullTable(version=before)})
        folds = DeltaFolds(
            _volume,
            [FoldedTable.of(_WRITER_SCHEMA, scope=("state", "state:"))],
            retention="delete",
            copies=NO_COPIES,
            workers=workers,
        )
        for files, generations in told.commits:
            folds.committed(files, generations, version=2, in_flight_from=None)
        await asyncio.wait_for(folds.wait(), timeout=_HANG_SECONDS)
        await folds.close()
    finally:
        await workers.close()
    manifest = current_full_manifest(_volume)
    assert manifest is not None
    (part,) = [part for part in manifest.tables[_TABLE].parts if part.scope == "state:VA"]
    folded = read_volume_file(_volume / part.whole_file)
    assert sorted(folded.column("geo_id").to_pylist()) == [100, 101, 102]


async def test_a_copy_lagging_its_writer_applies_every_delta_file_a_published_full_covers_when_the_fold_keeps(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer's fold deletes a delta file once its full covers it while the fold keeps its delta files
    (``retention="keep"``, docs/design-pod-delta-files.md decision 51): a copy lagging its writer (a median 7.7 s on the
    2026-11-24 replay) then finds its next epoch's file gone, waits on it as lost, and the table is reloaded whole (536
    files, 91 reloads of 339k rows). Kept, every file is still on the volume after the publish and the lagging copy
    applies each from its file: no L3 statement, no file waited for, no fallback."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    publish_full_manifest(_volume, term=1, tables={_TABLE: FullTable(version=f"inc:{log.count}")})
    every = list(_NAMES)
    tokens: dict[str, str] = {}
    for write, (geo_id, votes) in enumerate(((1, 71), (2, 72), (3, 73)), start=1):
        changed = _row("VA", geo_id, votes, "kept")
        file = _save(_volume, f"keep{write}", ("rows", [changed], every))
        l3.update(("VA", geo_id), votes=votes, note="kept")
        tokens[file] = log.commit([("VA", geo_id)], delta_file=file)
        lock.commit("state:VA")
    missing = _fallbacks("file_missing")
    workers = ProcessWorkers(workers=1, name="test keep folds")
    try:
        folds = DeltaFolds(
            _volume, [FoldedTable.of(_WRITER_SCHEMA, scope=("state", "state:"))], retention="keep", workers=workers
        )
        # the writer folds and publishes before its copy has applied any of the three: the copy lags
        for file, token in tokens.items():
            folds.committed({_TABLE: file}, {_TABLE: token}, version=2, in_flight_from=None)
            await asyncio.wait_for(folds.wait(), timeout=_HANG_SECONDS)
        await folds.close()
    finally:
        await workers.close()
    manifest = current_full_manifest(_volume)
    assert manifest is not None and manifest.tables[_TABLE].version == list(tokens.values())[-1], (
        "the published full covers every file"
    )
    assert all((_volume / file).is_file() for file in tokens), "a delta file the full covers is kept"

    assert await follower.catch_up()

    assert not follower.status().waiting_for_file, "the lagging copy found every file it applies"
    assert await _same_now(backend, l3)
    assert l3.statements == 0
    assert _fallbacks("file_missing") == missing


async def test_a_load_that_replaces_a_prefix_hands_the_delete_s_commit_first(_volume: Path) -> None:
    """Flips if the delete of the prefixes a load replaces, a commit of its own with its own delta file, is not handed
    to the caller before the load's: the fold would never clear the prefix's old rows from its part."""
    world = _world()
    l3, log, _lock, _backend, _follower = world
    await _warmed(world)
    results, store = _writer(l3, log, _volume)
    file, rows = _export(store, "https://bucket/va.parquet", [_row("VA", 9, 90, "new", _LATER)])
    told = _Told()
    await results.load_files(
        [file],
        columns=[name for name in _NAMES if name != "state"],
        constants={"state": "VA"},
        delta=LoadDelta(rows=[rows], replaces=[{"state": "VA"}]),
        on_commit=told,
    )
    (load_file,) = [str(name) for name, _ in store.loads]
    (deleted, _), (loaded, _) = told.commits
    assert read_delta_file(_volume / deleted[_TABLE]).prefixes == ({"state": "VA"},)
    assert loaded[_TABLE] == load_file
    assert [generations[_TABLE] for _, generations in told.commits] == [
        _token_of(log, deleted[_TABLE]),
        _token_of(log, load_file),
    ]


async def test_a_load_request_that_fails_hands_its_caller_no_file(_volume: Path) -> None:
    """Flips if a request that failed part way is handed to the caller: its file holds rows L3 never took, and its
    record names no file, so the fold must never hear of it."""
    world = _world()
    l3, log, _lock, _backend, _follower = world
    await _warmed(world)
    results, _ = _writer(l3, log, _volume)
    store = _FailingAfterAFileStore(l3, _volume)
    results.l3_pool = store
    first, first_rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    told = _Told()
    with pytest.raises(RuntimeError, match="second file"):
        await results.load_files(
            [first],
            columns=[name for name in _NAMES if name != "state"],
            constants={"state": "VA"},
            delta=LoadDelta(rows=[first_rows]),
            on_commit=told,
        )
    assert told.commits == []


# --- a load that drops an older run from the copy only (the owner's decision of 2026-12-03) ----------------------------

#: the older of two runs of VA's group a load holds, dropped from the copy only; L3 keeps it
_OLDER_RUN = {"state": "VA", "geo_id": 100}
#: the drop as the record and the broker's field name it: the key's leading columns, as text
_OLDER_TEXT = {"state": "VA", "geo_id": "100"}


def _since(log: _Log, count: int) -> list[EpochChange]:
    """the records the log holds after its ``count``-th advance, oldest first."""
    return [record for n in range(count + 1, log.count + 1) if (record := log.records.get(f"inc:{n}")) is not None]


def _va_geos(rows: Iterable[tuple[Any, ...]]) -> list[int]:
    return sorted(row[1] for row in rows if row[0] == "VA")


class _OrderedStore(_Store):
    """a direct pool's load that notes when each request starts and ends (yielding between, so requests sent side by
    side overlap) and the copy prefixes each request named to its store (``COPY_PREFIXES_FIELD`` on the hub's broker).
    A request whose first file's url is ``fails`` fails before any of its rows is committed."""

    def __init__(self, l3: _L3, volume: Path, *, fails: str | None = None) -> None:
        super().__init__(l3, volume)
        self.fails = fails
        self.events: list[tuple[str, str]] = []
        self.named: list[dict[str, Any]] = []

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        url = files[0].url
        self.events.append(("start", url))
        self.named.append(named_copy_prefixes())
        await asyncio.sleep(0.01)
        if url == self.fails:
            raise RuntimeError("the request failed before any row committed")
        result = await super().load_files(table, files, **kwargs)
        self.events.append(("end", url))
        return result


async def test_a_load_writing_two_runs_drops_the_older_from_the_copy_and_the_fold_and_sends_no_statement_for_it(
    _volume: Path,
) -> None:
    """Flips if a load holding two runs of one group (a backfill, a model rebuild) that drops the older from the copy
    only leaves the older run's row in a copy or in the fold's part (the load's own row: the drop applies after its
    rows), loses the newer, sends L3 anything for the drop (a delete, a transaction), or names it on no record: L3
    keeps both runs; the load's one request's record names the drop beside the load's reach."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    results, store = _writer(l3, log, _volume)
    before = f"inc:{log.count}"
    file, rows = _export(
        store, "https://bucket/va.parquet", [_row("VA", 100, 1, "older", _LATER), _row("VA", 101, 2, "newer", _LATER)]
    )
    told = _Told()
    await results.load_files(
        [file],
        columns=[name for name in _NAMES if name != "state"],
        constants={"state": "VA"},
        delta=LoadDelta(rows=[rows], copy_only_prefixes=[_OLDER_RUN]),
        on_commit=told,
    )
    assert len(store.loads) == 1 and store.commits == [], "the load's one request: no transaction, nothing deleted"
    assert {100, 101} <= set(_va_geos(l3.held())), "L3 keeps both runs"
    record = list(log.records.values())[-1]
    assert record.copy_prefixes == [_OLDER_TEXT] and record.prefixes == [{"state": "VA"}]
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert _va_geos(_copy(backend)) == [0, 1, 2, 3, 4, 101], "the older run dropped, its own row too"
    assert l3.statements == 0
    workers = ProcessWorkers(workers=1, name="test load drop folds")
    try:
        publish_full_manifest(_volume, term=1, tables={_TABLE: FullTable(version=before)})
        folds = DeltaFolds(
            _volume,
            [FoldedTable.of(_WRITER_SCHEMA, scope=("state", "state:"))],
            retention="keep",
            copies=NO_COPIES,
            workers=workers,
        )
        for files, generations in told.commits:
            folds.committed(files, generations, version=2, in_flight_from=None)
        await asyncio.wait_for(folds.wait(), timeout=_HANG_SECONDS)
        await folds.close()
    finally:
        await workers.close()
    manifest = current_full_manifest(_volume)
    assert manifest is not None
    (part,) = [part for part in manifest.tables[_TABLE].parts if part.scope == "state:VA"]
    assert part.file != told.commits[-1][0][_TABLE], "the file holding the dropped row is never named as the part"
    assert read_volume_file(_volume / part.whole_file).column("geo_id").to_pylist() == [101]


async def test_a_load_sends_its_drop_on_its_last_request_alone_once_every_other_committed(_volume: Path) -> None:
    """Flips if a load of several requests that drops an older run from the copy only names the drop on any request
    but its last, or sends the last before every other request committed (side by side, the last waits for the
    rest): the drop would apply before the rows that justify it. A run loaded by an earlier request is dropped by the
    last request's commit as well."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    results, _ = _writer(l3, log, _volume)
    store = _OrderedStore(l3, _volume)
    results.l3_pool = store
    older, older_rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "older", _LATER)])
    newer, newer_rows = _export(store, "https://bucket/va-1.parquet", [_row("VA", 101, 2, "newer", _LATER)])
    count = log.count
    await results.load_files(
        [older, newer],
        columns=[name for name in _NAMES if name != "state"],
        constants={"state": "VA"},
        connections=2,
        delta=LoadDelta(rows=[older_rows, newer_rows], copy_only_prefixes=[_OLDER_RUN]),
    )
    assert store.events == [("start", older.url), ("end", older.url), ("start", newer.url), ("end", newer.url)]
    assert store.named == [{}, {_TABLE: {"copy": [_OLDER_TEXT], "reach": [{"state": "VA"}]}}]
    records = _since(log, count)
    assert [record.copy_prefixes for record in records] == [None, [_OLDER_TEXT]]
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert _va_geos(_copy(backend)) == [0, 1, 2, 3, 4, 101]
    assert l3.statements == 0


async def test_a_load_failing_part_way_never_applies_its_drop_and_its_rerun_carries_it_again(_volume: Path) -> None:
    """Flips if a load that drops an older run from the copy only and fails part way names the drop on any record (it
    would apply without the rows that justify it), or its rerun does not name it on its own last request (lost). A
    request before the last failing stops the load before the last is sent; the last failing after some rows
    committed is recorded naming its file unconfirmed and no drop, and its file still names every key it holds, those
    under the drop too (the writer confirms it from L3 by them)."""
    world = _world()
    l3, log, _lock, _backend, _follower = world
    await _warmed(world)
    results, _ = _writer(l3, log, _volume)
    columns = [name for name in _NAMES if name != "state"]
    # a request before the last fails: the last is never sent
    store = _OrderedStore(l3, _volume, fails="https://bucket/va-0.parquet")
    results.l3_pool = store
    older, older_rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "older", _LATER)])
    newer, newer_rows = _export(store, "https://bucket/va-1.parquet", [_row("VA", 101, 2, "newer", _LATER)])
    delta = LoadDelta(rows=[older_rows, newer_rows], copy_only_prefixes=[_OLDER_RUN])
    with pytest.raises(RuntimeError, match="before any row"):
        await results.load_files([older, newer], columns=columns, constants={"state": "VA"}, connections=2, delta=delta)
    assert store.events == [("start", older.url)], "the last request, carrying the drop, was never sent"
    assert all(record.copy_prefixes is None for record in log.records.values())
    # the last (here the only) request fails after its first file's rows committed
    failing = _FailingAfterAFileStore(l3, _volume)
    results.l3_pool = failing
    failing.contents.update(store.contents)
    count = log.count
    with pytest.raises(RuntimeError, match="second file"):
        await results.load_files([older, newer], columns=columns, constants={"state": "VA"}, delta=delta)
    ((sent, _),) = failing.loads
    (record,) = _since(log, count)
    assert (record.delta_file, record.delta_file_unconfirmed, record.copy_prefixes) == (sent, True, None)
    keys = read_delta_file_keys(_volume / str(sent), table=_TABLE).keys
    assert sorted(keys.column("geo_id").to_pylist()) == ["100", "101"], "every key, for the confirm from L3"
    # run again, replacing what the failed run committed: its last request carries the drop
    rerun = _Store(l3, _volume)
    rerun.contents.update(store.contents)
    results.l3_pool = rerun
    count = log.count
    await results.load_files(
        [older, newer],
        columns=columns,
        constants={"state": "VA"},
        delta=LoadDelta(rows=[older_rows, newer_rows], replaces=[{"state": "VA"}], copy_only_prefixes=[_OLDER_RUN]),
    )
    records = _since(log, count)
    assert [record.copy_prefixes for record in records] == [None, [_OLDER_TEXT]], "the replace's, then the load's"
    assert {100, 101} <= set(_va_geos(l3.held()))


async def test_a_load_naming_a_drop_it_cannot_carry_is_refused_before_anything_is_sent(_volume: Path) -> None:
    """Flips if a load naming a drop from the copy only sends anything when no request could carry it: a load of no
    file (its record would name no rows that make the drop obsolete), a prefix off the key's lead, or a scope for a
    table whose file carries none. The replace it names is not sent either."""
    world = _world()
    l3, log, _lock, _backend, _follower = world
    await _warmed(world)
    results, store = _writer(l3, log, _volume)
    file, rows = _export(store, "https://bucket/va.parquet", [_row("VA", 101, 2, "newer", _LATER)])
    count = log.count
    for files, delta, match in (
        ([], LoadDelta(rows=[], replaces=[{"state": "VA"}], copy_only_prefixes=[_OLDER_RUN]), "loads no file"),
        ([file], LoadDelta(rows=[rows], copy_only_prefixes=[{"geo_id": 100}]), "not a key prefix"),
        ([file], LoadDelta(rows=[rows], copy_only_prefixes=[_OLDER_RUN], copy_only_scope="VA"), "no delta_scope"),
    ):
        with pytest.raises(ValueError, match=match):
            await results.load_files(
                files, columns=[name for name in _NAMES if name != "state"], constants={"state": "VA"}, delta=delta
            )
    assert store.loads == [] and store.commits == [] and log.count == count


# --- a failed load request's file, named unconfirmed (ruling C of 2026-11-23) ------------------------------------------


class _Confirmed:
    """the writer's fold as the recreator tells it each confirmed file (``DeltaFolds.confirmed``)."""

    def __init__(self) -> None:
        self.told: list[tuple[str, str, str]] = []

    def confirmed(self, table: str, *, file: str, epoch: str) -> None:
        self.told.append((table, file, epoch))


def _writer_l3(l3: _L3) -> _L3:
    """the writer's own L3: the same rows, its statements counted apart from the copy's."""
    writer = _L3.__new__(_L3)
    writer.db = l3.db
    writer.statements = 0
    return writer


async def test_a_load_failing_after_a_commit_leaves_copies_waiting_with_no_l3_read_then_current_once_the_writer_confirms(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy applies a failed load request's own file (rows L3 never took: the second file's), reads the
    load's prefixes or keys back from L3 itself (every pod at once, election night's load), or stays behind once the
    writer has confirmed the file. The request's first transaction commits, then it fails: the record names the file
    unconfirmed; the copy waits and asks; the writer reads the request's keys (from the file) from L3 by key, once,
    writes the file again holding exactly what L3 holds, marked confirmed, and tells its fold; the copy is then current,
    having read nothing from L3."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    folds = _Confirmed()
    recreator: list[DeltaRecreator] = []

    async def recreate(table: str, file: str, epoch: str) -> str:
        return await recreator[0].recreate(table, file, epoch)

    world = _world(recreate=recreate)
    l3, log, lock, backend, follower = world
    writer_l3 = _writer_l3(l3)
    recreator.append(
        DeltaRecreator(
            [FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)],
            writer_l3,
            log,
            folds=folds,
            page_size=50,
        )
    )
    await _warmed(world)
    held = _copy(backend)
    results, _ = _writer(l3, log, _volume)
    store = _FailingAfterAFileStore(l3, _volume)
    results.l3_pool = store
    first, first_rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    second, second_rows = _export(store, "https://bucket/va-1.parquet", [_row("VA", 101, 2, "new", _LATER)])
    with pytest.raises(RuntimeError, match="second file"):
        await results.load_files(
            [first, second],
            columns=[name for name in _NAMES if name != "state"],
            constants={"state": "VA"},
            delta=LoadDelta(rows=[first_rows, second_rows]),
        )
    ((file, _),) = store.loads
    assert file is not None
    assert not read_delta_file_keys(_volume / file).confirmed, "the request's own file, holding both files' rows"
    lock.commit("state:VA")

    await follower.catch_up()

    assert l3.statements == 0, "a copy never reads a failed load request's rows from L3"
    assert _copy(backend) == held, "nothing of the request's file is applied before the writer confirms it"
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert await _same_now(backend, l3), "the copy holds what L3 holds: the first file's row, not the second's"
    assert ("VA", 100) in [row[:2] for row in _copy(backend)] and ("VA", 101) not in [row[:2] for row in _copy(backend)]
    assert l3.statements == 0
    assert writer_l3.statements == 1, "the writer read the request's two keys from L3 by key, once"
    confirmed = read_delta_file(_volume / file)
    assert read_delta_file_keys(_volume / file).confirmed
    assert sorted((change.row["geo_id"], change.deleted) for change in confirmed.changes) == [(100, False), (101, True)]
    assert folds.told == [(_TABLE, file, _token_of(log, file))], "the fold hears the rows that committed"


async def test_a_record_whose_unconfirmed_file_the_writer_has_confirmed_is_applied_with_no_l3_read_and_no_ask(
    _volume: Path,
) -> None:
    """Flips if a copy meeting a failed load request's record after the writer confirmed its file (a restart, a copy
    behind) waits or asks again, or reads L3: the confirmed file is applied as any load's."""
    asked: list[str] = []

    async def recreate(table: str, file: str, epoch: str) -> str:
        asked.append(file)
        return "failed"

    world = _world(recreate=recreate)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    row = _row("VA", 100, 1, "new", _LATER)
    l3.insert([row])
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.rows([row], list(_NAMES))
    name = write_delta_file(_volume, delta, "confirmed", confirmed=True)
    await log.advance_with_change(_TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=name)
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert l3.statements == 0
    assert asked == [] and not follower.status().waiting_for_file


class _PodSource:
    """a pod's generation source: its broker records each change, so it records none; counts every advance asked."""

    def __init__(self) -> None:
        self.advances = 0

    async def current(self, table_name: str) -> str:
        return f"inc:{self.advances}"

    async def advance(self, table_name: str) -> str:
        self.advances += 1
        return f"inc:{self.advances}"


class _UnansweredStore(_Store):
    """a pod's load request the broker answers as told (the rows it committed, then a failure), or never (cancelled)."""

    def __init__(self, l3: _L3, volume: Path, answer: int | LoadAnswer | None) -> None:
        super().__init__(l3, volume)
        self.answer = answer

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        named = named_delta_files().get(table)
        self.loads.append((named, named is not None and (self.volume / named).is_file()))
        if self.answer is None:
            raise asyncio.CancelledError
        if isinstance(self.answer, LoadAnswer):
            note_load_answer(self.answer.rows, files=self.answer.files, outcome=self.answer.outcome)
        else:
            note_load_answer(self.answer)
        raise RuntimeError("the broker answered the load failed")


def _stopped(*, stopped_file: int | None, rows_in_doubt: int = 0) -> LoadAnswer:
    """a stopped request's answer, 0 rows committed, from a hub that names its outcome."""
    return LoadAnswer(
        rows=0,
        files=(0,),
        outcome=LoadOutcome(
            rows_committed=0,
            whole_files=0,
            stopped_file=stopped_file,
            stopped_file_rows=0,
            rows_in_doubt=rows_in_doubt,
            not_started_from=0 if stopped_file is None else stopped_file + 1,
        ),
    )


@pytest.mark.parametrize(
    ("answer", "kept"),
    [
        (None, False),
        (0, False),
        (7, True),
        # 0 committed, a COMMIT in doubt: the hub's record names the file, so it is kept
        (_stopped(stopped_file=0, rows_in_doubt=1), True),
        # 0 committed, a file begun: its intent may name the file, so it is kept
        (_stopped(stopped_file=0), True),
        # no file begun: nothing ran, no record names it
        (_stopped(stopped_file=None), False),
    ],
    ids=["unanswered", "none", "committed", "commit_in_doubt", "file_begun", "nothing_ran"],
)
async def test_a_pods_failed_load_request_writes_no_record_of_its_own(
    _volume: Path, answer: int | LoadAnswer | None, kept: bool
) -> None:
    """Flips if a pod writes its own record for a failed load request of an opted-in table: one naming no file sent
    every copy to L3 for the load's prefixes, even for a cancel that committed nothing. The broker owns the record (it
    names the file unconfirmed when rows committed, so the file is kept for the writer to confirm; none when none did,
    so it is an orphan); a cancel with no answer writes none either (ruling C of 2026-11-23)."""
    registry = CollectionRegistry()
    source = _PodSource()
    registry.set_generation_source(source)
    results = _Results(registry, DefaultCoreConfig(), None)
    l3 = _L3()
    store = _UnansweredStore(l3, _volume, answer)
    results.l3_pool = store
    file, rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    raised: type[BaseException] = asyncio.CancelledError if answer is None else RuntimeError
    with pytest.raises(raised):
        await results.load_files(
            [file],
            columns=[name for name in _NAMES if name != "state"],
            constants={"state": "VA"},
            delta=LoadDelta(rows=[rows]),
        )
    ((name, saved),) = store.loads
    assert name is not None and saved
    assert source.advances == 0, "the pod advanced the table itself: a record of its own"
    assert (name in delta_files.OWN_DELTA_SAVES.orphans) is not kept
    assert name not in delta_files.OWN_DELTA_SAVES.in_flight
    delta_files.OWN_DELTA_SAVES.swept([name])


class _StoppedRecordStore(_UnansweredStore):
    """a pod's load request the hub stops with nothing landed, its record (naming the file unconfirmed) heard by this
    process's registry before the reply when ``heard_first``."""

    def __init__(self, l3: _L3, volume: Path, registry: CollectionRegistry, *, heard_first: bool) -> None:
        super().__init__(l3, volume, _stopped(stopped_file=0))
        self.registry = registry
        self.heard_first = heard_first

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        named = named_delta_files().get(table)
        if self.heard_first and named is not None:
            await self.registry.apply_epoch_change(_stopped_record(named, _STOPPED_OUTCOME))
        return await super().load_files(table, files, **kwargs)


#: the record's outcome of a load stopped in its first file's first transaction (``_NOTHING_LANDED``'s)
_STOPPED_OUTCOME: dict[str, int | None] = {
    "rows_committed": 0,
    "whole_files": 0,
    "stopped_file": 0,
    "stopped_file_rows": 0,
    "rows_in_doubt": 0,
    "not_started_from": 1,
}


def _stopped_record(file: str, outcome: Mapping[str, int | None] | None) -> EpochChange:
    """the hub's record of a stopped load request, naming its file unconfirmed beside ``outcome``."""
    return EpochChange(
        table=_TABLE,
        token="inc:2",
        whole_table=True,
        prefixes=[{"state": "VA"}],
        delta_file=file,
        delta_file_unconfirmed=True,
        unconfirmed_outcome=None if outcome is None else dict(outcome),
    )


@pytest.mark.parametrize("record", ["heard_first", "heard_after", "no_outcome"])
async def test_a_pods_kept_file_of_a_load_that_landed_nothing_is_swept_once_its_record_says_so(
    _volume: Path, record: str
) -> None:
    """Flips if a pod keeps for ever the delta file of a load request that stopped with nothing landed (a file begun, 0
    committed, none in doubt: such a file leaked for ever). Kept for the hub's record that names it unconfirmed, it was
    never confirmed (no copy asks for a record saying nothing landed), never folded, so never deleted. Once that record
    says nothing landed, heard before or after the reply, the file is the fold's to delete once every copy is past that
    record (0.96.6: never the bare orphan sweep, which took it from under a copy older than 0.96.6 still waiting to read
    it). A record that says no outcome (a hub whose 3tears records none) keeps it, for the writer's confirm."""
    registry = CollectionRegistry()
    registry.set_generation_source(_PodSource())
    results = _Results(registry, DefaultCoreConfig(), None)
    store = _StoppedRecordStore(_L3(), _volume, registry, heard_first=record == "heard_first")
    results.l3_pool = store
    file, rows = _export(store, "https://bucket/va-0.parquet", [_row("VA", 100, 1, "new", _LATER)])
    with pytest.raises(RuntimeError):
        await results.load_files(
            [file],
            columns=[name for name in _NAMES if name != "state"],
            constants={"state": "VA"},
            delta=LoadDelta(rows=[rows]),
        )
    ((name, saved),) = store.loads
    assert name is not None and saved
    if record != "heard_first":
        assert name not in delta_files.OWN_DELTA_SAVES.orphans, "kept for its record until it is heard"
        await registry.apply_epoch_change(_stopped_record(name, None if record == "no_outcome" else _STOPPED_OUTCOME))
    orphan = record != "no_outcome"
    # 0.96.6: the fold's to delete once every copy is past the record (a copy older than 0.96.6 may still read it),
    # never the bare orphan sweep's (test_delta_fold's ..._deleted_only_once_every_copy_is_past_its_record)
    assert name not in delta_files.OWN_DELTA_SAVES.orphans
    assert ((name, "inc:2") in delta_files.OWN_DELTA_SAVES.landed_nothing) is orphan
    swept = delta_files.sweep_orphan_delta_files(
        _volume, orphans=delta_files.OWN_DELTA_SAVES.orphans, named=(), retention="delete"
    )
    delta_files.OWN_DELTA_SAVES.swept(swept)
    assert (_volume / name).exists(), "the bare orphan sweep never takes it"
    assert ((name, "inc:2") in delta_files.OWN_DELTA_SAVES.take_landed_nothing([_TABLE])) is orphan
    # another process's record of the same shape touches no file this process does not hold
    assert not delta_files.OWN_DELTA_SAVES.record_landed_nothing(f"{_TABLE}/another.arrow")
    if not orphan:  # this process's state left as it was found
        assert delta_files.OWN_DELTA_SAVES.record_landed_nothing(name)
        delta_files.OWN_DELTA_SAVES.swept([name])


def _refused() -> float:
    return REGISTRY.get_sample_value("copy_follower_partition_refused_total", {"table": _TABLE}) or 0.0


async def test_a_copy_of_an_opted_in_table_refuses_a_prefix_record_naming_no_file_and_reads_no_l3(
    _volume: Path,
) -> None:
    """Flips if a record of an opted-in table's load naming no file (an older writer's or broker's) sends the copy to
    L3 for the load's prefix: every copy reading it at once is election night's load. The copy refuses it, counted
    and logged, and reads nothing from L3 (ruling C of 2026-11-23, step 5)."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    held = _copy(backend)
    before = _refused()
    l3.insert([_row("VA", 100, 1, "new", _LATER)])
    await log.advance_with_change(_TABLE, None, prefixes=[{"state": "VA"}])
    lock.commit("state:VA")

    await follower.catch_up()

    assert l3.statements == 0, "the copy read the prefix back from L3"
    assert _copy(backend) == held
    assert _refused() - before == 1


def _slow(site: str) -> tuple[float, float]:
    """the times ``site`` took its slow path and the rows it carried (``threetears_slow_path_total``/``_rows_total``)."""
    labels = {"site": site}
    return (
        REGISTRY.get_sample_value("threetears_slow_path_total", labels) or 0.0,
        REGISTRY.get_sample_value("threetears_slow_path_rows_total", labels) or 0.0,
    )


async def test_a_copy_of_a_table_with_no_delta_file_reading_a_prefix_back_from_l3_is_a_slow_path(
    _volume: Path,
) -> None:
    """Flips if a copy reading a key-prefix change of a table with no delta file back from L3 (what every replica's
    copy does, the load a delta file saves) is not counted on ``copy_follower.partition_l3_read``, once a pass with
    the rows L3 answered."""
    world = _world(delta_files=False)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    times, rows = _slow("copy_follower.partition_l3_read")
    l3.insert([_row("VA", 100, 1, "new", _LATER)])
    await log.advance_with_change(_TABLE, None, prefixes=[{"state": "VA"}])
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert l3.statements >= 1, "the copy read the prefix back from L3"
    assert _slow("copy_follower.partition_l3_read") == (times + 1, rows + 6)


async def test_keys_of_an_opted_in_table_read_from_l3_by_key_are_a_slow_path_beside_their_counter() -> None:
    """Flips if keys of an opted-in table read from L3 by key instead of from their files (an older writer's record) are
    counted only on ``copy_follower_delta_file_fallback_keys_total`` and not on ``copy_follower.delta_file_fallback``,
    with the keys."""
    notes = _Notes([("VA", "1"), ("VA", "3")])
    world = _world(notes=notes)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    times, keys = _slow("copy_follower.delta_file_fallback")
    l3.update(("VA", 1), votes=31)
    l3.update(("VA", 3), votes=33)
    log.too_large(None)
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert _slow("copy_follower.delta_file_fallback") == (times + 1, keys + 2)


async def test_a_fold_told_a_confirmed_file_holds_its_rows(_volume: Path) -> None:
    """Flips if the writer's fold never hears a failed load request's rows that committed once the writer confirmed
    its file: a load hands its caller only the requests that landed whole, so every full published after would lack
    them."""
    workers = ProcessWorkers(workers=1, name="test confirmed folds")
    try:
        publish_full_manifest(_volume, term=1, tables={_TABLE: FullTable(version="inc:0")})
        folds = DeltaFolds(
            _volume,
            [FoldedTable.of(_WRITER_SCHEMA, scope=("state", "state:"))],
            retention="delete",
            copies=NO_COPIES,
            workers=workers,
        )
        # the writer's own commit first, as under the lease: the fold's term is the writer's
        earlier = _save(_volume, "earlier", ("rows", [_row("VA", 99, 9, "new", _LATER)], list(_NAMES)))
        folds.committed({_TABLE: earlier}, {_TABLE: "inc:1"}, version=2, in_flight_from=None)
        delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
        delta.rows([_row("VA", 100, 1, "new", _LATER)], list(_NAMES))
        name = write_delta_file(_volume, delta, "confirmed", confirmed=True)
        folds.confirmed(_TABLE, file=name, epoch="inc:2")
        await asyncio.wait_for(folds.wait(), timeout=_HANG_SECONDS)
        await folds.close()
    finally:
        await workers.close()
    manifest = current_full_manifest(_volume)
    assert manifest is not None
    (part,) = [part for part in manifest.tables[_TABLE].parts if part.scope == "state:VA"]
    assert sorted(read_volume_file(_volume / part.whole_file).column("geo_id").to_pylist()) == [99, 100]


# --- a load's intent record, written before its first commit (Pace's ruling of 2026-11-23) ------------------------------

_HUB = "write-ledger.aibots.hub-0195f3"


class _Beats:
    """the writer beats as ``lost_writes.WriterBeats`` reads them: each kept key, and every key asked after."""

    def __init__(self, *kept: str) -> None:
        self.kept = frozenset(kept)
        self.asked: list[str] = []

    async def gone(self, key: str) -> bool:
        self.asked.append(key)
        return key not in self.kept


def _intent_world(
    beats: _Beats | None, answers: list[str], folds: _Confirmed | None = None
) -> tuple[tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower], _L3, list[DeltaRecreator]]:
    """a copy whose writer is the recreator below, reading the hub's beats and walking the log for a superseding
    record; every answer the writer gave the copy kept in ``answers``."""
    recreator: list[DeltaRecreator] = []

    async def recreate(table: str, file: str, epoch: str) -> str:
        answer = await recreator[0].recreate(table, file, epoch)
        answers.append(answer)
        return answer

    world = _world(recreate=recreate)
    l3, log, _lock, _backend, _follower = world
    writer_l3 = _writer_l3(l3)
    recreator.append(
        DeltaRecreator(
            [FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)],
            writer_l3,
            log,
            folds=folds,
            page_size=50,
            writers=beats,
            generations=log,
        )
    )
    return world, writer_l3, recreator


def _load_file(volume: Path, write: str, rows: Sequence[dict[str, Any]]) -> str:
    """the pod's file for a load request of VA (an upsert): every row the request sends."""
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.rows(rows, list(_NAMES))
    return write_delta_file(volume, delta, write)


async def test_a_hub_crash_after_one_commit_leaves_the_intent_copies_wait_with_no_l3_read_and_the_writer_confirms_once_it_is_gone(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a hub that crashed after its first 50k commit leaves rows no record names, if a copy applies the
    request's own file (rows L3 never took) or reads L3 while the hub may still be loading, if the writer confirms the
    file while the hub's beat is kept (a hub still copying), or if it never confirms it once the beat is gone. The
    intent record names the file unconfirmed beside the hub's beat key; the copy waits (``file_unconfirmed``) and asks;
    the writer answers ``pending`` while the beat is kept, then, the beat deleted (the platform's recovery declared the
    hub dead), reads the request's keys from L3 by key once and writes the file confirmed; the copy is then current."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    beats, answers, folds = _Beats(_HUB), list[str](), _Confirmed()
    world, writer_l3, _ = _intent_world(beats, answers, folds)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    held = _copy(backend)
    sent = [_row("VA", 100, 1, "new", _LATER), _row("VA", 101, 2, "new", _LATER)]
    file = _load_file(_volume, "intent", sent)
    intent = await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_writer=_HUB
    )
    # the first transaction committed (its leading rows), then the hub died: no record of its own follows
    l3.insert([sent[0]])
    lock.commit("state:VA")

    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: answers.count("pending") >= 3), timeout=_HANG_SECONDS)

    assert "file_unconfirmed" in follower.status().waiting_for_file[_TABLE], "its own why, not key_not_in_file"
    assert _copy(backend) == held, "nothing of the request's file is applied while the hub may still be loading"
    assert l3.statements == 0 and writer_l3.statements == 0, "no copy and no writer reads L3 while the hub is alive"
    assert not read_delta_file_keys(_volume / file).confirmed, "never confirmed over a hub still copying"
    assert set(answers) == {"pending"} and set(beats.asked) == {_HUB}

    beats.kept = frozenset()
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert await _same_now(backend, l3), "the copy holds what L3 holds: the committed row, not the one L3 never took"
    assert l3.statements == 0
    assert writer_l3.statements == 1, "the writer read the request's keys from L3 by key, once"
    assert read_delta_file_keys(_volume / file).confirmed
    assert answers[-1] == "recreated" and folds.told == [(_TABLE, file, intent)]


async def test_a_normal_load_writes_the_intent_then_its_confirmed_record_and_is_applied_once_from_the_later_record(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the hub's confirmed record does not supersede its intent: the copy waiting for the hub's death (for
    ever, the hub being alive), the writer reading L3 or rewriting the hub's own file, or the file applied twice (once
    for the intent, once for the confirmed record). The copy ends the intent's wait with nothing heard
    (``superseded``) and applies the load from the confirmed record alone."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    beats, answers, folds = _Beats(_HUB), list[str](), _Confirmed()
    world, writer_l3, _ = _intent_world(beats, answers, folds)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    # the two places a load's file is heard by a copy, read from what each logs: a waited-for file read (its wait
    # ends "the file reads"), and the record the registry applies from its file
    caplog.set_level(logging.INFO, logger="threetears.core.collections")
    sent = [_row("VA", 100, 1, "new", _LATER), _row("VA", 101, 2, "new", _LATER)]
    file = _load_file(_volume, "whole", sent)
    intent = await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_writer=_HUB
    )
    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: "pending" in answers), timeout=_HANG_SECONDS)
    l3.insert(sent)
    confirmed = await log.advance_with_change(_TABLE, None, prefixes=[{"state": "VA"}], delta_file=file)
    lock.commit("state:VA")

    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert l3.statements == 0 and writer_l3.statements == 0
    assert answers[-1] == "superseded"
    said = [(record.getMessage(), getattr(record, "extra_data", {})) for record in caplog.records]
    applied = [
        data["epoch"] for message, data in said if message.startswith("a load's or a clear's epoch applied from")
    ]
    heard = [data["epoch"] for message, data in said if data.get("why") == "the file reads"]
    assert applied == [confirmed] and heard == [], "the file is applied once, at the confirmed record"
    assert not read_delta_file_keys(_volume / file).confirmed, "the hub's own file, left as it is"
    assert folds.told == [] and intent != confirmed


#: the lines a failed load request's file is said with, at WARNING; an intent record's load may still run and says none
_FAILED_LOAD_LINES = (
    "a failed load request's epoch names its file unconfirmed: copies wait for the writer to write it again from L3, "
    "reading nothing from L3 themselves",
    "an epoch's delta file cannot be had: each copy of the table waits for the writer to recreate it, reading nothing "
    "from L3",
    "a copy follower's table waits for a delta file: its changes are held, nothing is read from L3, and the writer is "
    "asked to recreate it; every other table is followed meanwhile",
    "a copy follower asked the writer to recreate a delta file",
)


def _said(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int]]:
    """each line said, with its level."""
    return [(record.getMessage(), record.levelno) for record in caplog.records]


@pytest.mark.parametrize("record", ["intent", "failed"])
async def test_a_running_loads_intent_is_said_at_info_as_running_and_a_failed_load_keeps_its_warnings(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, record: str
) -> None:
    """Flips if a load's intent record heard before its confirming record is said as a failed load (dev 2026-12-14:
    27 healthy loads in 15 minutes each logged "a failed load request" and its wait, ask and drop at WARNING), or if a
    truly failed load's record loses its WARNING lines or their text. Wording only: the intent's wait, ask and L1 drop
    are a failed load's, as before (the other tests here)."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    beats, answers, folds = _Beats(_HUB), list[str](), _Confirmed()
    world, _writer_l3, _ = _intent_world(beats, answers, folds)
    l3, log, lock, _backend, follower = world
    await _warmed(world)
    caplog.set_level(logging.INFO, logger="threetears.core.collections")
    sent = [_row("VA", 100, 1, "new", _LATER), _row("VA", 101, 2, "new", _LATER)]
    file = _load_file(_volume, record, sent)
    l3.insert([sent[0]])
    if record == "intent":
        await log.advance_with_change(
            _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_writer=_HUB
        )
        lock.commit("state:VA")
        await follower.catch_up()
        await asyncio.wait_for(_until(lambda: "pending" in answers), timeout=_HANG_SECONDS)
        said = _said(caplog)
        assert not [line for line in said if line[0] in _FAILED_LOAD_LINES], "a running load is said as no failure"
        assert not [line for line in said if "derived copies read it again" in line[0]], "the copy reads nothing"
        assert (
            "a load's intent record names its file unconfirmed while its load may still run: copies hold its states "
            "until the load's confirming record or the writer's answer, reading nothing from L3",
            logging.INFO,
        ) in said
        assert (
            "a load's intent record's delta file is not confirmed yet: each copy of the table waits for the load's "
            "confirming record or the writer's answer, reading nothing from L3",
            logging.INFO,
        ) in said
        assert (
            "a copy follower's table holds a running load's states until its confirming record or the writer's "
            "answer: nothing is read from L3; every other table is followed meanwhile",
            logging.INFO,
        ) in said
        assert ("a copy follower asked the writer about a running load's delta file", logging.INFO) in said
        assert (
            "a load's partition reached this process: its rows under the reach left L1, derived copies wait for its "
            "delta file",
            logging.INFO,
        ) in said
        follower.stop()
        return
    await log.advance_with_change(_TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file)
    lock.commit("state:VA")
    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    said = _said(caplog)
    for line in _FAILED_LOAD_LINES:
        assert (line, logging.WARNING) in said, line
    assert not [line for line in said if "running load" in line[0] or "intent record" in line[0]]


async def test_a_load_the_hub_answered_failed_after_its_intent_is_confirmed_at_the_hubs_own_record_while_it_lives(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the hub's own record of a failed load (unconfirmed, naming no writer) does not supersede its intent:
    the copy then waits for a live hub's death, or the swallowed wait never applies the rows that committed. The wait
    moves to the hub's record, which the writer confirms from L3 at once."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    beats, answers, folds = _Beats(_HUB), list[str](), _Confirmed()
    world, writer_l3, _ = _intent_world(beats, answers, folds)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    sent = [_row("VA", 100, 1, "new", _LATER), _row("VA", 101, 2, "new", _LATER)]
    file = _load_file(_volume, "failed", sent)
    await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_writer=_HUB
    )
    l3.insert([sent[0]])
    stopped = await log.advance_with_change(_TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file)
    lock.commit("state:VA")

    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert l3.statements == 0 and writer_l3.statements == 1
    assert folds.told == [(_TABLE, file, stopped)], "confirmed once, at the hub's own record"
    assert "pending" not in answers, "a hub still alive is never waited on once its own record names the file"


async def test_a_writer_given_no_beats_never_confirms_an_intent_the_hub_has_not_superseded(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a writer that reads no beats confirms an intent record over a hub that may still be loading."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    answers: list[str] = []
    world, writer_l3, _ = _intent_world(None, answers)
    l3, log, lock, _backend, follower = world
    await _warmed(world)
    file = _load_file(_volume, "nobeats", [_row("VA", 100, 1, "new", _LATER)])
    await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_writer=_HUB
    )
    lock.commit("state:VA")
    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: answers.count("pending") >= 2), timeout=_HANG_SECONDS)
    assert writer_l3.statements == 0 and not read_delta_file_keys(_volume / file).confirmed
    follower.stop()


@pytest.mark.parametrize("landed", [True, False], ids=["some_rows_landed", "no_rows_landed"])
async def test_a_failed_load_that_replaced_a_prefix_leaves_the_copy_equal_to_l3_once_its_readable_file_is_confirmed(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    """Flips if a copy keeps rows L3 deleted once the writer confirms a failed load's readable file: the load replaced
    VA (cleared it, then wrote rows), its clear and perhaps its leading rows committed, then its hub died. The copy
    held VA's old rows; it waits on the unconfirmed file (``file_unconfirmed``), and once the hub's beat is gone the
    writer confirms the file. The copy must then hold exactly what L3 holds: VA's old rows gone, the landed row present,
    the row L3 never took absent; with nothing read from L3 by the copy, and the writer reading VA alone, by the prefix.
    """
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    beats, answers, folds = _Beats(_HUB), list[str](), _Confirmed()
    world, writer_l3, _ = _intent_world(beats, answers, folds)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    old_va = [row for row in _copy(backend) if row[0] == "VA"]
    assert old_va, "the copy holds VA's old rows"
    sent = [_row("VA", 100, 1, "new", _LATER), _row("VA", 101, 2, "new", _LATER)]
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.clears([{"state": "VA"}])
    delta.rows(sent, list(_NAMES))
    file = write_delta_file(_volume, delta, "replaced")
    await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_writer=_HUB
    )
    # the load's first transaction committed its clear of VA (and, when some landed, its leading row); then the hub died
    l3.delete_state("VA")
    if landed:
        l3.insert([sent[0]])
    lock.commit("state:VA")
    beats.kept = frozenset()

    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert answers[-1] == "recreated", answers
    held = _copy(backend)
    assert not [row for row in held if row in old_va], "the copy kept VA rows L3 deleted"
    assert (("VA", 100) in [row[:2] for row in held]) is landed
    assert ("VA", 101) not in [row[:2] for row in held], "a row L3 never took"
    assert await _same_now(backend, l3), "the copy holds exactly what L3 holds"
    assert l3.statements == 0, "the copy read L3"
    assert writer_l3.statements == 1, "the writer read VA by the prefix, once, and no key apart"
    assert read_delta_file_keys(_volume / file).confirmed
    assert read_delta_file_keys(_volume / file).prefixes == ({"state": "VA"},), "the confirmed file says the clear"
    follower.stop()


async def test_two_commits_of_one_key_appended_out_of_row_epoch_order_leave_the_copy_holding_l3s_row(
    _volume: Path,
) -> None:
    """Flips if a copy keeps a row L3 does not (diagnosis 2026-12-04, "same-row order"; reports
    design-delta-save-overlaps-the-copy.md). L3 keeps the newest row epoch per key (ddl/row_epoch.py:3-4); the log
    orders commits by when their record was appended, after COMMIT. Here w1 writes (VA, 1) at a lower row epoch and w2
    at a higher one, so L3 holds w2's row; w2's record lands first and w1's lands after it (w1's advance failed or ran
    out of the commit's time and the writer ledger's backstop made it again later: hub proxy.py _hand_over_unreached,
    write_ledger.repair_pending). The copy applies w1's file last and holds w1's row, and nothing says it is behind."""
    world = _world(stamped=True)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    every = [*_NAMES, "epoch"]
    # each file row carries its L3 row epoch, as every reports delta-file table's rows do: 12 for w1, 20 for w2
    older = {**_row("VA", 1, 11, "w1 at row epoch 12"), "epoch": 12}
    newer = {**_row("VA", 1, 22, "w2 at row epoch 20"), "epoch": 20}
    first = _save(_volume, "w1", ("rows", [older], every), types=_STAMPED_TYPES)
    second = _save(_volume, "w2", ("rows", [newer], every), types=_STAMPED_TYPES)
    # L3: newest row epoch wins, whatever the commit or append order: w2's version is the one a read finds
    l3.update(("VA", 1), votes=22, note="w2 at row epoch 20", epoch=20)
    # the log: w2's record appended first, w1's after it
    log.commit([("VA", 1)], delta_file=second)
    log.commit([("VA", 1)], delta_file=first)
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert _instants(_copy(backend)) == _instants(l3.held()), "the copy holds a row L3 does not"


async def test_a_late_upsert_older_than_a_delete_of_its_key_in_one_pass_leaves_the_copy_without_the_key(
    _volume: Path,
) -> None:
    """Flips if the copy's merge brings back a key deleted at row epoch 20 when, in the same pass, a late record's file
    upserts it at 12 (L3's gone version at 20 is the key's newest, so L3 holds no row). The copy's twin of the
    HeldDeltaRows rule (2026-12-05, build-order step 6). Only within one pass: a late upsert in a later pass needs the
    record of recent deletes (step 8)."""
    world = _world(stamped=True)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    deleted = TableDelta(name=_TABLE, types=_STAMPED_TYPES, key=_KEY, stamps=True)
    deleted.deletes([("VA", 1)], epoch=20)
    second = write_delta_file(_volume, deleted, "w2")
    late = {**_row("VA", 1, 11, "w1 at row epoch 12"), "epoch": 12}
    first = _save(_volume, "w1", ("rows", [late], [*_NAMES, "epoch"]), types=_STAMPED_TYPES)
    l3.delete(("VA", 1))
    # the log: the delete's record first, the late upsert's after it
    log.commit([("VA", 1)], delta_file=second)
    log.commit([("VA", 1)], delta_file=first)
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert ("VA", 1) not in [row[:2] for row in _copy(backend)]
    assert await _same_now(backend, l3)
    assert l3.statements == 0
    follower.stop()


def _held_epochs(backend: DuckDBBackend) -> dict[tuple[str, int], int | None]:
    """each key the copy holds and the row epoch it holds it at (a stamped world's)."""
    with backend.read_snapshot() as cursor:
        held = cursor.execute(f"SELECT state, geo_id, epoch FROM {_TABLE}").fetchall()  # noqa: S608
    return {(state, geo): epoch for state, geo, epoch in held}


def _l3_epochs(l3: _L3) -> dict[tuple[str, int], int | None]:
    """each key L3 holds and its row epoch (a stamped world's)."""
    held = l3.db.execute(f"SELECT state, geo_id, epoch FROM {_TABLE}").fetchall()  # noqa: S608
    return {(state, geo): epoch for state, geo, epoch in held}


async def test_a_copy_holding_the_row_epoch_holds_l3s_epoch_for_every_row_it_reads_from_l3(_volume: Path) -> None:
    """Flips if a copy holding the row epoch (the owner's ruling of 2026-12-05) leaves it out of a read from L3, or
    holds any value but L3's: the first warm's read of the table, a keys-only file's keys read by key (a key that
    moved and one named that did not), and a record naming no file (an older writer's) read by key. The epoch is a copy
    column like any other, selected by the keyed read (``_KeyedRead.types``)."""
    world = _world(stamped=True)
    l3, log, lock, backend, follower = world
    rows = [_row("VA", i, 10 + i) for i in range(5)] + [_row("IL", i, 20 + i) for i in range(5)]
    l3.insert(rows)
    # each row at its own epoch, so a copy holding another row's (or none) is told apart
    l3.db.execute(f"UPDATE {_TABLE} SET epoch = 100 + geo_id + CASE WHEN state = 'IL' THEN 10 ELSE 0 END")  # noqa: S608
    log.commit([(row["state"], row["geo_id"]) for row in rows])
    await follower.warm()
    assert await follower.catch_up()
    assert _held_epochs(backend) == _l3_epochs(l3), "the warm's read"
    l3.statements = 0
    before = {why: _fallbacks(why) for why in ("keys_only_file", "no_file_named")}
    # a keys-only file (lost-write recovery's): VA 1 moved at epoch 31, IL 2 named and unchanged
    l3.update(("VA", 1), votes=99, epoch=31)
    keys = [("VA", 1), ("IL", 2)]
    name = await _keys_only(_volume, keys)
    log.count += 1
    token = f"inc:{log.count}"
    log.records[token] = EpochChange(
        table=_TABLE,
        token=token,
        rows=[ChangedRow(ids=[state, str(geo)]) for state, geo in keys],
        delta_file=name,
        delta_file_keys_only=True,
    )
    # a record naming no file (an older writer's): VA 3 moved at epoch 41
    l3.update(("VA", 3), votes=77, epoch=41)
    log.commit([("VA", 3)])
    lock.commit("state:VA", "state:IL")

    assert await follower.catch_up()
    # the record naming no file is taken alone, by the pass after the keys-only file's (v0.96.6's rule, kept at the
    # fold: CopyFollower._take_files_of, which pokes that pass)
    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert _held_epochs(backend) == _l3_epochs(l3)
    assert _held_epochs(backend)[("VA", 1)] == 31 and _held_epochs(backend)[("VA", 3)] == 41
    assert {why: _fallbacks(why) - before[why] for why in before} == {"keys_only_file": 2, "no_file_named": 1}
    follower.stop()


async def test_a_copy_holding_the_row_epoch_takes_each_applied_file_rows_epoch_through_its_merge(_volume: Path) -> None:
    """Flips if a copy holding the row epoch keeps a held key's first epoch when a later file rewrites its row, holds
    any epoch but the file's for a key a file inserted, or moves the epoch of a key no file names: end to end through
    the copy's merge, with no L3 statement. The files' rows carry their epoch but no write's set names it (immutable on
    a versioned table, as every reports delta-file table is), so the merge takes it from the applied row whatever the
    set (``HeldDeltaRows._changes``, 2026-12-05)."""
    world = _world(stamped=True)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    assert set(_held_epochs(backend).values()) == {1}, "the warm's rows, at L3's epoch 1"
    updated = {**_row("VA", 1, 50, "second"), "epoch": 20}
    inserted = {**_row("VA", 500, 7, "new", _LATER), "epoch": 21}
    first = _save(_volume, "w1", ("rows", [updated, inserted], list(_NAMES)), types=_STAMPED_TYPES)
    l3.update(("VA", 1), votes=50, note="second", epoch=20)
    l3.insert([inserted])
    l3.update(("VA", 500), epoch=21)
    log.commit([("VA", 1), ("VA", 500)], delta_file=first)
    # a later write of votes alone: its set names neither the note nor the epoch
    again = {**_row("VA", 1, 60, None), "epoch": 25}
    second = _save(_volume, "w2", ("rows", [again], ["state", "geo_id", "votes"]), types=_STAMPED_TYPES)
    l3.update(("VA", 1), votes=60, epoch=25)
    log.commit([("VA", 1)], delta_file=second)
    lock.commit("state:VA")

    assert await follower.catch_up()

    assert await _same_now(backend, l3)
    assert _held_epochs(backend) == _l3_epochs(l3)
    assert {key: epoch for key, epoch in _held_epochs(backend).items() if epoch != 1} == {
        ("VA", 1): 25,
        ("VA", 500): 21,
    }
    assert l3.statements == 0
    follower.stop()


# --- a stopped load known to have landed nothing (2026-12-03) -----------------------------------

#: the hub's outcome of a load that stopped in its first file's first transaction: nothing committed, nothing in doubt
_NOTHING_LANDED = {
    "rows_committed": 0,
    "whole_files": 0,
    "stopped_file": 0,
    "stopped_file_rows": 0,
    "rows_in_doubt": 0,
    "not_started_from": 1,
}


def _waited() -> float:
    return REGISTRY.get_sample_value("collection_unconfirmed_delta_files_waited_total", {"table": _TABLE}) or 0.0


@pytest.mark.parametrize("file_kept", [True, False], ids=["file_on_volume", "file_swept"])
async def test_a_stopped_load_that_landed_nothing_is_confirmed_empty_with_no_l3_read(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, file_kept: bool
) -> None:
    """Flips if the writer confirms a stopped load whose record says nothing landed (0 committed, no COMMIT in doubt) by
    reading the request's keys from L3 (cobalt prod 2026-12-03: every key of the request read back for 0 rows), if a
    swept file sends the table to a recovery by key, or if the copy applies the request's own rows (L3 never took them).
    The copy applies nothing and waits for nothing (before 0.96.6, every copy held the load's states and asked the
    writer every few seconds), sending one ask it never waits on (0.96.6's migrate step for a 0.96.5 writer); the
    writer writes the file again empty and confirmed, reading nothing from L3, and hands it to its fold's deletes at the
    record's epoch, never to its folding (told to the fold it raced the sweep, and folded it shares
    no state, so nothing ever deleted it) and never to the bare orphan sweep (a copy built before the rule, asking
    too, reads it after the answer)."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    answers, folds = list[str](), _Confirmed()
    world, writer_l3, recreator = _intent_world(None, answers, folds)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    held = _copy(backend)
    file = _load_file(_volume, "stopped", [_row("VA", 100, 1, "new", _LATER), _row("VA", 101, 2, "new", _LATER)])
    if not file_kept:
        (_volume / file).unlink()
    stopped = await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_outcome=_NOTHING_LANDED
    )
    lock.commit("state:VA")
    waited = _waited()

    assert await follower.catch_up(), "current at once: nothing of the request landed"
    assert not follower.status().waiting_for_file, "nothing waited for"
    # 0.96.6: one ask, never waited on (the migrate step for a 0.96.5 writer), answered by the empty confirm. The copy
    # sends it on a task of its own and the writer answers once its empty file is written and fsynced, so the test
    # waits for the answer, not for a fixed time
    await asyncio.wait_for(_until(lambda: bool(answers)), timeout=_HANG_SECONDS)
    await asyncio.sleep(0.05)  # a few of the copy's poll intervals more, in which a second ask would be sent
    assert answers == ["recreated"], "one ask, never sent again"
    assert _waited() == waited

    assert writer_l3.statements == 0, "the writer read nothing from L3: nothing of the request landed"
    assert l3.statements == 0, "a copy never reads a failed load request's rows from L3"
    assert _copy(backend) == held and await _same_now(backend, l3), "nothing of the request's file applied"
    # a copy built before the rule still asks: the writer confirms it empty, reading nothing from L3
    answers.append(await recreator[0].recreate(_TABLE, file, stopped))
    assert writer_l3.statements == 0
    assert read_delta_file_keys(_volume / file).confirmed
    assert read_delta_file(_volume / file).changes == []
    # 0.96.6: confirmed empty by the copy's one ask already, so the later ask finds it so
    assert answers[-1] == "present" and folds.told == [], "the fold is never told: the file holds nothing"
    # 0.96.6: the fold's to delete once every copy is past the record, never the bare orphan sweep's
    assert file not in delta_files.OWN_DELTA_SAVES.orphans
    assert (file, stopped) in delta_files.OWN_DELTA_SAVES.take_landed_nothing([_TABLE])


class _CountedLog:
    """the epoch log as the writer reads it: each read of a record or a walk counted."""

    def __init__(self, log: _Log) -> None:
        self.log = log
        self.reads = 0

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        self.reads += 1
        return await self.log.change(table_name, token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.reads += 1
        return await self.log.changes_after(table_name, after, upto)


async def test_every_copys_one_ask_for_a_load_that_landed_nothing_costs_the_writer_no_l3_and_no_log_read(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if each copy's one ask for a stopped load whose record says nothing landed (0.96.6: every copy sends one,
    the migrate step for a 0.96.5 writer) costs the writer a read of L3 or of the epoch log, or writes the file more
    than once. The writer's own registry heard the record, so it answers from that: the first ask writes the file empty
    and confirmed, every later one reads only its keys and is answered ``present``."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    writes: list[str] = []
    real_write = delta_files.write_delta_file

    def counted_write(root: Path, delta: TableDelta, write_id: str, **kwargs: Any) -> str:
        writes.append(write_id)
        return real_write(root, delta, write_id, **kwargs)

    monkeypatch.setattr(delta_recreate, "write_delta_file", counted_write)
    recreator: list[DeltaRecreator] = []
    answers: list[str] = []

    async def recreate(table: str, file: str, epoch: str) -> str:
        answer = await recreator[0].recreate(table, file, epoch)
        answers.append(answer)
        return answer

    world = _world(recreate=recreate)
    l3, log, lock, _backend, follower = world
    writer_l3, counted = _writer_l3(l3), _CountedLog(log)
    followed = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
    recreator.append(DeltaRecreator([followed], writer_l3, counted, page_size=50))
    await _warmed(world)
    file = _load_file(_volume, "every_copy", [_row("VA", 100, 1, "new", _LATER)])
    stopped = await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_outcome=_NOTHING_LANDED
    )
    lock.commit("state:VA")

    assert await follower.catch_up()
    await asyncio.wait_for(_until(lambda: bool(answers)), timeout=_HANG_SECONDS)
    # every other copy's one ask, some meeting, some after
    await asyncio.gather(*(recreate(_TABLE, file, stopped) for _ in range(5)))
    for _ in range(3):
        await recreate(_TABLE, file, stopped)

    assert answers == ["recreated"] + ["present"] * 8
    assert counted.reads == 0, "answered from the record the writer's registry heard, never the log read again"
    assert writer_l3.statements == 0 and l3.statements == 0
    assert writes == [Path(file).stem], "written empty once"
    assert read_delta_file(_volume / file).changes == []
    delta_files.OWN_DELTA_SAVES.take_landed_nothing([_TABLE])
    follower.stop()


async def test_a_stopped_load_that_landed_nothing_ends_the_wait_for_its_intent_with_no_ask(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy already waiting for a load's intent record (the hub alive, loading) keeps waiting, or asks the
    writer to confirm the file from L3, once the hub's own record says the load stopped with nothing landed
    (cobalt prod 2026-12-03): the record ends the intent's wait as a later record naming the file does, and changes
    no row; the copy applies none of the request's rows and reads nothing from L3. Its one ask for the stop (0.96.6's
    migrate step) is never waited on, and the writer confirms the file empty with no L3 read."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    beats, answers, folds = _Beats(_HUB), list[str](), _Confirmed()
    world, writer_l3, _ = _intent_world(beats, answers, folds)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    held = _copy(backend)
    file = _load_file(_volume, "intent_nothing", [_row("VA", 100, 1, "new", _LATER)])
    await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_writer=_HUB
    )
    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: "pending" in answers), timeout=_HANG_SECONDS)
    waited = _waited()
    await log.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=file, unconfirmed_outcome=_NOTHING_LANDED
    )
    lock.commit("state:VA")

    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert _waited() == waited, "the stopped record is never waited for"
    # 0.96.6: the stop's one ask, never waited on, is answered by the empty confirm: nothing read, nothing folded
    await asyncio.wait_for(_until(lambda: "recreated" in answers), timeout=_HANG_SECONDS)
    assert answers.count("recreated") == 1 and read_delta_file(_volume / file).changes == [], "confirmed empty"
    assert folds.told == [] and writer_l3.statements == 0 and l3.statements == 0
    delta_files.OWN_DELTA_SAVES.take_landed_nothing([_TABLE])
    assert _copy(backend) == held and await _same_now(backend, l3), "nothing of the request's file applied"


@pytest.mark.parametrize(
    ("scopes", "told"),
    [([EVERY_STATE_NAMED], ()), ([EVERY_STATE_NAMED, "state:VA"], ("state:VA",)), (["state:VA"], None), (None, None)],
    ids=["complete_none", "complete_va", "not_complete", "unnamed"],
)
async def test_a_lost_file_of_a_commit_marked_complete_naming_no_state_tells_the_copy_no_state_to_reload(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, scopes: list[str] | None, told: tuple[str, ...] | None
) -> None:
    """Flips if a copy told of a lost file whose record marks its states complete and names none (a commit that wrote
    no row) is told None, which it reloads as the whole table, instead of no state; or if a record not
    known complete stops being told None."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    registry, wanted = _told_wanted()
    world = _world(notes=_Notes(), registry=registry)
    _l3, log, lock, _backend, follower = world
    await _warmed(world)
    lost = f"{_TABLE}/lost-scopes.arrow"
    log.too_large(lost, scopes=scopes)
    lock.commit("state:VA")

    await follower.catch_up()

    assert [(file.file, file.scopes) for file in wanted] == [(lost, told)]
    follower.stop()


@pytest.mark.parametrize("landed", ["nothing", "in_doubt", "no_outcome"])
async def test_a_process_with_no_copy_drops_nothing_for_a_stopped_load_that_landed_nothing(
    monkeypatch: pytest.MonkeyPatch, landed: str
) -> None:
    """Flips if a process with no copy (the hub, another pod) drops a stopped load's key prefixes from its
    caches when the record says nothing of the load landed, so each key under them is read through from L3 again for a
    load that changed no row; or if it stops dropping them for an outcome naming a COMMIT in doubt, or for none."""
    registry = CollectionRegistry()
    dropped: list[Sequence[Mapping[str, str]]] = []

    async def drop_partitions(table: str, prefixes: Sequence[Mapping[str, str]], *, reason: str) -> None:
        dropped.append(prefixes)

    monkeypatch.setattr(registry, "drop_partitions", drop_partitions)
    outcome = {"nothing": _NOTHING_LANDED, "in_doubt": {**_NOTHING_LANDED, "rows_in_doubt": 2}, "no_outcome": None}
    await registry.apply_epoch_change(
        EpochChange(
            table=_TABLE,
            token="inc:2",
            whole_table=True,
            prefixes=[{"state": "VA"}],
            delta_file=f"{_TABLE}/stopped.arrow",
            delta_file_unconfirmed=True,
            unconfirmed_outcome=outcome[landed],
        )
    )
    assert dropped == ([] if landed == "nothing" else [[{"state": "VA"}]])


async def test_a_stopped_load_with_a_commit_in_doubt_is_still_confirmed_from_l3(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an outcome naming rows in doubt (a COMMIT sent and failed, its rows in L3 or not) is confirmed without
    reading L3: a row that landed would be missed by every copy."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    answers, folds = list[str](), _Confirmed()
    world, writer_l3, _ = _intent_world(None, answers, folds)
    l3, log, lock, backend, follower = world
    await _warmed(world)
    sent = [_row("VA", 100, 1, "new", _LATER), _row("VA", 101, 2, "new", _LATER)]
    file = _load_file(_volume, "doubt", sent)
    l3.insert(sent)  # the COMMIT in doubt did land
    await log.advance_with_change(
        _TABLE,
        None,
        prefixes=[{"state": "VA"}],
        unconfirmed_delta_file=file,
        unconfirmed_outcome={**_NOTHING_LANDED, "rows_in_doubt": 2},
    )
    lock.commit("state:VA")

    await follower.catch_up()
    await asyncio.wait_for(_until(lambda: not follower.status().waiting_for_file), timeout=_HANG_SECONDS)
    assert await follower.catch_up()

    assert writer_l3.statements == 1, "the writer read the request's keys from L3 by key, once"
    assert await _same_now(backend, l3), "the copy holds the rows that landed"


# --- a restored change log's record (EpochChange.restored) where no writer's full can answer it ----------------------


class _BracketsAsked(_Notes):
    """:class:`_Notes`, keeping each bracket it was asked for."""

    def __init__(self, keys: Sequence[tuple[str, ...]] = ()) -> None:
        super().__init__(keys)
        self.brackets: list[tuple[datetime, datetime]] = []

    async def noted_keys(self, table: str, **kwargs: Any) -> NotedKeysPage:
        self.brackets.append(kwargs["noted_between"])
        return await super().noted_keys(table, **kwargs)


#: the restored record's bracket start: the restore's floor, long before the copy's own point
_RESTORE_FLOOR = datetime(2026, 11, 4, 1, 0, tzinfo=UTC)


def _restored_record(world: tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower]) -> str:
    """a restored log's record of the table, as a copy carried over to it walks it: a row written in L3 since the
    restore's floor, the record keys unknown with the restore's bracket, no file, no scopes; its epoch."""
    l3, log, _lock, _backend, _follower = world
    l3.insert([_row("VA", 50, 500)])
    log.count += 1
    token = f"inc:{log.count}"
    log.records[token] = EpochChange(
        table=_TABLE, token=token, keys_unknown=True, noted_between=(_RESTORE_FLOOR, _LATER), restored=True
    )
    return token


async def test_a_copy_of_a_table_not_in_delta_files_still_pages_a_restored_records_bracket() -> None:
    """Flips if a copy of a table that does not opt in to delta files stops paging a restored record's bracket. It has
    no writer's full to wait for, and dropping it would read the table whole from L3, so its paging stays as it was:
    the bracket's keys read by key, the copy current. Reports opts every table its pods copy into delta files."""
    notes = _BracketsAsked([("VA", "50")])
    world = _world(delta_files=False, notes=notes)
    await _warmed(world)
    l3, _log, _lock, backend, follower = world
    _restored_record(world)
    assert await follower.catch_up()
    assert notes.brackets == [(_RESTORE_FLOOR, _LATER)], "the restored record's bracket was not paged as before"
    assert follower.status().behind == {}
    assert await _same_now(backend, l3)


async def test_a_delta_file_copy_not_started_from_the_volume_reads_a_restored_record_from_its_own_point() -> None:
    """Flips if a copy of an opted-in table that does not start from the volume (no writer's full to wait for) pages a
    restored record's bracket from the restore's floor, or stays behind on it: it reads the change notes from its own
    last-current point (less the restore's margin), by key, and is current."""
    notes = _BracketsAsked([("VA", "50")])
    world = _world(notes=notes)
    # the copy's last-current point is the clock a warm-up pass read, so it lies between these two reads; a bracket
    # start within (latest - 11 min, earliest - 9 min] is therefore within (point - 11 min, point - 9 min]
    earliest = datetime.now(UTC)
    await _warmed(world)
    latest = datetime.now(UTC)
    l3, _log, _lock, backend, follower = world
    _restored_record(world)
    assert await follower.catch_up()
    assert len(notes.brackets) == 1
    since, _until = notes.brackets[0]
    assert since > _RESTORE_FLOOR, "the restored record's bracket was paged from the restore's floor"
    assert latest - timedelta(minutes=11) < since <= earliest - timedelta(minutes=9)
    assert follower.status().behind == {}
    assert await _same_now(backend, l3)


# --- every change heard is held by file name; a write's states stay in their files (decision 58, 2026-12-07) ---------

#: keys a commit of the held-by-file tests changes: the diagnosis's 100,000 a load (local run 16, 2026-12-07)
_HELD_ROWS = 100_000

#: the held-by-file tests' L3 page: the production rail's (it answers at most L3_RAIL_ROW_CAP rows a call, so a
#: follower pages one under it), not _world's 50, so their night-sized work runs the production path's page count.
#: Measured 2026-12-15 (macOS arm64, quiet, local): at 50 rows a page the first catch-up of the 200,000-row table
#: took 16.4 s and the drain of twenty 100,000-key files after the write 43.7 s (61 s the test; 155 s on the pool,
#: past the 347 s stall bound on a loaded CI runner); every other phase together under 1 s
_HELD_PAGE = L3_RAIL_ROW_CAP - 1


def _commit_votes(
    world: tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower], volume: Path, n: int, keys: int = _HELD_ROWS
) -> str:
    """the writer's commit ``n``: VA's first ``keys`` keys' votes set to ``n``, its file saved and L3 written before the
    record, keys unknown (too many to list), as a bulk load's. Its file's name. A test's own setup, run on a thread."""
    l3, log, _lock, _backend, _follower = world
    rows = pa.table(
        {
            "state": pa.array(["VA"] * keys, pa.string()),
            "geo_id": pa.array(range(keys), pa.int64()),
            "votes": pa.repeat(pa.scalar(n, pa.int64()), keys),
            "note": pa.nulls(keys, pa.string()),
            "date_created": pa.nulls(keys, pa.string()),
        }
    )
    name = _save_arrow(volume, f"held{n}", rows, ["state", "geo_id", "votes"])
    l3.db.execute(f"UPDATE {_TABLE} SET votes = ? WHERE state = 'VA' AND geo_id < ?", [n, keys])  # noqa: S608
    log.too_large(name, scopes=["state:VA"])
    return name


async def _held_world(volume: Path) -> tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower]:
    """a copy current at L3's ``_LOOP_ROWS`` rows of VA and none of IL, paging L3 at the production rail's page."""
    world = _world(page_size=_HELD_PAGE)
    l3, log, _lock, _backend, follower = world
    await asyncio.to_thread(_born, l3, log, [("VA", i) for i in range(5)])
    await follower.warm()
    assert await follower.catch_up()
    l3.statements = 0
    return world


#: the copy follower's holders of keys heard as Arrow (the process's memory report): heard, put back, parked behind a
#: write, parked for a load's wait, and heard with no epoch behind the changes held by file name
_KEY_HOLDERS = (
    "copy_follower.heard",
    "copy_follower.put_back",
    "copy_follower.write_parked",
    "copy_follower.light_parked",
    "copy_follower.after_files",
)


def _report_holders() -> dict[str, Any]:
    reporter = MemoryReporter("serving", read=lambda path: "", heap=lambda: None)
    return dict(reporter.report().holders)


async def _holders() -> dict[str, Any]:
    """the process's holders as its memory report reads them now, off the loop as the reporter's thread does (no
    /proc here: the holders alone)."""
    return await asyncio.to_thread(_report_holders)


async def _held_bytes(since: Mapping[str, Any]) -> int:
    """the bytes the process's copy followers keep alive as keys heard, past what they held at ``since`` (an earlier
    test's follower, never stopped, keeps what it held), as the memory report measures them."""
    now = await _holders()
    return sum(_bytes_of(now, name) - _bytes_of(since, name) for name in _KEY_HOLDERS)


def _bytes_of(holders: Mapping[str, Any], name: str) -> int:
    size = holders.get(name)
    return 0 if size is None else size.nbytes or 0


async def _until_current(follower: CopyFollower) -> None:
    """catch up until nothing of the table is pending, the passes a backlog past the bound takes, for at most
    :data:`_HANG_SECONDS`: a count of passes bounds the polls, not the writer's fsynced files they wait for."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HANG_SECONDS
    passes = 0
    while loop.time() < deadline:
        await follower.catch_up()
        passes += 1
        await asyncio.sleep(0.02)  # a file waited for is looked for every poll
        if not follower.status().pending and not follower.status().waiting_for_file:
            return
    raise AssertionError(f"still pending after {passes} passes in {_HANG_SECONDS:.0f} s: {follower.status()}")


async def test_a_write_holding_every_state_keeps_the_changes_heard_in_their_files_and_no_key_in_memory(
    _volume: Path,
) -> None:
    """Flips if a copy holds the keys it hears while a write in progress holds every state (local run 16, 2026-12-07:
    the copy fell behind back-to-back LSF loads, each holding all 560 scopes, and every key heard and not applied stayed
    in the serving process, put back after each take and parked behind each write, some 7.8M keys at 08:40 and 11.9M at
    08:55; its large-block floor rose from 48 MiB to 861 MiB and the pod was killed for memory). Twenty commits of
    100,000 keys heard over twenty passes under the write: the bytes held as keys stay what they were after the first,
    the changes are held as one entry a commit, and none is read. Once the write ends the copy reads them a pass's bound
    at a time and equals L3, with no L3 statement."""
    since = await _holders()
    world = await _held_world(_volume)
    l3, log, lock, backend, follower = world
    lock.held = frozenset({"state:VA", "state:IL"})
    jobs = len(_WORKERS.jobs)
    held: list[int] = []
    for n in range(20):
        await asyncio.to_thread(_commit_votes, world, _volume, 100 + n)
        await follower.catch_up()
        held.append(await _held_bytes(since))
    assert held == [held[0]] * 20, f"the bytes held as keys grew with the commits heard: {held}"
    assert held[0] == 0, f"a key was held while the write held its state: {held[0]} bytes"
    assert follower.status().pending == {_TABLE: 20 * _HELD_ROWS}
    assert follower.status().held_files == {_TABLE: 20}
    assert "held_files_job" not in _WORKERS.jobs[jobs:], "a file of a held state was read to be put back"
    # the copy's 200,000 rows read into Python and sorted: on a thread, as _same_now reads them (on the loop it held
    # one turn 0.274 s of loop-thread CPU in the pool, 2026-12-14; 0.08-0.16 s a take alone, on the base before
    # 990cba067's copy marks and after alike: the test's own read, no copy code)
    held_rows = await asyncio.to_thread(_copy, backend)
    assert all(row[2] == row[1] for row in held_rows if row[0] == "VA"), "a held state was applied"
    lock.held = None
    lock.commit("state:VA")
    await _until_current(follower)
    assert await _same_now(backend, l3)
    assert l3.statements == 0
    assert follower.status().held_files == {}


async def test_changes_held_in_their_files_apply_in_epoch_order_once_the_write_ends(_volume: Path) -> None:
    """Flips if the changes a write held in their files apply out of epoch order once it ends, or are held as keys
    meanwhile: the first sets a key's votes, the second its note alone, so applying only the newest, or the two in the
    wrong order, leaves a value L3 does not hold."""
    since = await _holders()
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    lock.held = frozenset({"state:VA"})
    first = _save(_volume, "w1", ("rows", [_row("VA", 1, 40, None, _LATER)], ["state", "geo_id", "votes"]))
    l3.update(("VA", 1), votes=40)
    log.commit([("VA", 1)], delta_file=first)
    await follower.catch_up()
    second = _save(_volume, "w2", ("rows", [_row("VA", 1, 0, "late", _LATER)], ["state", "geo_id", "note"]))
    l3.update(("VA", 1), note="late")
    log.commit([("VA", 1)], delta_file=second)
    await follower.catch_up()
    assert await _held_bytes(since) == 0, "a key of a held state was held as a key"
    assert follower.status().held_files == {_TABLE: 2}
    lock.held = None
    lock.commit("state:VA")
    assert await follower.catch_up()
    with backend.read_snapshot() as cursor:
        assert cursor.execute(
            f"SELECT votes, note FROM {_TABLE} WHERE state = 'VA' AND geo_id = 1"  # noqa: S608
        ).fetchone() == (40, "late")
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_take_makes_the_keys_its_records_list_off_the_loop(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a take of changes held in their files makes the keys their records list into Arrow on the event loop:
    it reads every record it takes in one turn, and ten records of 100,000 keys made 1,000,000 keys in that turn (one
    of the long turns the held-cap tests failed the loop-stall guard on, 2026-12-09). The keys are made on a thread,
    every record's, and the changes apply."""
    on_loop: list[bool] = []
    made = delta_files.text_key_batch

    def counted(keys: Sequence[Sequence[str]]) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return made(keys)

    monkeypatch.setattr(copy_follower, "text_key_batch", counted)
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    lock.held = frozenset({"state:VA"})
    for n, geo in enumerate((1, 2)):
        file = _save(_volume, f"w{n}", ("rows", [_row("VA", geo, 50 + n, None, _LATER)], ["state", "geo_id", "votes"]))
        l3.update(("VA", geo), votes=50 + n)
        log.commit([("VA", geo)], delta_file=file)
        await follower.catch_up()
    assert follower.status().held_files == {_TABLE: 2}
    lock.held = None
    lock.commit("state:VA")
    assert await follower.catch_up()
    assert on_loop == [False, False], on_loop
    assert await _same_now(backend, l3)
    assert l3.statements == 0


async def test_a_change_held_in_a_gone_file_stops_the_take_and_waits_for_the_file(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a change held by file name whose file is gone once the write ends is read around, read from L3, or
    applied ahead of: the take stops at it, nothing newer of the table applies, and the table waits for the file
    (decision 29); once the file is back every change applies in order, with no L3 statement."""
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01, raising=False)
    since = await _holders()
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    before = [row for row in _copy(backend) if row[0] == "VA"]
    lock.held = frozenset({"state:VA"})
    gone_rows = [_row("VA", 1, 41, None, _LATER)]
    gone = _save(_volume, "w1", ("rows", gone_rows, ["state", "geo_id", "votes"]))
    l3.update(("VA", 1), votes=41)
    log.commit([("VA", 1)], delta_file=gone)
    later = _save(_volume, "w2", ("rows", [_row("VA", 2, 42, None, _LATER)], ["state", "geo_id", "votes"]))
    l3.update(("VA", 2), votes=42)
    log.commit([("VA", 2)], delta_file=later)
    await follower.catch_up()
    assert await _held_bytes(since) == 0, "a key of a held state was held as a key"
    (_volume / gone).unlink()
    lock.held = None
    lock.commit("state:VA")
    await follower.catch_up()
    assert gone in follower.status().waiting_for_file[_TABLE]
    assert [row for row in _copy(backend) if row[0] == "VA"] == before, "a change was applied past a gone file"
    assert _save(_volume, "w1", ("rows", gone_rows, ["state", "geo_id", "votes"])) == gone
    await _until_current(follower)
    assert await _same_now(backend, l3)
    assert l3.statements == 0


def _held_gauge() -> float:
    return REGISTRY.get_sample_value("copy_follower_held_while_waiting_changes", {"table": _TABLE}) or 0.0


#: the held-cap test's scale: its cap, the pass's bound and the inline bound its commits sit at, and the commits, a
#: twentieth of the copy's own: HELD_WHILE_WAITING_CAP (500,000), PASS_STAGE_KEYS (250,000),
#: ``copy_key_work.HEARD_INLINE_TEXT_KEYS`` (100,000) and the 100,000-key commits (:data:`_HELD_ROWS`). Why (#1463, 2026-12-09): at the copy's own cap it held 1,200,000 keys
#: in their files, 48.5 s a run while it paged at 50 keys and 11-15 s once it paged as the copy does (64717a504), a
#: long pole of the default suite (its p99 is 3.5 s). What it proves is a ratio, never a size: the backlog six fifths of
#: the cap, the keys heard in the wait a fifth of it, then six fifths, each commit heard on the loop (at
#: HEARD_INLINE_TEXT_KEYS, as 100,000 was) and its scopes found in the worker (past ``copy_key_work.INLINE_KEYS``,
#: 2,000, unscaled). Measured on the pool with a probe (2026-12-09): the same worker jobs at both sizes, job for job;
#: KEPT_STAGE_ROWS is never compared at either
_HELD_SCALE = 20
_HELD_CAP = copy_follower.HELD_WHILE_WAITING_CAP // _HELD_SCALE
_HELD_COMMIT = _HELD_ROWS // _HELD_SCALE


async def test_the_held_cap_trips_on_keys_heard_in_a_wait_and_never_on_the_backlog_held_by_file_name(
    _volume: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the changes held by file name count toward HELD_WHILE_WAITING_CAP before a wait began, if keys heard
    in a wait stop counting toward it, or if any of them is held as a key: six fifths of the cap held in their files
    under a write, then a wait for IL's gone file begins (it holds the whole table) and a fifth of the cap is heard: the
    cap counts that and does not trip; five fifths more: it counts six fifths, past the cap (no full to wait for here:
    it says so and keeps holding). No key is held as a key throughout. Scaled a twentieth (:data:`_HELD_SCALE`): a
    cap of 25,000, a 30,000-key backlog, 5,000 then 30,000 heard; at the copy's own cap, 500,000, 600,000, 100,000 and
    600,000."""
    monkeypatch.setattr(copy_follower, "HELD_WHILE_WAITING_CAP", _HELD_CAP)
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", copy_follower.PASS_STAGE_KEYS // _HELD_SCALE)
    monkeypatch.setattr(copy_follower, "HEARD_INLINE_TEXT_KEYS", copy_key_work.HEARD_INLINE_TEXT_KEYS // _HELD_SCALE)
    # the ratios it proves: the backlog past the cap, a commit under it and six over it, heard on the loop, its scopes
    # found in the worker
    assert _HELD_COMMIT < _HELD_CAP < 6 * _HELD_COMMIT
    assert copy_key_work.INLINE_KEYS < _HELD_COMMIT <= copy_key_work.HEARD_INLINE_TEXT_KEYS // _HELD_SCALE
    since = await _holders()
    world = await _held_world(_volume)
    l3, log, lock, backend, follower = world
    lock.held = frozenset({"state:VA"})
    for n in range(6):
        await asyncio.to_thread(_commit_votes, world, _volume, 200 + n, _HELD_COMMIT)
        await follower.catch_up()
    assert follower.status().pending == {_TABLE: 6 * _HELD_COMMIT}
    assert 6 * _HELD_COMMIT > copy_follower.HELD_WHILE_WAITING_CAP, "the backlog is past the cap"
    gone = _save(_volume, "il", ("rows", [_row("IL", 1, 1, None, _LATER)], ["state", "geo_id", "votes"]))
    (_volume / gone).unlink()
    log.commit([("IL", 1)], delta_file=gone)
    await follower.catch_up()
    assert gone in follower.status().waiting_for_file[_TABLE]
    caplog.set_level(logging.WARNING, logger=copy_follower.__name__)
    await asyncio.to_thread(_commit_votes, world, _volume, 300, _HELD_COMMIT)
    await follower.catch_up()
    assert _held_gauge() == _HELD_COMMIT, "the backlog held before the wait counted toward the cap"
    assert not [r for r in caplog.records if "past its cap" in r.getMessage()]
    assert await _held_bytes(since) == 0
    for n in range(5):
        await asyncio.to_thread(_commit_votes, world, _volume, 301 + n, _HELD_COMMIT)
        await follower.catch_up()
        assert await _held_bytes(since) == 0, "a key heard in the wait was held as a key"
    assert _held_gauge() == 6 * _HELD_COMMIT > copy_follower.HELD_WHILE_WAITING_CAP, (
        "keys heard in a wait stopped counting"
    )
    assert [r for r in caplog.records if "past its cap" in r.getMessage()], "the cap's trip was not said"
    assert l3.statements == 0


# --- the version on every change held (order B3 of design-copy-applies-finished-loads-under-a-write) -------------------


class _ReadCountedLog(_Log):
    """the log, counting every read of it: each record read by epoch (``change``) and each walk (``changes_after``)."""

    def __init__(self) -> None:
        super().__init__()
        self.change_reads = 0
        self.walks = 0

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        self.change_reads += 1
        return await super().change(table_name, token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks += 1
        return await super().changes_after(table_name, after, upto)


def _counted_world(
    registry: CollectionRegistry | None = None,
) -> tuple[tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower], _ReadCountedLog]:
    """:func:`_world`, its log counting its reads; and that log."""
    log = _ReadCountedLog()
    return _world(registry=registry, log=log), log


def _write(version: int, label: str) -> str:
    """a write id naming its write's version, as a writer of decision 53 names its file."""
    return delta_files.versioned_write_id(version, f"b3{label}")


def _pass_pending(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    """the table's entry of what the last pass line says is left pending."""
    lines = [record for record in caplog.records if isinstance(getattr(record, "extra_data", None), dict)]
    pending = [record.extra_data["pending"] for record in lines if "pending" in record.extra_data]  # type: ignore[attr-defined]
    assert pending, "no pass said what it left pending"
    return dict(pending[-1].get(_TABLE, {}))


async def _pass_beside(
    world: tuple[_L3, _Log, _Scopes, DuckDBBackend, CopyFollower],
    volume: Path,
    caplog: pytest.LogCaptureFixture,
    version: int,
) -> dict[str, Any]:
    """a commit of IL, a state no write holds, and the passes that apply it beside what is held: the pass line says
    what is left pending (a pass that applies nothing says nothing of it)."""
    l3, log, _lock, _backend, follower = world
    il = _save(volume, _write(version, "il"), ("rows", [_row("IL", 3, 90, None, _LATER)], ["state", "geo_id", "votes"]))
    l3.update(("IL", 3), votes=90)
    log.commit([("IL", 3)], delta_file=il)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=copy_follower.__name__):
        await follower.catch_up()
        await follower.catch_up()
    return _pass_pending(caplog)


async def test_each_change_held_carries_its_writes_version_with_no_extra_read_of_the_log(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a change a copy holds by file name does not carry the write version its file's name names (order B3:
    a pass judges a held change finished by it), or if knowing it costs a read of the log: three commits under a write
    holding their state are held, the pass says the versions they hold (oldest and newest) and none without one, and
    the log is read exactly as often as for the same commits with files of the older name (no version), with no record
    read by epoch while the write holds them. Once the write ends they apply as before, with no L3 statement."""
    counts: dict[str, tuple[int, int]] = {}
    for kind in ("versioned", "older"):
        world, log = _counted_world()
        l3, _, lock, backend, follower = world
        await _warmed(world)
        lock.held = frozenset({"state:VA"})
        log.change_reads, log.walks = 0, 0
        for at, version in enumerate((41, 43, 47)):
            write = _write(version, f"{kind}{at}") if kind == "versioned" else f"{kind}{at}"
            file = _save(
                _volume, write, ("rows", [_row("VA", at, 100 + at, None, _LATER)], ["state", "geo_id", "votes"])
            )
            l3.update(("VA", at), votes=100 + at)
            log.commit([("VA", at)], delta_file=file)
            await follower.catch_up()
        pending = await _pass_beside(world, _volume, caplog, 49)
        counts[kind] = (log.change_reads, log.walks)
        assert follower.status().held_files == {_TABLE: 3}
        if kind == "versioned":
            assert pending.get("file_versions") == [41, 47], f"the changes held lost their versions: {pending}"
            assert "files_no_version" not in pending
        else:
            assert "file_versions" not in pending, "a file of the older name was given a version"
            assert pending.get("files_no_version") == 3
        lock.held = None
        lock.commit("state:VA")
        await _until_current(follower)
        assert await _same_now(backend, l3)
        assert l3.statements == 0
    # the same reads as the files of the older name: no read for a version, none of a change the write holds. (5, 4)
    # since a pass hands the records its take read to its merge (one read of the log a pass); (6, 4) before, when the
    # merge read the same records again
    assert counts["versioned"] == counts["older"] == (5, 4), f"knowing the versions read the log more: {counts}"


async def test_an_older_writers_record_naming_no_file_is_held_with_no_version_and_still_applies(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a record naming no file (a writer before delta files, mid-roll) is given a version, made up from
    anything (its epoch, a read), or stops applying: held under the write with no version, said so by the pass, and
    applied once the write ends, the copy then equal to L3."""
    world = _world()
    l3, log, lock, backend, follower = world
    await _warmed(world)
    lock.held = frozenset({"state:VA"})
    l3.update(("VA", 1), votes=77)
    log.commit([("VA", 1)])
    await follower.catch_up()
    pending = await _pass_beside(world, _volume, caplog, 81)
    assert follower.status().held_files == {_TABLE: 1}
    assert pending.get("files_no_version") == 1 and "file_versions" not in pending
    lock.held = None
    lock.commit("state:VA")
    await _until_current(follower)
    assert await _same_now(backend, l3)


async def test_a_change_heard_by_broadcast_learns_its_version_from_the_record_its_take_reads(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a change heard with no file named (a peer's broadcast: the registry reads no record for it) never
    carries its version, or learns it by a read of its own: the pass that reads its record to take it (option A's one
    read) keeps the version on what it leaves held. Its keys name VA and IL; a write holds VA: IL is taken, VA stays
    held, with the version its record's file names, and the log is read no more than before (the walk's read and the
    take's)."""
    bus = FakeNatsClient()
    registry = CollectionRegistry()
    world, log = _counted_world(registry)
    l3, _, lock, backend, follower = world
    await _warmed(world)
    await registry.start_invalidation_listener(bus)
    try:
        lock.held = frozenset({"state:VA"})
        rows = [_row("VA", 2, 52, None, _LATER), _row("IL", 2, 62, None, _LATER)]
        file = _save(_volume, _write(52, "bc"), ("rows", rows, ["state", "geo_id", "votes"]))
        l3.update(("VA", 2), votes=52)
        l3.update(("IL", 2), votes=62)
        token = log.commit([("VA", 2), ("IL", 2)], delta_file=file)
        sender = CollectionRegistry()
        await sender.publish_invalidations(
            bus, _TABLE, invalidation_batches([("VA", "2"), ("IL", "2")]), generation=token, bump_rows=2
        )
        log.change_reads = 0
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=copy_follower.__name__):
            await follower.catch_up()
            await follower.catch_up()
        pending = _pass_pending(caplog)
        assert follower.status().held_files == {_TABLE: 1}
        assert pending.get("file_versions") == [52, 52], f"the change left held did not learn its version: {pending}"
        # the take reads the record once and hands it to the merge, which read it again before a pass kept its
        # records in hand (2 then): no read for the version, none of its own
        assert log.change_reads == 1, f"the version was read apart from the take's one read: {log.change_reads}"
        with backend.read_snapshot() as cursor:
            assert cursor.execute(
                f"SELECT votes FROM {_TABLE} WHERE state = 'IL' AND geo_id = 2"  # noqa: S608
            ).fetchone() == (62,)
        lock.held = None
        lock.commit("state:VA")
        await _until_current(follower)
        assert await _same_now(backend, l3)
    finally:
        await registry.stop_invalidation_listener()
