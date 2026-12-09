"""Integration: after NATS loses the change log, the keeper's restore reaches every follower with no L3 read.

On a real JetStream log and a real database: the keeper (its marks installed, a versioned table and a stamped table
declared for restore) puts a lost log back as its anchor, then ONE keys-unknown record a changed table, marked
``restored``. A copy of the versioned table in delta files (a real ``CopyFollower`` over the real log reader, the real
registry, the writer's fulls on a volume) keeps serving its held rows, asks the writer once and reloads from the full at
or past the record; the stamped table's plain cache drops once. The writer is driven directly: its commits are its
delta files and log appends, its answer to the copy's ask is a full published at the restored record (what its quiet
pass's recovery publishes, ``delta_fold``), its rows read from L3 by the test itself.

Uses the session ``nats_container`` and ``db_container``; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from threetears.core.cache.duckdb import DuckDBBackend  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.change_notes import NotedKeysPage  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow  # noqa: E402
from threetears.core.collections.generation import split_generation_token  # noqa: E402
from threetears.core.collections.log_keeper import LogKeeper  # noqa: E402
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.scope_epochs import scope_epochs_schema  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.ddl.keeper_marks import MARKS_TABLE  # noqa: E402
from threetears.core.testing.published_copy import PublishedCopy, close_published_copies  # noqa: E402
from threetears.epoch import (  # noqa: E402
    EPOCH_CHANGES_BUCKET,
    EpochChangeRetention,
    EpochGenerationReader,
    EpochGenerationSource,
)
from threetears.nats import NatsClient, set_default_namespace  # noqa: E402

from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.unit.collections.restore_pool import (  # noqa: E402
    EPOCHS,
    RESULTS,
    RUNS,
    SCOPE,
    STAMPED_TABLE,
    TABLE,
)

pytestmark = pytest.mark.integration

_ANCHOR_KEY = "_all.threetears_log_anchor.e"
_KEY = (SCOPE, "run_id", "candidate")
_NAMES = (SCOPE, "run_id", "candidate", "votes")
_COLUMNS = (
    Column(name=SCOPE, column_type=STRING_TYPE),
    Column(name="run_id", column_type=STRING_TYPE),
    Column(name="candidate", column_type=STRING_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_TYPES = rail_arrow_types(_COLUMNS)
_FOLLOWED = FollowedTable(name=TABLE, key=_KEY, columns=_COLUMNS, scope=(SCOPE, "state:"), delta_files=True)
_RETENTION = EpochChangeRetention(max_bytes=1024 * 1024)

Row = tuple[str, str, str, int]


@pytest.fixture(autouse=True)
async def _published_copies_closed() -> AsyncIterator[None]:
    yield
    await close_published_copies()


class _Pool:
    """one connection as a pool: every statement recorded, then run."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self.conn = conn
        self.sent: list[str] = []

    async def fetch(self, query: str, *args: Any) -> Any:
        self.sent.append(query)
        return await self.conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args: Any) -> Any:
        self.sent.append(query)
        return await self.conn.fetchrow(query, *args)

    async def execute(self, query: str, *args: Any) -> Any:
        self.sent.append(query)
        return await self.conn.execute(query, *args)

    async def copy_from_query(self, query: str, *args: Any, **kwargs: Any) -> Any:
        self.sent.append(query)
        return await self.conn.copy_from_query(query, *args, **kwargs)

    def acquire(self) -> Any:
        conn = self.conn

        class _Held:
            async def __aenter__(self) -> asyncpg.Connection:
                return conn

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Held()

    def naming(self, table: str) -> list[str]:
        return [query for query in self.sent if table in query]


class _Scopes:
    """the writer's settled record of each scope's epoch, as the copy's stamp read answers it."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {"state:VA": 1, "state:IL": 1}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


class _Asks:
    """the writer's side as the copy asks it: each ask for a table's full recorded and answered ``present``."""

    def __init__(self) -> None:
        self.fulls: list[str] = []

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        return "pending"

    async def full(self, table: str) -> str:
        self.fulls.append(table)
        return "present"


class _Notes:
    """the registry's change-notes reader: every page asked for counted (a restored record's bracket is never paged)."""

    def __init__(self) -> None:
        self.pages = 0

    async def noted_keys(self, table: str, **_: Any) -> NotedKeysPage:
        self.pages += 1
        return NotedKeysPage(keys=(), whole_table=False, next=None)


def _stamp() -> int:
    """a commit's row epoch now: the wall milliseconds, the logical bits below them (``row_epoch.epoch_wall_ms``)."""
    return int(time.time() * 1000) << 15


def _metadata() -> MetaData:
    metadata = MetaData()
    Table(
        TABLE,
        metadata,
        SaColumn(SCOPE, String(8), primary_key=True),
        SaColumn("run_id", String(16), primary_key=True),
        SaColumn("candidate", String(16), primary_key=True),
        SaColumn("votes", BigInteger),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    return metadata


def _arrow(rows: Sequence[Row]) -> Any:
    return pa.table({name: pa.array([row[i] for row in rows], _TYPES[name]) for i, name in enumerate(_NAMES)})


@asynccontextmanager
async def _client(url: str) -> AsyncIterator[NatsClient]:
    namespace = f"restore{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    async with await NatsClient.connect(nats_url=url, nats_subject_namespace=namespace, client_name="restore") as nc:
        yield nc


@asynccontextmanager
async def _database(url: str) -> AsyncIterator[tuple[asyncpg.Connection, str]]:
    schema = f"restorelive_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(url, command_timeout=120)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(f"SET search_path TO {schema}")
        for declared in (RESULTS, RUNS, scope_epochs_schema(EPOCHS), RUN_MARKERS_SCHEMA):
            for statement in declared.create_statements(yugabyte=False):
                await conn.execute(statement)
        yield conn, schema
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()


class _Writer:
    """the writer of the versioned table (in delta files) and of the stamped table: each commit's rows into L3 with
    their stamp, the scope's epoch, the delta file saved before the record names it, the record appended."""

    def __init__(self, conn: asyncpg.Connection, source: EpochGenerationSource, volume: Path, scopes: _Scopes) -> None:
        self.conn, self.source, self.volume, self.scopes = conn, source, volume, scopes
        self.files = 0

    async def _stamped(self, rows: Sequence[Row]) -> None:
        stamp = _stamp()
        await self.conn.executemany(
            f"INSERT INTO {TABLE} ({SCOPE}, run_id, candidate, votes, epoch, gone) "  # noqa: S608 - test identifiers
            "VALUES ($1, $2, $3, $4, $5, false)",
            [(*row, stamp) for row in rows],
        )
        for state in sorted({row[0] for row in rows}):
            await self.conn.execute(
                f"INSERT INTO {EPOCHS} (scope, epoch, last_epoch, date_created, date_updated) "  # noqa: S608
                "VALUES ($1, 1, $2, now(), now()) ON CONFLICT (scope) DO UPDATE SET last_epoch = EXCLUDED.last_epoch",
                f"state:{state}",
                stamp,
            )

    async def commit(self, rows: Sequence[Row], *, file: bool = True) -> str:
        await self._stamped(rows)
        delta_file = None
        if file:
            self.files += 1
            delta = TableDelta(name=TABLE, types=_TYPES, key=_KEY)
            delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
            delta_file = write_delta_file(self.volume, delta, f"w{self.files}")
        token = await self.source.advance_with_change(
            TABLE, [ChangedRow(ids=[row[0], row[1], row[2]]) for row in rows], delta_file=delta_file
        )
        self.scopes.commit(*{f"state:{row[0]}" for row in rows})
        return token

    async def run(self, state: str, run: str, count: int) -> str:
        await self.conn.execute(
            f"INSERT INTO {STAMPED_TABLE} ({SCOPE}, run_id, rows, epoch) VALUES ($1, $2, $3, $4)",  # noqa: S608
            state,
            run,
            count,
            _stamp(),
        )
        return await self.source.advance_with_change(STAMPED_TABLE, [ChangedRow(ids=[state, run])])

    async def held(self) -> list[Row]:
        """L3's rows of the versioned table, as the test reads them (one key a version here)."""
        rows = await self.conn.fetch(
            f"SELECT {', '.join(_NAMES)} FROM {TABLE} WHERE NOT gone"  # noqa: S608 - test identifiers
        )
        return sorted((row[SCOPE], row["run_id"], row["candidate"], int(row["votes"])) for row in rows)

    async def full(self, version: str) -> None:
        """the writer's full of the versioned table at ``version``: a part a state, L3's rows."""
        rows = await self.held()
        parts = tuple(
            write_full_part(
                self.volume, TABLE, f"state:{state}", _arrow([row for row in rows if row[0] == state]), version
            )
            for state in sorted({row[0] for row in rows})
        )
        publish_full_manifest(self.volume, term=1, tables={TABLE: FullTable(version=version, parts=parts)})


def _copy(backend: DuckDBBackend) -> list[Row]:
    with backend.read_snapshot() as cursor:
        return sorted(cursor.execute(f"SELECT {', '.join(_NAMES)} FROM {TABLE}").fetchall())  # noqa: S608


def _no_epoch_keys() -> float:
    return (
        REGISTRY.get_sample_value("copy_follower_delta_file_fallback_keys_total", {"table": TABLE, "why": "no_epoch"})
        or 0.0
    )


def _drops(table: str) -> float:
    return REGISTRY.get_sample_value("collection_whole_table_drops_total", {"table": table, "why": "restored"}) or 0.0


async def test_a_lost_log_s_restore_reaches_a_copy_and_a_plain_cache_with_no_l3_read(
    nats_container: str, db_container: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the restored log's first record is not its anchor; a changed table gets other than one record, or one
    not read back ``restored``; the copy reads L3, stops serving what it holds, asks the writer more than once, or ends
    other than current and equal to L3 after the writer's full at the record; the plain cache's table is paged or
    dropped other than once."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    async with _client(nats_container) as nc, _database(db_container) as (conn, schema):
        keeper_pool = _Pool(conn)
        source = EpochGenerationSource(nc, change_retention=_RETENTION, restored_from_l3=True)
        keeper = LogKeeper(keeper_pool, schema=schema, log=source)
        await keeper.install()
        started = (await keeper.run_pass()).started
        assert started is not None
        scopes = _Scopes()
        writer = _Writer(conn, source, tmp_path, scopes)

        # the copy's start: the writer's full of the table's first commit, the copy current on it holding its rows
        first = await writer.commit([("VA", "r1", "ann", 10), ("IL", "r1", "bob", 20)], file=False)
        await writer.full(first)
        reader = EpochGenerationReader(nc)
        registry = CollectionRegistry()
        registry.follow_generation(TABLE)
        registry.follow_generation(STAMPED_TABLE)
        notes = _Notes()
        registry.set_noted_keys_reader(notes)
        dropped: list[str] = []
        registry.register_derived_cache(
            STAMPED_TABLE,
            on_row=lambda message: dropped.append("row"),
            on_table_dropped=lambda: dropped.append("dropped"),
            on_partition=lambda partition: dropped.append("partition"),
        )
        backend = DuckDBBackend()
        backend.initialize(_metadata())
        published = PublishedCopy(backend)
        copy_l3 = _Pool(conn)
        asks = _Asks()
        follower = CopyFollower(
            registry,
            [_FOLLOWED],
            published,
            copy_l3,
            settled=scopes.settled,
            generation=reader.read,
            changes=reader,
            page_size=50,
            stamp_table=EPOCHS,
            fulls=VolumeFulls(tmp_path, [_FOLLOWED], poll_seconds=0.01),
            recreate=asks,
            file_poll_seconds=0.01,
            drift_workers=COPY_WORKERS,
            queries=published.queries,
        )
        try:
            await follower.start()
            assert await follower.catch_up()
            await writer.commit([("VA", "r2", "cat", 30)])
            ran = await writer.run("VA", "run1", 5)
            assert await follower.catch_up()
            await registry.catch_up_generation(STAMPED_TABLE, ran, changes=reader)
            held = _copy(backend)
            assert held == await writer.held(), "the copy is current on the table before the loss"
            await keeper.run_pass()  # its mark of the log, which the restore vouches from
            marks = await conn.fetchval(f"SELECT count(*) FROM {schema}.{MARKS_TABLE}")  # noqa: S608
            assert marks >= 1, "the keeper marked the log"

            # changes committed, then NATS loses the log (every replica) and the keeper restores it
            await writer.commit([("IL", "r2", "dan", 40)])
            await writer.run("IL", "run2", 7)
            change_log = nc.change_log(EPOCH_CHANGES_BUCKET)
            await nc.jetstream_context().delete_stream(f"KV_{change_log.bucket}")
            copy_reads = len(copy_l3.naming(TABLE))
            no_epoch = _no_epoch_keys()
            drops = _drops(STAMPED_TABLE)
            done = await keeper.run_pass()
            assert done.restored is not None, done

            state = await source.log_state()
            assert state is not None and state.incarnation == done.restored, state
            first_record = await change_log.at(1)
            assert first_record is not None and first_record.key == _ANCHOR_KEY, first_record
            found = [await source.epoch_at(seq) for seq in range(1, state.last_seq + 1)]
            records = [record for record in found if record is not None]
            for table in (TABLE, STAMPED_TABLE):
                [record] = [record for record in records if record.table == table]
                assert record.restored and record.keys_unknown and record.noted_between is not None, record
                assert record.delta_file is None and record.scopes is None and not record.rows, record

            # the copy keeps serving, falls behind as restored, asks the writer once; L3 untouched
            for _ in range(500):
                await follower.catch_up()
                if TABLE in follower.status().waiting_for_full and asks.fulls:
                    break
                await asyncio.sleep(0.01)
            assert TABLE in follower.status().waiting_for_full, follower.status()
            assert registry.behind_reason(TABLE) == "restored"
            at = registry.restored_epoch(TABLE)
            assert at is not None
            assert _copy(backend) == held, "the copy stopped serving the rows it held"
            await asyncio.sleep(0.1)  # several more looks
            assert asks.fulls == [TABLE], "asked once a wait"

            # the writer's pass: its full at the restored record; the copy reloads from it, current and equal to L3
            await writer.full(at)
            for _ in range(500):
                if TABLE not in follower.status().waiting_for_full:
                    break
                await asyncio.sleep(0.01)
            assert TABLE not in follower.status().waiting_for_full, follower.status()
            assert await follower.catch_up()
            assert follower.status().behind == {}
            assert _copy(backend) == await writer.held(), "the copy ends equal to L3"
            # past the record, never meeting it again: at it, or carried with the log past later tables' records
            recorded = split_generation_token(registry.generation_marks.recorded(TABLE) or "")
            restored_at = split_generation_token(at)
            assert recorded is not None and restored_at is not None
            assert recorded[0] == restored_at[0] and recorded[1] >= restored_at[1], (recorded, restored_at)
            assert len(copy_l3.naming(TABLE)) == copy_reads, copy_l3.naming(TABLE)[copy_reads:]
            assert _no_epoch_keys() == no_epoch

            # the plain cache: dropped once, its bracket never paged, current on the restored log
            current = await reader.read(STAMPED_TABLE)
            await registry.catch_up_generation(STAMPED_TABLE, current, changes=reader)
            await registry.catch_up_generation(STAMPED_TABLE, current, changes=reader)
            assert dropped.count("dropped") == 1 and "row" not in dropped, dropped
            assert _drops(STAMPED_TABLE) == drops + 1
            assert registry.behind_reason(STAMPED_TABLE) is None
            assert registry.generation_marks.recorded(STAMPED_TABLE) == current
            assert notes.pages == 0, "a restored record's bracket was paged"
        finally:
            follower.stop()
            backend.reset()
