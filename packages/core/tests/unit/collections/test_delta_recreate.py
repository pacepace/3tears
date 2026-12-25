"""a missing or unreadable delta file: copies wait and read nothing from L3; the writer recreates it once, by key.

Election night failed with every pod copy reading L3; a lost delta file used to send every copy back to L3 for its
change. Decision 29 (``docs/design-pod-delta-files.md``, amending decision 3) makes the copy hold that table and ask the
writer, which reads that one change's keys from L3 and writes the file again under its name. The registry, the
follower, the delta files, the writer's recreation and the owner-routed forward are the real ones; L3 is a DuckDB that
counts the statements each side sends, the copy's and the writer's apart; NATS is an in-memory bus carrying a request
to one subscriber and its reply back. The contract this pins:

- a copy finding a change's file missing, or there and unreadable (truncated, garbage, another format's, a damaged
  zstd buffer, another table's), sends L3 no statement, holds that table, asks the writer once, and once the writer has
  recreated the file ends equal to L3; another table keeps being applied meanwhile;
- the writer reads only that change's keys from L3, by key, counted, a key L3 no longer holds written as a delete
  marker, and recreates the file once however many copies ask at once;
- a load's or a clear's file (its key prefixes) is recreated with the rows L3 holds under them, and applied so;
- a failed load request's unconfirmed file lost before the writer confirms it is rebuilt from the load's prefixes alone,
  marked confirmed, never by a recovery of the whole table; the copy waiting on it ends equal to L3 with no full;
- a commit too big to list its rows has its keys only in its file: the writer hands the table to decision 28's recovery
  and recreates nothing; the copy reads neither L3 nor the change notes;
- only the replica serving under the write lease answers; with none, the copy hears ``no_writer``.
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest
from sqlalchemy import BigInteger, Column as SaColumn, DateTime, MetaData, String, Table

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")
pa_ipc = pytest.importorskip("pyarrow.ipc")
np = pytest.importorskip("numpy")

from nats.errors import NoRespondersError  # noqa: E402
from prometheus_client import REGISTRY  # noqa: E402
from threetears.nats import DEFAULT_REQUEST_TIMEOUT, DELTA_FILES_FORWARD_FAMILY  # noqa: E402
from threetears.nats.errors import RequestError  # noqa: E402
from threetears.nats.forward import serve_owner  # noqa: E402
from threetears.nats.subjects import Subject  # noqa: E402
from threetears.nats.transport import IncomingMessage  # noqa: E402

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.delta_files as delta_files  # noqa: E402
import threetears.core.collections.delta_recreate as delta_recreate  # noqa: E402
import threetears.core.collections.volume_fulls as volume_fulls  # noqa: E402
from threetears.core.cache.duckdb import DuckDBBackend  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.change_notes import NotedKeysPage  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.testing.published_copy import PublishedCopy  # noqa: E402
from threetears.core.exceptions import GenerationUnavailableError  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaFileUnreadableError,
    TableDelta,
    write_delta_file,
)
from threetears.core.testing.delta_files import read_delta_file
from threetears.core.collections.delta_recreate import (  # noqa: E402
    DeltaRecreateRequester,
    DeltaRecreator,
    serving_recreates,
)
from threetears.core.collections.delta_list import (  # noqa: E402
    append_delta_list_job,
    delta_list_gap,
)
from threetears.core.collections.epoch_change import (  # noqa: E402
    ChangedRow,
    EpochChange,
    EpochWalk,
    key_text,
    walk_by_count,
)
from threetears.core.collections.epoch_reads import epoch_range  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    rail_arrow_types,
)
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE  # noqa: E402
from threetears.core.testing.delta_lists import delta_list_entry  # noqa: E402
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402

_RESULTS, _TALLIES = "results", "tallies"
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
_BORN = datetime(2026, 11, 3, 21, 45, tzinfo=UTC)
_KEY_OF = "reports-writer"

_OPENED: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Any:
    yield
    while _OPENED:
        _OPENED.pop()()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume, and a copy that looks for a waited-for file often enough for a test."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01)
    return tmp_path


def _metadata() -> MetaData:
    metadata = MetaData()
    for name in (_RESULTS, _TALLIES):
        Table(
            name,
            metadata,
            SaColumn("state", String(8), primary_key=True),
            SaColumn("geo_id", BigInteger, primary_key=True),
            SaColumn("votes", BigInteger),
            SaColumn("note", String(32)),
            SaColumn("date_created", DateTime(timezone=True)),
            info={L1_EVICTION_INFO: TEST_L1_TABLE},
        )
    return metadata


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _Db:
    """L3's rows: one DuckDB holding both tables, as the writes left them."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        self.db.execute("SET TimeZone = 'UTC'")
        for name in (_RESULTS, _TALLIES):
            self.db.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, note VARCHAR, "
                "date_created TIMESTAMPTZ, PRIMARY KEY (state, geo_id))"
            )

    def insert(self, table: str, rows: Sequence[dict[str, Any]]) -> None:
        """the rows written in one statement over them as one Arrow table of the file's declared types (a key named
        twice: its last row, as row-by-row upserts left it), where a statement a row bound each value through DuckDB's
        Python layer (a failed ``import pandas`` a value, under testament a stat of every path): seconds of the loop
        for a large file's, past the loop-stall guard's limit (threetears.core.testing.loop_stall)."""
        last = list({(row["state"], row["geo_id"]): row for row in rows}.values())
        self.db.register("_inserted_rows", pa.Table.from_pylist(last, schema=pa.schema(list(_TYPES.items()))))
        try:
            self.db.execute(
                f"INSERT OR REPLACE INTO {table} ({', '.join(_NAMES)}) SELECT {', '.join(_NAMES)} FROM _inserted_rows"  # noqa: S608
            )
        finally:
            self.db.unregister("_inserted_rows")

    def delete(self, table: str, key: tuple[str, int]) -> None:
        self.db.execute(f"DELETE FROM {table} WHERE state = ? AND geo_id = ?", list(key))  # noqa: S608

    def delete_state(self, table: str, state: str) -> None:
        self.db.execute(f"DELETE FROM {table} WHERE state = ?", [state])  # noqa: S608

    def held(self, table: str) -> list[tuple[Any, ...]]:
        return sorted(self.db.execute(f"SELECT {', '.join(_NAMES)} FROM {table}").fetchall())  # noqa: S608


class _L3:
    """one side's L3 (the copy's or the writer's): answers ``fetch`` from the rows, counting each statement it sends."""

    def __init__(self, db: _Db) -> None:
        self.db = db
        self.statements = 0

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return run_bound(self.db.db.cursor(), sql, params, _dict_rows)


class _Log:
    """each table's write generation and its change records, each naming its commit's delta file and, as the log's
    writer names it, its place among its commit's records naming it (a one-record commit's ``(0, 1)``; a split one's
    from :meth:`split`). ``legacy`` writes a record as a writer built before parts did: naming no place."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {_RESULTS: 0, _TALLIES: 0}
        self.records: dict[tuple[str, str], EpochChange] = {}

    @staticmethod
    def _token(table: str, count: int) -> str:
        return f"{table}-inc:{count}"

    async def current(self, table: str) -> str:
        return self._token(table, self.counts[table])

    def commit(
        self,
        table: str,
        keys: Sequence[tuple[str, int]],
        delta_file: str | None,
        *,
        legacy: bool = False,
        part: tuple[int, int] | None = None,
        part_from: int | None = None,
    ) -> str:
        if part is None and delta_file is not None and not legacy:
            part = (0, 1)
        return self._record(
            table,
            rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys],
            delta_file=delta_file,
            part=part,
            part_from=part_from,
        )

    def split(self, table: str, records: Sequence[Sequence[tuple[str, int]]], delta_file: str) -> Iterator[str]:
        """one commit's records naming ``delta_file``, one per item of ``records``, as the log's writer appends them:
        each naming its place, a later one where the first went. Yields each record's epoch as it is appended, so a
        caller appends other records between them."""
        first = None
        for index, keys in enumerate(records):
            token = self.commit(
                table, keys, delta_file, part=(index, len(records)), part_from=None if first is None else first
            )
            if first is None:
                first = int(token.rpartition(":")[2])
            yield token

    def too_large(self, table: str, delta_file: str) -> str:
        return self._record(
            table, keys_unknown=True, noted_between=(_BORN, _BORN), delta_file=delta_file, rows=[], part=(0, 1)
        )

    def cleared(self, table: str, prefixes: Sequence[Mapping[str, str]], delta_file: str) -> str:
        return self._record(
            table,
            whole_table=True,
            rows=[],
            prefixes=[dict(prefix) for prefix in prefixes],
            delta_file=delta_file,
            part=(0, 1),
        )

    def copy_dropped(
        self,
        table: str,
        prefixes: Sequence[Mapping[str, str]],
        copy_prefixes: Sequence[Mapping[str, str]],
        delta_file: str,
    ) -> str:
        """a commit that wrote rows under ``prefixes`` and dropped ``copy_prefixes`` from the copy only: one
        whole-table record of its writes' reach, naming the copy's drops apart (``EpochChange.copy_prefixes``)."""
        return self._record(
            table,
            whole_table=True,
            rows=[],
            prefixes=[dict(prefix) for prefix in prefixes],
            copy_prefixes=[dict(prefix) for prefix in copy_prefixes],
            delta_file=delta_file,
            part=(0, 1),
        )

    def intent(self, table: str, prefixes: Sequence[Mapping[str, str]], delta_file: str, writer: str) -> str:
        """a load's intent record: its file named unconfirmed, beside its loading writer's beat."""
        return self._record(
            table,
            whole_table=True,
            prefixes=[dict(prefix) for prefix in prefixes],
            delta_file=delta_file,
            delta_file_unconfirmed=True,
            unconfirmed_writer=writer,
            part=(0, 1),
        )

    def failed_load(self, table: str, prefixes: Sequence[Mapping[str, str]], delta_file: str) -> str:
        """the broker's record of a load request that failed after some rows committed: its file named unconfirmed on
        the load's prefixes, naming no loading writer (the hub answered it)."""
        return self._record(
            table,
            whole_table=True,
            prefixes=[dict(prefix) for prefix in prefixes],
            delta_file=delta_file,
            delta_file_unconfirmed=True,
            part=(0, 1),
        )

    def _record(self, table: str, **fields: Any) -> str:
        self.counts[table] += 1
        token = self._token(table, self.counts[table])
        self.records[(table, token)] = EpochChange(table=table, token=token, **fields)
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    def __init__(self) -> None:
        self.version = 1
        self.epochs: dict[str, int] = {"state:VA": 1, "state:IL": 1}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


class _Notes:
    """the change notes' door; counts each ask (a copy waiting for a file asks none)."""

    def __init__(self) -> None:
        self.asked = 0

    async def noted_keys(self, table: str, **_: Any) -> NotedKeysPage:
        self.asked += 1
        return NotedKeysPage(keys=(), whole_table=False, next=None)


@dataclass
class _Registration:
    subject: Subject
    cb: Any
    queue: str | None
    is_closed: bool = False


# parity-exempt: subset shim for nats.aio.Client carrying only subscribe/unsubscribe/flush/publish_raw_reply/request_raw, the whole surface serve_owner and forward reach through; it exists so the copy's request and the writer's subscription derive the delta-files subject for real rather than against a stub
class _Bus:
    """just enough NATS for ``serve_owner`` and ``forward`` to meet: a request to one subscriber, its reply back."""

    def __init__(self) -> None:
        self.registrations: list[_Registration] = []
        self.requests: list[bytes] = []
        self._replies: dict[str, asyncio.Future[bytes]] = {}
        self._inbox = 0

    async def subscribe(self, subject: Any = None, *, cb: Any, queue: str | None = None, **_: Any) -> _Registration:
        registration = _Registration(subject=subject, cb=cb, queue=queue)
        self.registrations.append(registration)
        return registration

    async def unsubscribe(self, sub: Any) -> None:
        if sub in self.registrations:
            self.registrations.remove(sub)
            sub.is_closed = True

    async def flush(self, timeout: float = 2.0) -> None:
        del timeout

    async def publish_raw_reply(self, *, reply_subject: str, payload: bytes) -> None:
        pending = self._replies.get(reply_subject)
        if pending is not None and not pending.done():
            pending.set_result(payload)

    async def request_raw(self, *, subject: Any, payload: bytes, timeout: timedelta = DEFAULT_REQUEST_TIMEOUT) -> bytes:
        self.requests.append(payload)
        matched = [r for r in self.registrations if r.subject.path == subject.path]
        if not matched:
            raise RequestError(f"no responders for {subject.path}") from NoRespondersError()
        self._inbox += 1
        inbox = f"_INBOX.fake.{self._inbox}"
        reply: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._replies[inbox] = reply
        # one subscriber of the queue group, never all of them
        await matched[0].cb(IncomingMessage(data=payload, reply_subject=inbox, subject=subject.path))
        return await asyncio.wait_for(reply, timeout=timeout.total_seconds())


class _Recovery:
    """decision 28's recovery, as the writer hands it a table: counts each hand-over."""

    def __init__(self) -> None:
        self.handed: list[tuple[str, str, str]] = []

    async def recover_table(self, table: str, *, epoch: str, file: str) -> None:
        self.handed.append((table, epoch, file))


@dataclass
class _World:
    db: _Db
    copy_l3: _L3
    writer_l3: _L3
    log: _Log
    lock: _Scopes
    backend: DuckDBBackend
    follower: CopyFollower
    bus: _Bus
    recreator: DeltaRecreator
    recovery: _Recovery
    notes: _Notes


def _tables() -> list[FollowedTable]:
    return [
        FollowedTable(name=name, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
        for name in (_RESULTS, _TALLIES)
    ]


def _world() -> _World:
    db, log, lock, notes = _Db(), _Log(), _Scopes(), _Notes()
    copy_l3, writer_l3 = _L3(db), _L3(db)
    backend = DuckDBBackend()
    _OPENED.append(backend.reset)
    backend.initialize(_metadata())
    registry = CollectionRegistry()
    for name in (_RESULTS, _TALLIES):
        registry.follow_generation(name)
    registry.set_noted_keys_reader(notes)
    bus, recovery = _Bus(), _Recovery()
    published = PublishedCopy(backend)
    follower = CopyFollower(
        registry,
        _tables(),
        published,
        copy_l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=50,
        stamp_table="scope_epochs",
        recreate=DeltaRecreateRequester(bus, _KEY_OF),
        queries=published.queries,
    )
    follower.register()
    recreator = DeltaRecreator(_tables(), writer_l3, log, recovery=recovery, page_size=50)
    return _World(db, copy_l3, writer_l3, log, lock, backend, follower, bus, recreator, recovery, notes)


def _row(state: str, geo_id: int, votes: int, note: str | None = "first") -> dict[str, Any]:
    return {"state": state, "geo_id": geo_id, "votes": votes, "note": note, "date_created": _BORN}


def _instant(value: Any) -> Any:
    if value is None:
        return None
    return (datetime.fromisoformat(value) if isinstance(value, str) else value).astimezone(UTC)


def _copy(backend: DuckDBBackend, table: str) -> list[tuple[Any, ...]]:
    with backend.read_snapshot() as cursor:
        rows = cursor.execute(f"SELECT {', '.join(_NAMES)} FROM {table}").fetchall()  # noqa: S608
    return sorted((*row[:-1], _instant(row[-1])) for row in rows)


def _same(world: _World, table: str) -> bool:
    return _copy(world.backend, table) == [(*row[:-1], _instant(row[-1])) for row in world.db.held(table)]


def _save(volume: Path, table: str, write: str, rows: Sequence[dict[str, Any]], deletes: Sequence[Any] = ()) -> str:
    delta = TableDelta(name=table, types=_TYPES, key=_KEY)
    delta.rows(rows, list(_NAMES))
    if deletes:
        delta.deletes(deletes)
    return write_delta_file(volume, delta, write)


def _counted(name: str, labels: Mapping[str, str]) -> float:
    return REGISTRY.get_sample_value(name, dict(labels)) or 0.0


async def _until(done: Callable[[], bool]) -> None:
    while not done():
        await asyncio.sleep(0.005)


async def _warmed(world: _World) -> None:
    for table in (_RESULTS, _TALLIES):
        rows = [_row("VA", i, 10 + i) for i in range(5)] + [_row("IL", i, 20 + i) for i in range(5)]
        world.db.insert(table, rows)
        world.log.commit(table, [(row["state"], row["geo_id"]) for row in rows], None)
    await world.follower.warm()
    assert await world.follower.catch_up()
    assert _same(world, _RESULTS) and _same(world, _TALLIES)
    world.copy_l3.statements = world.writer_l3.statements = 0


# --- each way a file is unreadable, as the reader meets it ---------------------------------------------------------


def _truncated(good: bytes, _volume: Path) -> bytes:
    return good[: len(good) // 2]


def _garbage(good: bytes, _volume: Path) -> bytes:
    return bytes((index * 151 + 7) % 256 for index in range(len(good)))


def _ipc(good: bytes) -> bytes:
    """a file's IPC bytes, its checksum trailer taken off: everything up to the IPC file's closing magic."""
    return good[: good.rindex(b"ARROW1") + len(b"ARROW1")]


def _sealed(ipc: bytes, good: bytes) -> bytes:
    """IPC bytes closed by a checksum that matches them, with the mark ``good`` (a file as written) ends with: damage
    the checksum alone would not catch."""
    return ipc + hashlib.sha256(ipc).digest() + good[len(_ipc(good)) + 32 :]


def _wrong_format(good: bytes, _volume: Path) -> bytes:
    read = pa_ipc.open_file(pa.BufferReader(_ipc(good))).read_all()
    metadata = dict(read.schema.metadata)
    metadata[b"threetears.delta.format"] = b"2"
    sink = pa.BufferOutputStream()
    with pa_ipc.new_file(sink, read.schema.with_metadata(metadata)) as writer:
        writer.write_table(read.replace_schema_metadata(metadata))
    return _sealed(bytes(sink.getvalue().to_pybytes()), good)


def _bad_checksum(good: bytes, _volume: Path) -> bytes:
    """one byte flipped in the middle of the IPC bytes, the checksum left as written."""
    flipped = bytearray(good)
    flipped[len(_ipc(good)) // 2] ^= 0x5A
    return bytes(flipped)


def _bad_zstd(good: bytes, volume: Path) -> bytes:
    """an older writer's file (zstd inside, before 0.96.2; a writer now writes it uncompressed) with a byte flipped
    inside its first zstd frame, where the codec itself fails (never a byte it reads past), and the file sealed again,
    so the codec is what meets it."""
    read = pa_ipc.open_file(pa.BufferReader(_ipc(good))).read_all()
    sink = pa.BufferOutputStream()
    with pa_ipc.new_file(sink, read.schema, options=pa_ipc.IpcWriteOptions(compression="zstd")) as writer:
        writer.write_table(read)
    ipc = sink.getvalue().to_pybytes()
    start = ipc.index(b"\x28\xb5\x2f\xfd")  # the zstd frame magic
    probe = volume / "probe.arrow"
    for offset in range(start + 4, start + 128):
        flipped = bytearray(ipc)
        flipped[offset] ^= 0x5A
        probe.write_bytes(_sealed(bytes(flipped), good))
        try:
            read_delta_file(probe)
        except DeltaFileUnreadableError as exc:
            if "ZSTD" in str(exc):
                probe.unlink()
                return _sealed(bytes(flipped), good)
    raise AssertionError("no byte of the first zstd frame fails the codec")


def _another_tables(good: bytes, volume: Path) -> bytes:
    other = volume / "elsewhere"
    other.mkdir()
    name = _save(other, _TALLIES, "lost", [_row("VA", 1, 1)])
    return (other / name).read_bytes()


_UNREADABLE: dict[str, Callable[[bytes, Path], bytes]] = {
    "truncated": _truncated,
    "garbage": _garbage,
    "wrong_format": _wrong_format,
    "bad_zstd": _bad_zstd,
    "bad_checksum": _bad_checksum,
    "another_tables": _another_tables,
}


# --- the copy and the writer, end to end ----------------------------------------------------------------------------


@pytest.mark.parametrize("damage", [None, *sorted(_UNREADABLE)])
async def test_a_copy_finding_a_changes_file_missing_or_unreadable_reads_no_l3_asks_once_and_ends_equal_to_l3(
    _volume: Path, damage: str | None
) -> None:
    """Flips if a copy that finds a change's file missing (damage None) or unreadable sends L3 a statement, applies
    anything of that table before the file is back, asks the writer more than once, stops applying another table's
    scopes the wait does not hold meanwhile, applies another table's row of a scope it holds, or does not end equal to L3 once the writer has recreated the file (decision 29). Flips too if a kind of
    damage is not read as unreadable (each is checked to raise DeltaFileUnreadableError first)."""
    world = _world()
    await _warmed(world)
    held = _copy(world.backend, _RESULTS)
    tallies_before = _copy(world.backend, _TALLIES)
    # the change whose file is lost: VA 1 updated, VA 4 deleted
    updated = _row("VA", 1, 61, "second")
    world.db.insert(_RESULTS, [updated])
    world.db.delete(_RESULTS, ("VA", 4))
    name = f"{_RESULTS}/lost.arrow"
    if damage is not None:
        good = await asyncio.to_thread((_volume / _save(_volume, _RESULTS, "lost", [updated], [("VA", 4)])).read_bytes)
        (_volume / name).write_bytes(_UNREADABLE[damage](good, _volume))
        with pytest.raises(DeltaFileUnreadableError):
            read_delta_file(_volume / name, table=_RESULTS)
    epoch = world.log.commit(_RESULTS, [("VA", 1), ("VA", 4)], name)
    # the other table's change, whose file is whole: its IL row applies while results waits; its VA row is held with
    # results' VA until the wait ends (a waiting table's scope is held whole in every table, the owner's ruling of
    # 2026-12-14), then applies with VA's label
    tallied = _row("IL", 2, 72, "tallied")
    tallied_va = _row("VA", 2, 73, "tallied")
    world.db.insert(_TALLIES, [tallied, tallied_va])
    world.log.commit(_TALLIES, [("IL", 2), ("VA", 2)], _save(_volume, _TALLIES, "fine", [tallied, tallied_va]))
    world.lock.commit("state:VA", "state:IL")
    why = "file_missing" if damage is None else "file_unreadable"
    waits = _counted("copy_follower_delta_file_waits_total", {"table": _RESULTS, "why": why})
    asked = _counted("copy_follower_delta_file_recreate_requests_total", {"table": _RESULTS, "outcome": "recreated"})
    # the writer serves under the lease, and recreates once the test lets it
    let = asyncio.Event()
    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        world.bus.registrations[0].cb = _gate(world.bus.registrations[0].cb, let)
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: len(world.bus.requests) == 1), timeout=5)

        assert world.copy_l3.statements == 0, "a copy never reads a lost or damaged file's change from L3"
        assert _copy(world.backend, _RESULTS) == held, "nothing of the waiting table is applied"
        assert name in world.follower.status().waiting_for_file[_RESULTS]
        assert why in world.follower.status().waiting_for_file[_RESULTS]
        tallies = _copy(world.backend, _TALLIES)
        tallies_l3 = [(*row[:-1], _instant(row[-1])) for row in world.db.held(_TALLIES)]
        assert [row for row in tallies if row[0] == "IL"] == [row for row in tallies_l3 if row[0] == "IL"], (
            "another table's scope the wait does not hold is applied while one waits"
        )
        assert [row for row in tallies if row[0] == "VA"] == [row for row in tallies_before if row[0] == "VA"], (
            "another table's row of the waiting scope is held with it"
        )
        assert _counted("copy_follower_delta_file_waits_total", {"table": _RESULTS, "why": why}) - waits == 1

        let.set()
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()

    assert _same(world, _RESULTS) and _same(world, _TALLIES)
    assert world.copy_l3.statements == 0
    assert len(world.bus.requests) == 1, "the copy asked the writer once"
    assert json.loads(world.bus.requests[0]) == {"table": _RESULTS, "file": name, "epoch": epoch}
    assert (
        _counted("copy_follower_delta_file_recreate_requests_total", {"table": _RESULTS, "outcome": "recreated"})
        - asked
        == 1
    )
    assert world.writer_l3.statements == 1, "the writer read the change's two keys in one keyed statement"


async def test_a_version_named_file_is_applied_by_a_copy_and_recreated_under_its_own_name(_volume: Path) -> None:
    """Flips if a delta file named by its write's version (decision 53, ``v<version>-<unique>``) is refused anywhere a
    copy or the writer's recreate takes a name: the copy applies a whole one, and a missing one is recreated under its
    own versioned name (never renamed, so the version a full's coverage reads stays the file's), then applied."""
    world = _world()
    await _warmed(world)
    tallied = _row("VA", 2, 72, "tallied")
    world.db.insert(_TALLIES, [tallied])
    whole = _save(_volume, _TALLIES, delta_files.versioned_write_id(7, "fine"), [tallied])
    assert delta_files.delta_file_version(whole) == 7
    world.log.commit(_TALLIES, [("VA", 2)], whole)
    updated = _row("VA", 1, 61, "second")
    world.db.insert(_RESULTS, [updated])
    name = f"{_RESULTS}/{delta_files.versioned_write_id(7, 'lost')}.arrow"
    world.log.commit(_RESULTS, [("VA", 1)], name)
    world.lock.commit("state:VA")
    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()
    assert (_volume / name).is_file(), "recreated under its own versioned name"
    assert delta_files.delta_file_version(name) == 7
    assert _same(world, _RESULTS) and _same(world, _TALLIES)
    assert world.copy_l3.statements == 0


async def test_recreating_a_gone_file_the_current_full_covers_answers_covered_and_reads_no_l3(_volume: Path) -> None:
    """Flips if the writer, asked for a delta file a fold that deletes took once its full covered it (decision 54), reads
    L3 to write it again (or answers lost) instead of answering ``covered``: the full holds that change. A gone file
    the full does not cover is still recreated from L3."""
    world = _world()
    await _warmed(world)
    covered = f"{_RESULTS}/{delta_files.versioned_write_id(3, 'gone')}.arrow"
    later = f"{_RESULTS}/{delta_files.versioned_write_id(9, 'gone')}.arrow"
    volume_fulls.publish_full_manifest(
        _volume, term=9, tables={_RESULTS: volume_fulls.FullTable(version="inc:1", folded_below=9)}
    )
    world.db.insert(_RESULTS, [_row("VA", 1, 61, "second")])
    epoch = world.log.commit(_RESULTS, [("VA", 1)], covered)
    assert await world.recreator.recreate(_RESULTS, covered, epoch) == "covered"
    assert world.writer_l3.statements == 0 and not (_volume / covered).exists(), "no L3 read, nothing written"
    world.db.insert(_RESULTS, [_row("VA", 2, 62, "third")])
    epoch = world.log.commit(_RESULTS, [("VA", 2)], later)
    assert await world.recreator.recreate(_RESULTS, later, epoch) == "recreated", "not covered: written again from L3"
    assert world.writer_l3.statements == 1 and (_volume / later).is_file()


async def test_a_copys_ask_for_a_covered_file_whose_record_left_the_log_answers_covered_and_rebuilds_nothing(
    _volume: Path,
) -> None:
    """Flips if the writer, asked by a copy for a delta file whose epoch's record the log no longer holds, hands the
    table to the recovery (a rebuild of the whole table from L3) when the current full covers the file by its name
    (decision 54: a fold that deletes took it once its full held its change): the full already holds that change, so the
    answer is ``covered`` with nothing read from L3 and nothing rebuilt. A file the full does not cover still goes to
    the recovery, as no record names its keys."""
    world = _world()
    await _warmed(world)
    covered = f"{_RESULTS}/{delta_files.versioned_write_id(3, 'gone')}.arrow"
    later = f"{_RESULTS}/{delta_files.versioned_write_id(9, 'gone')}.arrow"
    volume_fulls.publish_full_manifest(
        _volume, term=9, tables={_RESULTS: volume_fulls.FullTable(version="inc:1", folded_below=9)}
    )
    world.db.insert(_RESULTS, [_row("VA", 1, 61, "second")])
    epoch = world.log.commit(_RESULTS, [("VA", 1)], covered)
    del world.log.records[(_RESULTS, epoch)]
    assert await world.recreator.recreate(_RESULTS, covered, epoch) == "covered"
    assert world.recovery.handed == [], "the whole table rebuilt from L3 for a change the full holds"
    assert world.writer_l3.statements == 0 and not (_volume / covered).exists(), "no L3 read, nothing written"
    world.db.insert(_RESULTS, [_row("VA", 2, 62, "third")])
    epoch = world.log.commit(_RESULTS, [("VA", 2)], later)
    del world.log.records[(_RESULTS, epoch)]
    assert await world.recreator.recreate(_RESULTS, later, epoch) == "recovering", "not covered: the recovery"
    assert world.recovery.handed == [(_RESULTS, epoch, later)]


async def test_a_table_waiting_for_a_file_keeps_the_scopes_of_its_held_keys_at_the_epoch_the_copy_holds(
    _volume: Path,
) -> None:
    """Flips if, while a table waits for a change's file (decision 29), the copy is labelled at the writer's new stamp
    for the scope of the change it holds back (Virginia's): a reader would read the old row as current. A scope no
    held change names (Illinois, moved by the other table) is labelled current; once the file is back and applied, the
    label is the writer's stamp."""
    world = _world()
    await _warmed(world)
    va_before = world.lock.epochs["state:VA"]
    updated = _row("VA", 1, 61, "second")
    world.db.insert(_RESULTS, [updated])
    name = f"{_RESULTS}/lost.arrow"
    world.log.commit(_RESULTS, [("VA", 1)], name)
    world.lock.commit("state:VA")
    tallied = _row("IL", 2, 72, "tallied")
    world.db.insert(_TALLIES, [tallied])
    world.log.commit(_TALLIES, [("IL", 2)], _save(_volume, _TALLIES, "fine", [tallied]))
    world.lock.commit("state:IL")
    let = asyncio.Event()
    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        world.bus.registrations[0].cb = _gate(world.bus.registrations[0].cb, let)
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: len(world.bus.requests) == 1), timeout=5)
        assert _same(world, _TALLIES)
        stamp = world.follower.status().stamp
        assert isinstance(stamp, PartialStamp), f"labelled {stamp!r} while a table waits"
        assert stamp.epoch("state:VA") == va_before and "state:VA" in stamp.held
        assert stamp.epoch("state:IL") == world.lock.epochs["state:IL"] and "state:IL" not in stamp.held

        let.set()
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()
    assert _same(world, _RESULTS)
    stamp = world.follower.status().stamp
    assert not isinstance(stamp, PartialStamp) and stamp.epochs == world.lock.epochs


def _gate(callback: Any, let: asyncio.Event) -> Any:
    """the writer's subscription, held until ``let``: the test sees the copy waiting before the writer recreates."""

    async def held(message: IncomingMessage) -> None:
        await let.wait()
        await callback(message)

    return held


async def test_a_load_or_clear_whose_file_is_missing_is_recreated_with_l3s_rows_under_its_prefixes(
    _volume: Path,
) -> None:
    """Flips if a load's or a clear's lost file sends the copy to L3 for its prefixes (the registry's old path), or the
    writer's recreation leaves out the prefix it cleared or the rows L3 holds under it now: the copy would keep rows L3
    deleted (decision 23)."""
    world = _world()
    await _warmed(world)
    # IL replaced: every IL row gone, two new ones in
    world.db.delete_state(_RESULTS, "IL")
    world.db.insert(_RESULTS, [_row("IL", 100, 1, "new"), _row("IL", 101, 2, "new")])
    name = f"{_RESULTS}/load.arrow"
    world.log.cleared(_RESULTS, [{"state": "IL"}], name)
    world.lock.commit("state:IL")

    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()

    assert _same(world, _RESULTS)
    assert world.copy_l3.statements == 0
    recreated = read_delta_file(_volume / name, table=_RESULTS)
    assert recreated.prefixes == ({"state": "IL"},)
    assert sorted(change.row["geo_id"] for change in recreated.changes) == [100, 101]


class _RecordingL3(_L3):
    """the writer's L3, keeping every statement and its parameters: what a rebuild read, and by what."""

    def __init__(self, db: _Db) -> None:
        super().__init__(db)
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return await super().fetch(sql, *params)


def _copy_drop(world: _World, volume: Path) -> tuple[str, str]:
    """the loader's shape: a commit that drops VA's rows from the copy only (L3 keeps them) and writes one new IL row,
    its file clearing VA first, then the row; its record whole-table by IL (its row's reach) with VA named apart."""
    world.db.insert(_RESULTS, [_row("IL", 100, 1, "new")])
    delta = TableDelta(name=_RESULTS, types=_TYPES, key=_KEY)
    delta.clears([{"state": "VA"}])
    delta.rows([_row("IL", 100, 1, "new")], list(_NAMES))
    name = write_delta_file(volume, delta, "copy-drop")
    epoch = world.log.copy_dropped(_RESULTS, [{"state": "IL"}], [{"state": "VA"}], name)
    world.lock.commit("state:VA", "state:IL")
    return name, epoch


def _held_states(world: _World) -> list[str]:
    return sorted({row[0] for row in _copy(world.backend, _RESULTS)})


async def test_a_copy_applies_a_drop_from_the_copy_only_from_its_file_and_reads_no_l3(_volume: Path) -> None:
    """Flips if a copy following a commit that dropped a prefix from the copy only and wrote rows of the table (the
    loader's shape) keeps a row under the dropped prefix, misses the commit's row, or reads L3 for either: the drop is
    the file's clear, applied as any clear is, though L3 keeps every row under it."""
    world = _world()
    await _warmed(world)
    _copy_drop(world, _volume)
    assert await world.follower.catch_up()
    assert _held_states(world) == ["IL"], "every VA row dropped from the copy"
    assert sorted(row[1] for row in _copy(world.backend, _RESULTS)) == [0, 1, 2, 3, 4, 100]
    assert world.copy_l3.statements == 0
    assert len([row for row in world.db.held(_RESULTS) if row[0] == "VA"]) == 5, "L3 keeps every VA row"


async def test_a_lost_file_of_a_drop_from_the_copy_only_is_rebuilt_clearing_it_and_reading_nothing_under_it(
    _volume: Path,
) -> None:
    """Flips if the writer, rebuilding from L3 a lost file of a commit that dropped a prefix from the copy only, reads L3
    under that prefix (L3 still holds every row there, so the rebuilt file would put them back into every copy), or
    leaves its clear out (every copy waiting on the file would keep them). The commit's own reach is read as any clear's
    is: the rows L3 holds under it now."""
    world = _world()
    await _warmed(world)
    name, epoch = _copy_drop(world, _volume)
    (_volume / name).unlink()
    writer_l3 = _RecordingL3(world.db)
    recreator = DeltaRecreator(_tables(), writer_l3, world.log, recovery=world.recovery, page_size=50)
    async with serving_recreates(world.bus, _KEY_OF, recreator):
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()
    assert writer_l3.sent, "the commit's own reach was read"
    assert not any("VA" in params for _, params in writer_l3.sent), "nothing read under the copy's drop"
    assert not any("VA" in str(param) for _, params in writer_l3.sent for param in params)
    recreated = read_delta_file(_volume / name, table=_RESULTS)
    assert sorted(prefix["state"] for prefix in recreated.prefixes) == ["IL", "VA"], "the drop cleared again"
    assert {change.row["state"] for change in recreated.changes} == {"IL"}, "no VA row brought back"
    assert _held_states(world) == ["IL"], "the copy keeps no VA row"
    assert world.copy_l3.statements == 0
    assert await world.recreator.recreate(_RESULTS, name, epoch) == "present"


#: one group's two runs in one commit (a backfill, a model rebuild): IL's older run at geo 100, its newer at geo 101
_OLDER: Final = {"state": "IL", "geo_id": "100"}
_NEWER: Final = {"state": "IL", "geo_id": "101"}


def _two_runs(world: _World, volume: Path) -> tuple[str, str]:
    """the loader's shape of the owner's decision of 2026-12-03: one commit writes two runs of one group and drops the
    older from the copy only, its own row of it included (the clear after the rows); L3 keeps both. Its record is
    whole-table by its writes' reach in the drop's shape, the drop named apart."""
    rows = [_row("IL", 100, 1, "older"), _row("IL", 101, 2, "newer")]
    world.db.insert(_RESULTS, rows)
    delta = TableDelta(name=_RESULTS, types=_TYPES, key=_KEY)
    delta.rows(rows, list(_NAMES))
    delta.copy_clears([_OLDER])
    name = write_delta_file(volume, delta, "two-runs")
    epoch = world.log.copy_dropped(_RESULTS, [_OLDER, _NEWER], [_OLDER], name)
    world.lock.commit("state:IL")
    return name, epoch


def _il_geos(world: _World) -> list[int]:
    return sorted(row[1] for row in _copy(world.backend, _RESULTS) if row[0] == "IL")


async def test_a_copy_keeps_only_the_newer_of_two_runs_one_commit_wrote_and_dropped_the_older_of(_volume: Path) -> None:
    """Flips if a copy following a commit that wrote two runs of one group and dropped the older from the copy only
    keeps the older run's row (the commit's own: the drop applies after the commit's rows), loses the newer, or reads
    L3 for either, though L3 keeps both."""
    world = _world()
    await _warmed(world)
    _two_runs(world, _volume)
    assert await world.follower.catch_up()
    assert _il_geos(world) == [0, 1, 2, 3, 4, 101], "the older run dropped, the newer and the rest of IL kept"
    assert world.copy_l3.statements == 0
    assert {row[1] for row in world.db.held(_RESULTS) if row[0] == "IL"} >= {100, 101}, "L3 keeps both runs"


async def test_a_lost_file_of_two_runs_and_a_drop_is_rebuilt_reading_nothing_under_the_drop_with_the_same_rows(
    _volume: Path,
) -> None:
    """Flips if the writer, rebuilding from L3 the lost file of a commit that wrote two runs and dropped the older from
    the copy only, reads L3 under the drop (its reach names the older run: a read would bring it back into every copy),
    leaves the drop out, or ends the copy with other rows than the original file gives it: the newer run alone."""
    world = _world()
    await _warmed(world)
    name, epoch = _two_runs(world, _volume)
    (_volume / name).unlink()
    writer_l3 = _RecordingL3(world.db)
    recreator = DeltaRecreator(_tables(), writer_l3, world.log, recovery=world.recovery, page_size=50)
    async with serving_recreates(world.bus, _KEY_OF, recreator):
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()
    assert writer_l3.sent, "the newer run's reach was read"
    sent = [
        value
        for _, params in writer_l3.sent
        for param in params
        for value in (param if isinstance(param, (list, tuple)) else (param,))
    ]
    assert "101" in map(str, sent), "the newer run read by its own prefix"
    assert "100" not in map(str, sent), "nothing read under the drop"
    recreated = read_delta_file(_volume / name, table=_RESULTS)
    assert {change.row["geo_id"] for change in recreated.changes} == {101}, "the older run is no row of it"
    assert _OLDER in [dict(prefix) for prefix in recreated.prefixes], "the drop cleared again"
    assert _il_geos(world) == [0, 1, 2, 3, 4, 101], "the same rows as the original file gives"
    assert world.copy_l3.statements == 0
    assert await world.recreator.recreate(_RESULTS, name, epoch) == "present"


# --- the writer's side ---------------------------------------------------------------------------------------------


async def test_the_writer_reads_only_the_changes_keys_by_key_and_recreates_once_for_many_requests(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer reads anything of L3 but the change's own keys (by key, counted), writes a key L3 no longer
    holds as anything but a delete marker, or recreates the file once per request rather than once: N copies finding
    one file lost would each cost the writer a read and a write."""
    world = _world()
    world.db.insert(_RESULTS, [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)])
    name = f"{_RESULTS}/lost.arrow"
    epoch = world.log.commit(_RESULTS, [("VA", 1), ("VA", 9)], name)  # VA 9 is gone from L3 since
    written: list[str] = []

    def counted_write(root: Path, delta: TableDelta, write_id: str, **marks: Any) -> str:
        written.append(write_id)
        return write_delta_file(root, delta, write_id, **marks)

    monkeypatch.setattr(delta_recreate, "write_delta_file", counted_write)
    keys = _counted("delta_file_recreate_keys_read_total", {"table": _RESULTS})
    answers = await asyncio.gather(*(world.recreator.recreate(_RESULTS, name, epoch) for _ in range(8)))

    assert set(answers) == {"recreated"}
    assert written == ["lost"], "one recreation for eight requests"
    assert world.writer_l3.statements == 1
    assert _counted("delta_file_recreate_keys_read_total", {"table": _RESULTS}) - keys == 2
    recreated = read_delta_file(_volume / name, table=_RESULTS)
    assert [(c.row["state"], c.row["geo_id"], c.deleted) for c in recreated.changes] == [
        ("VA", 1, False),
        ("VA", 9, True),
    ]
    assert recreated.changes[0].row["votes"] == 11
    # asked again once it reads: present, nothing written or read
    assert await world.recreator.recreate(_RESULTS, name, epoch) == "present"
    assert written == ["lost"] and world.writer_l3.statements == 1


async def test_the_presence_check_matches_a_large_file_s_keys_in_arrow_never_as_python_rows(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer's check that a file holds every key its record names decodes the file's keys to Python
    (``to_pylist`` and a ``key_text`` a row, on the writer's serving process), or miscounts: a 5,000-row file whose
    record names every key reads ``present``, and one key short is recreated."""
    world = _world()
    rows = [_row("VA", geo_id, geo_id) for geo_id in range(5000)]
    world.db.insert(_RESULTS, rows)
    name = _save(_volume, _RESULTS, "large", rows)
    epoch = world.log.commit(_RESULTS, [("VA", geo_id) for geo_id in range(5000)], name)
    decoded: list[Any] = []

    def counted(value: Any) -> str:
        decoded.append(value)
        return key_text(value)

    # the recreator matches keys through delta_files' Arrow text (_text_column), the one place a key could still be
    # decoded a value at a time; it imports no key_text of its own
    assert not hasattr(delta_recreate, "key_text")
    monkeypatch.setattr(delta_files, "key_text", counted)
    assert await world.recreator.recreate(_RESULTS, name, epoch) == "present"
    assert decoded == [], f"{len(decoded)} keys decoded to Python text"
    short = _save(_volume, _RESULTS, "short5k", rows[:-1])
    epoch = world.log.commit(_RESULTS, [("VA", geo_id) for geo_id in range(5000)], short)
    assert await world.recreator.recreate(_RESULTS, short, epoch) == "recreated"


async def test_a_file_lacking_a_key_its_record_names_is_recreated_and_the_copy_reads_no_l3(_volume: Path) -> None:
    """Flips if a copy reads from L3 a key its epoch's record names and its file holds no change of (the old
    ``key_not_in_file`` fallback: every copy at once, decision 29), or if the writer answers such a file ``present``
    (it reads whole) so the copy never gets the key: the copy waits and asks, the writer recreates the file once from
    the record, and the copy applies it, ending equal to L3 with no statement of its own."""
    world = _world()
    await _warmed(world)
    world.db.insert(_RESULTS, [_row("VA", 1, 11), _row("VA", 2, 12)])
    # the file holds VA 1 alone; the record names VA 1 and VA 2
    name = _save(_volume, _RESULTS, "short", [_row("VA", 1, 11)])
    world.log.commit(_RESULTS, [("VA", 1), ("VA", 2)], name)
    world.lock.commit("state:VA")
    recreated = _counted("delta_file_recreations_total", {"table": _RESULTS, "outcome": "recreated"})

    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        await world.follower.catch_up()
        assert "key_not_in_file" in world.follower.status().waiting_for_file[_RESULTS]
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()

    assert world.copy_l3.statements == 0, "the copy never reads a key its file lacks from L3"
    assert _counted("delta_file_recreations_total", {"table": _RESULTS, "outcome": "recreated"}) - recreated == 1
    assert world.writer_l3.statements == 1, "the writer read the record's keys by key, once"
    assert _same(world, _RESULTS)
    world.follower.stop()


# --- what a recreated file names, against the original (design-frontend-full-and-delta-loads.md, "To confirm") -----
#
# A maker of browser deltas reads only a pipeline file's keys, states, delete flags and prefixes
# (delta_files.read_delta_key_rows). These pin what a recreated file names against the file it replaces, as the code
# makes it today (DeltaRecreator._delta_from_l3): the keys come from the ONE record the request names, the rows and the
# delete flags from L3 as it is NOW, the prefixes from that record. Since these differences were pinned, the writer marks
# a recreated file (its metadata, ``threetears.delta.recreated``) so a keys reader treats it as keys unknown; the
# differences themselves stand, as pinned.

#: the recreate mark's metadata key, as the file holds it (``delta_files``' private name for it is not reached here)
_RECREATED = b"threetears.delta.recreated"


def _moved(path: Path, state_column: str = "state") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    read = delta_files.read_delta_key_rows(path, state_column=state_column)
    return read.rows.to_pylist(), read.prefixes.to_pylist()


def _schema_metadata(path: Path) -> dict[bytes, bytes]:
    return dict(delta_files.read_volume_file(path).schema.metadata or {})


async def test_a_recreated_file_names_the_originals_keys_deletes_and_prefixes_when_l3_has_not_moved_since(
    _volume: Path,
) -> None:
    """Flips if a file recreated while L3 still holds what the commit left names other keys, other delete flags or
    other prefixes than the original: a maker reading its keys would make another change. Also pins that the recreated
    file's metadata is the original's plus the recreate mark alone (``threetears.delta.recreated``), which the keys read
    reports; an original never carries it."""
    world = _world()
    world.db.insert(_RESULTS, [_row("VA", 1, 11)])
    original = _save(_volume, _RESULTS, "orig", [_row("VA", 1, 11)], deletes=[("VA", 9)])
    before, before_prefixes = _moved(_volume / original)
    metadata = _schema_metadata(_volume / original)
    epoch = world.log.commit(_RESULTS, [("VA", 1), ("VA", 9)], original)
    (_volume / original).unlink()
    assert await world.recreator.recreate(_RESULTS, original, epoch) == "recreated"
    after, after_prefixes = _moved(_volume / original)
    assert (
        after
        == before
        == [
            {"state": "VA", "geo_id": 1, "_3tears_deleted": False},
            {"state": "VA", "geo_id": 9, "_3tears_deleted": True},
        ]
    )
    assert after_prefixes == before_prefixes == []
    recreated = _schema_metadata(_volume / original)
    assert _RECREATED not in metadata, "an original carries no recreate mark"
    assert set(recreated) == set(metadata) | {_RECREATED}, "the recreate mark is the only metadata added"
    marked = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert marked.recreated and not marked.confirmed

    # a load's or a clear's: the record's prefixes, and the keys L3 holds under them now
    world.db.delete_state(_RESULTS, "IL")
    world.db.insert(_RESULTS, [_row("IL", 100, 1, "new")])
    load = TableDelta(name=_RESULTS, types=_TYPES, key=_KEY)
    load.clears([{"state": "IL"}])
    load.rows([_row("IL", 100, 1, "new")], list(_NAMES))
    loaded = write_delta_file(_volume, load, "load")
    loaded_before = _moved(_volume / loaded)
    assert loaded_before[1] == [{"state": "IL", "geo_id": None, "_3tears_prefix_width": 1}]
    epoch = world.log.cleared(_RESULTS, [{"state": "IL"}], loaded)
    (_volume / loaded).unlink()
    assert await world.recreator.recreate(_RESULTS, loaded, epoch) == "recreated"
    assert _moved(_volume / loaded) == loaded_before


async def test_a_recreated_file_takes_its_delete_flags_from_l3_now_not_from_the_commit(_volume: Path) -> None:
    """Pins (does not endorse) that a recreated file's delete flags are L3's at the recreate, not the commit's: a key
    the commit wrote and a later commit deleted is a delete marker, and a key the commit deleted and a later commit wrote
    again is a row. The keys are the same; a maker reading only this file would see the later commit's effect early
    (harmless when it also applies the later commit, as every chain does: newest per key)."""
    world = _world()
    original = _save(_volume, _RESULTS, "flips", [_row("VA", 1, 11)], deletes=[("VA", 9)])
    epoch = world.log.commit(_RESULTS, [("VA", 1), ("VA", 9)], original)
    world.db.insert(_RESULTS, [_row("VA", 9, 99, "back")])  # VA 1 never in L3 now: deleted since; VA 9 written again
    (_volume / original).unlink()
    assert await world.recreator.recreate(_RESULTS, original, epoch) == "recreated"
    rows, _prefixes = _moved(_volume / original)
    assert rows == [
        {"state": "VA", "geo_id": 1, "_3tears_deleted": True},
        {"state": "VA", "geo_id": 9, "_3tears_deleted": False},
    ]


@pytest.mark.parametrize("asked", [(0,), (1,), (2,), (2, 0), (1, 2, 0)], ids=lambda order: "-".join(map(str, order)))
async def test_a_recreated_file_of_a_commit_split_over_records_names_every_records_keys_whichever_is_asked(
    _volume: Path, asked: tuple[int, ...]
) -> None:
    """Flips if a commit too large for one record (several consecutive records naming one file, ``changed_row_runs``)
    is rebuilt from the asked record alone, or a later ask for another record renames the file over with fewer keys: a
    maker reading the file's keys would miss the other records'. Asked in each order, the file names the union of the
    records' keys, the neighbouring records of the table naming other files are left out, and it is not partial.

    Corrected (plan T8, 2026-12-02): this pinned that the rebuilt file named the asked record's keys alone (VA 2 gone).
    That lost keys: a copy at the next record heard ``key_not_in_file``, asked for that record, and the file was renamed
    over with only its keys. The writer now reads the whole run from the log by the table's key and rebuilds from it."""
    world = _world()
    rows = [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)]
    world.db.insert(_RESULTS, [*rows, _row("VA", 8, 18), _row("VA", 9, 19)])
    before = _save(_volume, _RESULTS, "before", [_row("VA", 8, 18)])
    original = _save(_volume, _RESULTS, "split", rows)
    after = _save(_volume, _RESULTS, "after", [_row("VA", 9, 19)])
    world.log.commit(_RESULTS, [("VA", 8)], before)
    epochs = list(world.log.split(_RESULTS, [[("VA", geo)] for geo in (1, 2, 3)], original))
    world.log.commit(_RESULTS, [("VA", 9)], after)
    (_volume / original).unlink()
    union = [{"state": "VA", "geo_id": geo, "_3tears_deleted": False} for geo in (1, 2, 3)]
    first, *rest = asked
    assert await world.recreator.recreate(_RESULTS, original, epochs[first]) == "recreated"
    assert _moved(_volume / original)[0] == union
    for index in rest:
        # a later ask for another record of the run finds every key it names: the file is left as it is
        assert await world.recreator.recreate(_RESULTS, original, epochs[index]) == "present"
        assert _moved(_volume / original)[0] == union
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.recreated and not read.recreated_partial


class _FrontLog(_Log):
    """a log whose front has passed every count at or below ``front``: those records are gone, and a walk starting
    below it says ``aged_out`` (the real log's answer)."""

    def __init__(self, front: int) -> None:
        super().__init__()
        self.front = front

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        if int(token.rpartition(":")[2]) <= self.front:
            return None
        return await super().change(table_name, token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        walk = await super().changes_after(table_name, after, upto)
        if int(after.rpartition(":")[2]) < self.front:
            return EpochWalk(changes=walk.changes, complete=False, first_missing=walk.first_missing, reason="aged_out")
        return walk


async def test_a_split_commit_whose_first_records_the_log_no_longer_holds_is_rebuilt_from_the_rest_marked_partial(
    _volume: Path,
) -> None:
    """Flips if a run whose start the log cannot show (its front passed the epochs before the asked record) is rebuilt
    as if whole: its keys may be fewer than the commit's, so the file must say partial for a keys reader to treat the
    table's keys as unknown; a copy still applies it. Flips too if the rebuild drops the records the log still holds."""
    log = _FrontLog(front=1)
    db = _Db()
    recreator = DeltaRecreator(_tables(), _L3(db), log, page_size=50)
    db.insert(_RESULTS, [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)])
    original = _save(_volume, _RESULTS, "front", [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)])
    # VA 1's record is past the front
    assert list(log.split(_RESULTS, [[("VA", geo)] for geo in (1, 2, 3)], original))[-1] == f"{_RESULTS}-inc:3"
    (_volume / original).unlink()
    partial_before = _counted("delta_file_recreated_partial_total", {"table": _RESULTS, "why": "unbounded"})
    assert await recreator.recreate(_RESULTS, original, f"{_RESULTS}-inc:3") == "recreated"
    assert [row["geo_id"] for row in _moved(_volume / original)[0]] == [2, 3]
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.recreated and read.recreated_partial
    partial = _counted("delta_file_recreated_partial_total", {"table": _RESULTS, "why": "unbounded"})
    assert partial - partial_before == 1, "the partial recreation was not counted once"


class _CountedLog(_Log):
    """a log that counts the records each walk of a table reads."""

    def __init__(self) -> None:
        super().__init__()
        self.walked = 0

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        walk = await super().changes_after(table_name, after, upto)
        self.walked += len(walk.changes)
        return walk


def _recreator_over(log: _Log) -> tuple[DeltaRecreator, _Db]:
    db = _Db()
    return DeltaRecreator(_tables(), _L3(db), log, page_size=50), db


@pytest.mark.parametrize("asked", [0, 1, 2])
async def test_a_split_commit_with_other_commits_records_between_its_own_is_rebuilt_whole_whichever_is_asked(
    _volume: Path, asked: int
) -> None:
    """Flips if another commit's records of the table appended between a split commit's records (two commits of the
    table appended at once interleave: nothing holds a table's appends together) stop the walk for the commit's
    records short, so the rebuilt file lacks the records past them and is still reported whole. Here a commit naming
    another file, one naming none and a load's intent naming yet another sit between each of the commit's records;
    whichever record is asked, the file names all three records' keys, none of the others', and is not partial."""
    log = _Log()
    recreator, db = _recreator_over(log)
    rows = [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)]
    db.insert(_RESULTS, [*rows, _row("VA", 8, 18), _row("VA", 9, 19)])
    original = _save(_volume, _RESULTS, "split", rows)
    other = _save(_volume, _RESULTS, "other", [_row("VA", 8, 18)])
    intent = _save(_volume, _RESULTS, "intent", [_row("VA", 9, 19)])
    epochs = []
    for epoch in log.split(_RESULTS, [[("VA", geo)] for geo in (1, 2, 3)], original):
        epochs.append(epoch)
        log.commit(_RESULTS, [("VA", 8)], other)
        log.commit(_RESULTS, [("VA", 9)], None)
        log.intent(_RESULTS, [{"state": "VA"}], intent, "writer-beat")
    (_volume / original).unlink()
    assert await recreator.recreate(_RESULTS, original, epochs[asked]) == "recreated"
    assert [row["geo_id"] for row in _moved(_volume / original)[0]] == [1, 2, 3]
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.recreated and not read.recreated_partial


async def test_a_split_commit_whose_last_records_are_not_appended_yet_is_rebuilt_from_those_there_marked_partial(
    _volume: Path,
) -> None:
    """Flips if a commit whose later records the log does not hold yet (its writer is still appending them, or its
    append failed and the ledger's retry has not landed) is rebuilt as if whole: the table's newest epoch is reached
    with a part missing, so the file holds the parts found and says partial."""
    log = _Log()
    recreator, db = _recreator_over(log)
    db.insert(_RESULTS, [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)])
    original = _save(_volume, _RESULTS, "unfinished", [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)])
    appending = log.split(_RESULTS, [[("VA", geo)] for geo in (1, 2, 3)], original)
    first, _second = next(appending), next(appending)
    log.commit(_RESULTS, [("VA", 8)], None)
    (_volume / original).unlink()
    assert await recreator.recreate(_RESULTS, original, first) == "recreated"
    assert [row["geo_id"] for row in _moved(_volume / original)[0]] == [1, 2]
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.recreated and read.recreated_partial


async def test_a_split_commit_from_a_writer_built_before_parts_is_rebuilt_from_its_neighbours_marked_partial(
    _volume: Path,
) -> None:
    """Flips if records naming no place among their commit's (a writer built before parts) are rebuilt as if the run
    were known whole: a concurrent commit's record between them would have stopped the walk short, unseen. The
    neighbouring records naming the file are still gathered (so a later ask does not rename the file over with fewer
    keys), and the file says partial."""
    log = _Log()
    recreator, db = _recreator_over(log)
    db.insert(_RESULTS, [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)])
    original = _save(_volume, _RESULTS, "legacy", [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 3, 13)])
    epochs = [log.commit(_RESULTS, [("VA", geo)], original, legacy=True) for geo in (1, 2, 3)]
    (_volume / original).unlink()
    assert await recreator.recreate(_RESULTS, original, epochs[1]) == "recreated"
    assert [row["geo_id"] for row in _moved(_volume / original)[0]] == [1, 2, 3]
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.recreated and read.recreated_partial


async def test_a_one_record_commit_is_rebuilt_whole_reading_no_other_record(_volume: Path) -> None:
    """Flips if a commit of one record (``part`` ``(0, 1)``) sends the writer walking the table's records for parts
    that do not exist: the rebuild's work is the commit's, and it is whole."""
    log = _CountedLog()
    recreator, db = _recreator_over(log)
    db.insert(_RESULTS, [_row("VA", 1, 11), _row("VA", 8, 18)])
    original = _save(_volume, _RESULTS, "single", [_row("VA", 1, 11)])
    log.commit(_RESULTS, [("VA", 8)], None)
    epoch = log.commit(_RESULTS, [("VA", 1)], original)
    log.commit(_RESULTS, [("VA", 8)], None)
    (_volume / original).unlink()
    assert await recreator.recreate(_RESULTS, original, epoch) == "recreated"
    assert log.walked == 0
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.recreated and not read.recreated_partial
    assert [row["geo_id"] for row in _moved(_volume / original)[0]] == [1]


async def test_a_reader_asking_for_a_named_file_hears_it_rebuilt_or_exactly_why_not_and_starts_no_recovery(
    _volume: Path,
) -> None:
    """Flips if a reader that is not a copy cannot ask for a lost delta file by table, file and epoch through the
    writer's served path, or if its ask for a file whose record the log no longer holds, or whose commit lists no keys,
    hands the table to a whole-table recovery (the copy's answer) instead of saying why: ``record_not_in_log``,
    ``keys_not_listed``. A copy's ask for the same file still recovers, as before."""
    world = _world()
    ask = DeltaRecreateRequester(world.bus, _KEY_OF)
    world.db.insert(_RESULTS, [_row("VA", 1, 11)])
    kept = _save(_volume, _RESULTS, "kept", [_row("VA", 1, 11)])
    epoch = world.log.commit(_RESULTS, [("VA", 1)], kept)
    big = f"{_RESULTS}/big.arrow"
    too_large = world.log.too_large(_RESULTS, big)
    aged = f"{_RESULTS}-inc:99"

    assert await ask.named_file(_RESULTS, kept, epoch) == "no_writer"
    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        assert await ask.named_file(_RESULTS, kept, epoch) == "present"
        (_volume / kept).unlink()
        assert await ask.named_file(_RESULTS, kept, epoch) == "recreated"
        assert _moved(_volume / kept)[0] == [{"state": "VA", "geo_id": 1, "_3tears_deleted": False}]
        assert await ask.named_file(_RESULTS, f"{_RESULTS}/aged.arrow", aged) == "record_not_in_log"
        assert await ask.named_file(_RESULTS, big, too_large) == "keys_not_listed"
        assert world.recovery.handed == [], "a reader's named ask started no recovery of the table"
        assert await ask(_RESULTS, big, too_large) == "recovering", "a copy's ask recovers, as before"
        assert world.recovery.handed == [(_RESULTS, too_large, big)]
    body = json.loads(world.bus.requests[-2])
    assert body == {"table": _RESULTS, "want": "file", "file": big, "token": too_large}


@pytest.fixture
async def workers() -> Any:
    made = ProcessWorkers(workers=1, name="test delta recreate")
    try:
        yield made
    finally:
        await made.close()


class _Bracket:
    """the epoch-range reader (the restore index's range read, ``l3.noted_keys``): answers the keys whose version L3
    holds stamped in the asked bracket, from each key's stamp as the test sets it; records every bracket asked. ``word``
    answers the reader's refusal instead (``notes_unavailable``: a table that carries no row epoch)."""

    def __init__(self, stamped: Mapping[tuple[str, int], int], word: str | None = None) -> None:
        self.stamped = dict(stamped)
        self.word = word
        self.asked: list[tuple[datetime, datetime]] = []

    async def noted_keys(self, table: str, *, noted_between: tuple[datetime, datetime], **_: Any) -> Any:
        self.asked.append(noted_between)
        if self.word is not None:
            return self.word
        floor, ceiling = epoch_range(noted_between)
        keys = tuple((state, str(geo)) for (state, geo), stamp in self.stamped.items() if floor <= stamp <= ceiling)
        return NotedKeysPage(keys=keys, whole_table=False, next=None)


#: the list's incarnation for the tests' tokens (``_Log``'s ``{table}-inc:{count}``)
_LISTED = f"{_RESULTS}-inc"
#: a commit's bracket: an epoch's wall part is ``>> 15``; its stamps lie inside one millisecond
_S_MIN = (1 << 50) + 100
_S_MAX = _S_MIN + 7


def _listed(volume: Path, *changes: EpochChange, gap: tuple[str, str] | None = None) -> None:
    """the table's durable list: an entry a record, numbered from 1, then a gap entry when given."""
    entries = [delta_list_entry(index, change) for index, change in enumerate(changes, 1)]
    if gap is not None:
        entries.append(delta_list_gap(len(entries) + 1, *gap))
    as_the_pool(append_delta_list_job, str(volume), _RESULTS, _LISTED, f"{_LISTED}:0", tuple(entries))


def _aged(token: str, file: str, keys: Sequence[tuple[str, int]], **fields: Any) -> EpochChange:
    """a record the log no longer holds, as its list entry was made from it."""
    rows = [ChangedRow(ids=[state, str(geo)]) for state, geo in keys]
    return EpochChange(table=_RESULTS, token=token, rows=rows, delta_file=file, part=(0, 1), **fields)


async def test_a_named_ask_past_the_log_is_rebuilt_from_the_list_s_bracket_marked_partial_starting_no_recovery(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if a reader's named ask for a lost file whose record has left the log (plan T9) is answered anything but a
    rebuild from the durable list's entry alone: its keys read back by the commit's bracket ``[s_min, s_max]`` (the
    bracket asked must hold both ends and be no wider than their milliseconds), their rows by key, a key L3 no longer
    holds (the commit's delete, its gone marker in the bracket) a delete marker, a key stamped outside the bracket left
    out; written under its name and marked partial (L3 past the log may lack a key the commit wrote); with no recovery of
    the table started. A file that still reads whole is answered ``present`` with nothing read. A copy's ask for the
    same file keeps decision 28's recovery (a copy would apply a partial file as complete)."""
    db, log, recovery = _Db(), _Log(), _Recovery()
    stamped = {("VA", 1): _S_MIN, ("VA", 2): _S_MIN + 3, ("VA", 9): _S_MAX, ("VA", 5): _S_MAX + (2 << 15)}
    bracket = _Bracket(stamped)
    writer_l3 = _L3(db)
    recreator = DeltaRecreator(
        _tables(), writer_l3, log, recovery=recovery, page_size=50, workers=workers, notes=bracket
    )
    db.insert(_RESULTS, [_row("VA", 1, 11), _row("VA", 2, 12), _row("VA", 5, 15)])  # VA 9: the commit deleted it
    original = _save(_volume, _RESULTS, "aged", [_row("VA", 1, 11), _row("VA", 2, 12)], deletes=[("VA", 9)])
    token = f"{_LISTED}:7"
    _listed(_volume, _aged(token, original, [("VA", 1), ("VA", 2), ("VA", 9)], s_min=_S_MIN, s_max=_S_MAX))

    assert await recreator.recreate_named(_RESULTS, original, token) == "present"
    assert writer_l3.statements == 0 and bracket.asked == [], "a file that reads whole is left as it is"
    (_volume / original).unlink()
    read_before = _counted("delta_file_recreate_keys_read_total", {"table": _RESULTS})
    past_log = {"table": _RESULTS, "why": "past_log"}
    partial_before = _counted("delta_file_recreated_partial_total", past_log)
    assert await recreator.recreate_named(_RESULTS, original, token) == "recreated"
    assert _counted("delta_file_recreated_partial_total", past_log) - partial_before == 1

    assert sorted(_moved(_volume / original)[0], key=lambda row: row["geo_id"]) == [
        {"state": "VA", "geo_id": 1, "_3tears_deleted": False},
        {"state": "VA", "geo_id": 2, "_3tears_deleted": False},
        {"state": "VA", "geo_id": 9, "_3tears_deleted": True},
    ]
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.recreated and read.recreated_partial
    [asked] = bracket.asked
    floor, ceiling = epoch_range(asked)
    assert floor <= _S_MIN and _S_MAX <= ceiling and ceiling - floor < 1 << 15, (floor, ceiling)
    assert _counted("delta_file_recreate_keys_read_total", {"table": _RESULTS}) - read_before == 3
    assert recovery.handed == [], "a reader's named ask started no recovery of the table"
    (_volume / original).unlink()
    assert await recreator.recreate(_RESULTS, original, token) == "recovering", "a copy's ask recovers, as before"
    assert recovery.handed == [(_RESULTS, token, original)]


async def test_a_named_ask_past_the_log_the_list_cannot_rebuild_is_answered_why_typed_reading_nothing(
    _volume: Path, workers: ProcessWorkers
) -> None:
    """Flips if a named ask past the log that the durable list cannot rebuild is answered by a guess, a read of L3, a
    whole-table recovery, or anything but its typed reason (plan T9, C): an entry from a writer built before ``s_max``
    is ``no_bracket``; a whole-table entry (a load's or a clear's prefixes, which the list does not keep) is
    ``keys_not_listed``; a token in a gap, past the list's newest entry, at no record, or of a table with no list is
    ``record_not_in_log``, as a writer given no workers answers every such ask; a table that carries no row epoch (the
    range reader's ``notes_unavailable``) is ``no_bracket``; an entry naming another file than the one asked is
    refused."""
    db, log, recovery = _Db(), _Log(), _Recovery()
    bracket = _Bracket({("VA", 1): _S_MIN})
    writer_l3 = _L3(db)
    recreator = DeltaRecreator(
        _tables(), writer_l3, log, recovery=recovery, page_size=50, workers=workers, notes=bracket
    )
    older = f"{_RESULTS}/older.arrow"
    load = f"{_RESULTS}/load.arrow"
    kept = f"{_RESULTS}/kept.arrow"
    _listed(
        _volume,
        _aged(f"{_LISTED}:3", older, [("VA", 1)], s_min=_S_MIN),
        EpochChange(
            table=_RESULTS,
            token=f"{_LISTED}:4",
            whole_table=True,
            prefixes=[{"state": "VA"}],
            delta_file=load,
            s_min=_S_MIN,
            s_max=_S_MAX,
            part=(0, 1),
        ),
        _aged(f"{_LISTED}:6", kept, [("VA", 1)], s_min=_S_MIN, s_max=_S_MAX),
        gap=(f"{_LISTED}:6", f"{_LISTED}:9"),
    )

    assert await recreator.recreate_named(_RESULTS, older, f"{_LISTED}:3") == "no_bracket"
    assert await recreator.recreate_named(_RESULTS, load, f"{_LISTED}:4") == "keys_not_listed"
    assert await recreator.recreate_named(_RESULTS, kept, f"{_LISTED}:5") == "record_not_in_log", "no record at 5"
    assert await recreator.recreate_named(_RESULTS, kept, f"{_LISTED}:8") == "record_not_in_log", "in the gap"
    assert await recreator.recreate_named(_RESULTS, kept, f"{_LISTED}:12") == "record_not_in_log", "not listed yet"
    assert await recreator.recreate_named(_TALLIES, kept, f"{_TALLIES}-inc:6") == "record_not_in_log", "no list"
    with pytest.raises(ValueError, match="names"):
        await recreator.recreate_named(_RESULTS, older, f"{_LISTED}:6")
    unwired = DeltaRecreator(_tables(), writer_l3, log, recovery=recovery, page_size=50, notes=bracket)
    assert await unwired.recreate_named(_RESULTS, kept, f"{_LISTED}:6") == "record_not_in_log"
    assert writer_l3.statements == 0 and bracket.asked == [], "nothing read from L3 for any of them"
    no_epoch = DeltaRecreator(
        _tables(),
        writer_l3,
        log,
        recovery=recovery,
        page_size=50,
        workers=workers,
        notes=_Bracket({}, "notes_unavailable"),
    )
    assert await no_epoch.recreate_named(_RESULTS, kept, f"{_LISTED}:6") == "no_bracket"
    assert writer_l3.statements == 0 and not (_volume / kept).exists()
    assert recovery.handed == [], "a reader's named ask started no recovery of the table"


async def test_a_writer_older_than_the_named_ask_refuses_it_and_starts_no_recovery(_volume: Path) -> None:
    """Flips if a writer that reads only the copy's request (``table``, ``file``, ``epoch``) takes a reader's named ask
    as a copy's: it would answer a lost record with a whole-table recovery. The named ask names its epoch ``token``, so
    an older writer refuses it (the reader hears ``failed`` and asks again)."""
    world = _world()

    async def older(payload: bytes) -> bytes:
        body = json.loads(payload)
        if not all(isinstance(body.get(name), str) and body[name] for name in ("table", "file", "epoch")):
            raise ValueError(f"a recreate request names a table, a file and an epoch, as text: got {body!r}")
        return (await world.recreator.recreate(body["table"], body["file"], body["epoch"])).encode()

    ask = DeltaRecreateRequester(world.bus, _KEY_OF)
    async with serve_owner(world.bus, _KEY_OF, older, family=DELTA_FILES_FORWARD_FAMILY):
        assert await ask.named_file(_RESULTS, f"{_RESULTS}/aged.arrow", f"{_RESULTS}-inc:99") == "failed"
    assert world.recovery.handed == []


async def test_a_recreated_delete_of_a_table_keyed_without_its_state_carries_no_state(_volume: Path) -> None:
    """Pins (does not endorse) that the writer recreates a delete marker of a table whose key does not name its state
    (decision 27's ``delta_scope``) with no state: the original's marker carries the delete's state, the recreated
    one's state column is null (no record names a delete's state; plan T8 item 2's writer half is not built). Flips
    too if the keys read does not report that marker as state unknown, typed, row by row: a maker filing deletes by
    state must send it to every state's cut, never read the null as a state."""
    by_geo = "by_geo"
    db, log = _Db(), _Log()
    db.db.execute(
        f"CREATE TABLE {by_geo} (state VARCHAR, geo_id BIGINT, votes BIGINT, note VARCHAR, "
        "date_created TIMESTAMPTZ, PRIMARY KEY (geo_id))"
    )
    table = FollowedTable(name=by_geo, key=("geo_id",), columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
    recreator = DeltaRecreator([table], _L3(db), log, page_size=50)
    delta = TableDelta(name=by_geo, types=_TYPES, key=("geo_id",), scope_column="state")
    delta.deletes([(7,)], scope="IL")
    original = write_delta_file(_volume, delta, "scoped")
    assert _moved(_volume / original)[0] == [{"geo_id": 7, "state": "IL", "_3tears_deleted": True}]
    epoch = f"{by_geo}-inc:1"
    log.counts[by_geo] = 1
    log.records[(by_geo, epoch)] = EpochChange(
        table=by_geo, token=epoch, rows=[ChangedRow(ids=["7"])], delta_file=original
    )
    (_volume / original).unlink()
    assert await recreator.recreate(by_geo, original, epoch) == "recreated"
    assert _moved(_volume / original)[0] == [{"geo_id": 7, "state": None, "_3tears_deleted": True}]
    read = delta_files.read_delta_key_rows(_volume / original, state_column="state")
    assert read.state_unknown.to_pylist() == [True]


async def test_a_recreated_file_carries_the_recreate_mark_with_its_time_and_an_original_does_not(_volume: Path) -> None:
    """Flips if a recreated file carries no mark, or an original does (a keys reader would trust a recreated file's
    keys, or start again from a full for every commit), if the mark does not carry the recreate's time in UTC, or if the
    keys read takes it from anything but the metadata (it reads it with the key columns alone)."""
    world = _world()
    world.db.insert(_RESULTS, [_row("VA", 1, 11)])
    original = _save(_volume, _RESULTS, "marked", [_row("VA", 1, 11)])
    assert not delta_files.read_delta_key_rows(_volume / original, state_column=None).recreated
    assert _RECREATED not in _schema_metadata(_volume / original)
    epoch = world.log.commit(_RESULTS, [("VA", 1)], original)
    (_volume / original).unlink()
    before = datetime.now(UTC)
    assert await world.recreator.recreate(_RESULTS, original, epoch) == "recreated"
    after = datetime.now(UTC)
    at = datetime.fromisoformat(_schema_metadata(_volume / original)[_RECREATED].decode())
    assert at.utcoffset() == timedelta(0) and before <= at <= after
    assert delta_files.read_delta_key_rows(_volume / original, state_column=None).recreated
    assert delta_files.read_delta_key_rows(_volume / original, state_column="state").recreated


async def test_the_recreate_mark_is_inside_the_checksum_and_every_reader_reads_a_marked_file_as_before(
    _volume: Path,
) -> None:
    """Flips if the mark sits outside the checksummed bytes (a flip in it would read as an original), if a marked file
    fails the trailer check, or if any existing reader (the full read the copy applies, the keys read the writer and
    the registry use, the volume read the fold uses) reads a marked file other than as the same file unmarked."""
    delta = TableDelta(name=_RESULTS, types=_TYPES, key=_KEY)
    delta.rows([_row("VA", 1, 11), _row("VA", 2, 12)], list(_NAMES))
    delta.deletes([("VA", 9)])
    plain = write_delta_file(_volume, delta, "plain")
    marked = write_delta_file(_volume, delta, "recreated", recreated_at=datetime(2026, 12, 2, 3, 54, tzinfo=UTC))
    assert _schema_metadata(_volume / marked)[_RECREATED] == b"2026-12-02T03:54:00+00:00"
    full_plain, full_marked = (
        delta_files.read_delta_table(_volume / plain),
        delta_files.read_delta_table(_volume / marked),
    )
    assert full_marked.rows.equals(full_plain.rows) and full_marked.deleted.equals(full_plain.deleted)
    assert full_marked.written.equals(full_plain.written) and full_marked.sets == full_plain.sets
    assert (full_marked.prefixes, full_marked.confirmed) == (full_plain.prefixes, full_plain.confirmed)
    keys_plain, keys_marked = (
        delta_files.read_delta_file_keys(_volume / plain),
        delta_files.read_delta_file_keys(_volume / marked),
    )
    assert keys_marked.keys.equals(keys_plain.keys) and keys_marked.confirmed == keys_plain.confirmed
    volume_plain, volume_marked = (
        delta_files.read_volume_file(_volume / plain),
        delta_files.read_volume_file(_volume / marked),
    )
    assert volume_marked.replace_schema_metadata(None).equals(volume_plain.replace_schema_metadata(None))
    assert read_delta_file(_volume / marked).changes == read_delta_file(_volume / plain).changes

    # the mark's own bytes are under the checksum: flipped, the file is refused, never read as an original
    path = _volume / marked
    body = bytearray(await asyncio.to_thread(path.read_bytes))
    at = body.index(b"2026-12-02T03:54")
    body[at] ^= 0x01
    path.write_bytes(bytes(body))
    with pytest.raises(DeltaFileUnreadableError, match="checksum"):
        delta_files.read_delta_key_rows(path, state_column="state")
    with pytest.raises(ValueError, match="zone"):
        write_delta_file(_volume, delta, "naive", recreated_at=datetime(2026, 12, 2, 3, 54))  # noqa: DTZ001


async def test_an_epoch_whose_record_the_log_lost_sends_the_table_to_the_recovery_and_the_copy_reads_no_l3(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy reads from L3 the keys of an epoch whose record the log no longer holds (the old
    ``record_missing`` fallback, every copy at once), or if the writer, asked for it, fails rather than handing the
    table to decision 28's recovery: no record names the file or the keys, so only the recovery's full can bring the
    change; the copy waits for it, reading nothing."""
    world = _world()
    await _warmed(world)
    world.db.insert(_RESULTS, [_row("VA", 1, 11)])
    name = _save(_volume, _RESULTS, "kept", [_row("VA", 1, 11)])
    epoch = world.log.commit(_RESULTS, [("VA", 1)], name)
    world.lock.commit("state:VA")
    # the registry hears the key at the epoch from its record; the log loses the record before the copy's pass reads it
    record = world.log.records[(_RESULTS, epoch)]
    real_change = world.log.change
    asked: list[str] = []

    async def lost_after_heard(table_name: str, token: str) -> EpochChange | None:
        if token == epoch:
            asked.append(token)
            if len(asked) > 1:
                return None
        return await real_change(table_name, token)

    monkeypatch.setattr(world.log, "change", lost_after_heard)

    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: bool(world.recovery.handed)), timeout=5)

    assert record.delta_file == name
    assert world.recovery.handed == [(_RESULTS, epoch, f"{_RESULTS}/no record of epoch {epoch}")]
    assert (world.copy_l3.statements, world.writer_l3.statements) == (0, 0)
    assert "record_missing" in world.follower.status().waiting_for_file[_RESULTS]
    world.follower.stop()


async def test_a_commit_too_big_to_list_whose_file_is_lost_goes_to_the_recovery_and_the_copy_reads_neither_l3_nor_notes(
    _volume: Path,
) -> None:
    """Flips if a keys-unknown commit's lost file is "recreated" (its keys were only in the file: nothing to read them
    by), if the copy names its keys from the change notes or reads L3, or if the table is not handed to decision 28's
    recovery once."""
    world = _world()
    await _warmed(world)
    name = f"{_RESULTS}/big.arrow"
    epoch = world.log.too_large(_RESULTS, name)
    world.lock.commit("state:VA")

    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: bool(world.recovery.handed)), timeout=5)

    assert world.recovery.handed == [(_RESULTS, epoch, name)]
    assert not (_volume / name).exists()
    assert (world.copy_l3.statements, world.writer_l3.statements, world.notes.asked) == (0, 0, 0)
    assert name in world.follower.status().waiting_for_file[_RESULTS]
    assert "recovering" in world.follower.status().waiting_for_file[_RESULTS]
    world.follower.stop()


# --- a failed load's unconfirmed file lost before the writer confirms it (ruling of 2026-12-05) ------------------------


class _RowsL3(_L3):
    """the writer's L3, counting beside its statements the rows they answered, and keeping each statement and its parameters."""

    def __init__(self, db: _Db) -> None:
        super().__init__(db)
        self.rows = 0
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        answered = await super().fetch(sql, *params)
        if not sql.startswith("SELECT version()"):
            self.rows += len(answered)
            self.sent.append((sql, params))
        return answered


class _ConfirmedFolds:
    """the writer's fold as the recreator tells it each confirmed file (``DeltaFolds.confirmed``)."""

    def __init__(self) -> None:
        self.told: list[tuple[str, str, str]] = []

    def confirmed(self, table: str, *, file: str, epoch: str) -> None:
        self.told.append((table, file, epoch))


def _whole_reloads(table: str) -> float:
    """every ``collection_whole_reloads_total`` of ``table``, whatever its why."""
    return sum(
        sample.value
        for metric in REGISTRY.collect()
        for sample in metric.samples
        if sample.name == "collection_whole_reloads_total" and sample.labels.get("table") == table
    )


def _bulk(db: _Db, table: str, state: str, count: int, first: int = 0) -> None:
    """``count`` rows of ``state`` put into L3 in one statement over Arrow arrays: no Python row a key."""
    db.db.register(
        "_bulk_rows",
        pa.table(
            {
                "state": pa.array([state] * count, _TYPES["state"]),
                "geo_id": pa.array(range(first, first + count), _TYPES["geo_id"]),
                "votes": pa.array(range(count), _TYPES["votes"]),
                "note": pa.array(["bulk"] * count, _TYPES["note"]),
                "date_created": pa.array([_BORN] * count, _TYPES["date_created"]),
            }
        ),
    )
    try:
        db.db.execute(
            f"INSERT OR REPLACE INTO {table} ({', '.join(_NAMES)}) SELECT {', '.join(_NAMES)} FROM _bulk_rows"
        )  # noqa: S608
    finally:
        db.db.unregister("_bulk_rows")


def _failed_load(
    world: _World, volume: Path, *, landed: int, lost: str, drops: Sequence[Mapping[str, Any]] = ()
) -> tuple[str, str]:
    """a load request replacing IL that failed part way: its clear and its first ``landed`` rows committed to L3, the
    rest never did; the broker's record names its file unconfirmed on IL. Its file, holding every row the request sent,
    is then ``lost``: ``missing`` from the volume or ``unreadable`` there, or ``kept`` (it reads, as most do). ``drops``:
    the copy-only clears the file names (the load's last request carries them); the record names none, as a failed
    request's never does. Answers the file's name and the epoch."""
    sent = [_row("IL", 100 + i, i, "loaded") for i in range(landed + 3)]
    world.db.delete_state(_RESULTS, "IL")
    world.db.insert(_RESULTS, sent[:landed])
    delta = TableDelta(name=_RESULTS, types=_TYPES, key=_KEY)
    delta.clears([{"state": "IL"}])
    delta.rows(sent, list(_NAMES))
    if drops:
        delta.copy_clears(drops)
    name = write_delta_file(volume, delta, "failed-load")
    if lost == "missing":
        (volume / name).unlink()
    elif lost == "unreadable":
        (volume / name).write_bytes(b"not a delta file")
    epoch = world.log.failed_load(_RESULTS, [{"state": "IL"}], name)
    world.lock.commit("state:IL")
    return name, epoch


@pytest.mark.parametrize("lost", ["missing", "unreadable"])
async def test_a_failed_loads_lost_unconfirmed_file_is_rebuilt_from_its_prefix_alone_never_the_whole_table(
    _volume: Path, lost: str
) -> None:
    """Flips if a failed load request's unconfirmed file, missing or unreadable as the writer goes to confirm it, is
    handed to the whole-table recovery (every state of the table read from L3, then a full every waiting copy reloads)
    rather than rebuilt from the part of the table its record names: read from L3 by that prefix alone (rows read = the
    prefix's rows, never the table's), written under its name marked confirmed with the prefix's clear and the rows L3
    holds under it, the fold told it, answered ``recreated`` and counted so, never ``recovering``."""
    world = _world()
    await _warmed(world)
    for index in range(20):
        await asyncio.to_thread(_bulk, world.db, _RESULTS, f"S{index:02d}", 50)
    name, epoch = _failed_load(world, _volume, landed=4, lost=lost)
    writer_l3, folds = _RowsL3(world.db), _ConfirmedFolds()
    recreator = DeltaRecreator(_tables(), writer_l3, world.log, recovery=world.recovery, folds=folds, page_size=50)
    labels = {"table": _RESULTS}
    recreated = _counted("delta_file_recreations_total", {**labels, "outcome": "recreated"})
    recovering = _counted("delta_file_recreations_total", {**labels, "outcome": "recovering"})

    assert await recreator.recreate(_RESULTS, name, epoch) == "recreated"

    assert world.recovery.handed == [], "the whole-table recovery, and its full, for one load's prefix"
    assert writer_l3.rows == 4, f"read {writer_l3.rows} rows: the prefix holds 4, the table 1,014"
    assert writer_l3.statements == 1 and all("'IL'" in repr(params) for _, params in writer_l3.sent), writer_l3.sent
    keys = delta_files.read_delta_file_keys(_volume / name, table=_RESULTS)
    assert keys.confirmed
    rebuilt = read_delta_file(_volume / name, table=_RESULTS)
    assert rebuilt.prefixes == ({"state": "IL"},), "a copy must drop what L3 no longer holds under the prefix"
    assert sorted((change.row["state"], change.row["geo_id"], change.deleted) for change in rebuilt.changes) == [
        ("IL", 100 + i, False) for i in range(4)
    ]
    assert folds.told == [(_RESULTS, name, epoch)]
    assert _counted("delta_file_recreations_total", {**labels, "outcome": "recreated"}) - recreated == 1
    assert _counted("delta_file_recreations_total", {**labels, "outcome": "recovering"}) == recovering
    # asked again, the file now reads confirmed: nothing read, nothing written
    assert await recreator.recreate(_RESULTS, name, epoch) == "present"
    assert writer_l3.statements == 1


async def test_a_failed_loads_lost_file_of_five_rows_on_a_million_row_table_reads_five_rows(_volume: Path) -> None:
    """Flips if rebuilding a failed load's lost unconfirmed file reads from L3 more than the rows under the load's
    prefix: a load of 5 rows under IL on a table of a million rows reads those 5 rows, by the prefix (the key's leading
    column, ``state = 'IL'``, a range of the primary key), in one statement, and nothing else."""
    world = _world()
    await _warmed(world)
    await asyncio.to_thread(_bulk, world.db, _RESULTS, "VA", 1_000_000, 1_000)
    name, epoch = _failed_load(world, _volume, landed=5, lost="missing")
    writer_l3 = _RowsL3(world.db)
    recreator = DeltaRecreator(_tables(), writer_l3, world.log, recovery=world.recovery, page_size=1_000)

    assert await recreator.recreate(_RESULTS, name, epoch) == "recreated"

    assert (writer_l3.rows, writer_l3.statements) == (5, 1), writer_l3.sent
    assert world.recovery.handed == []


async def test_a_failed_loads_readable_file_that_cleared_a_prefix_is_confirmed_with_its_clear_reading_the_prefix_alone(
    _volume: Path,
) -> None:
    """Flips if confirming a failed load request's readable unconfirmed file drops the prefix the load cleared (every
    copy then keeps the prefix's old rows L3 deleted), or reads from L3 more than the rows under that prefix: a load
    replacing IL that landed 5 of its 8 rows, on a table of a million rows, is confirmed as IL's clear and the 5 rows
    L3 holds under IL, read by the prefix (``state = 'IL'``, a range of the primary key) in one statement, the 3 rows L3
    never took absent, no key read apart."""
    world = _world()
    await _warmed(world)
    await asyncio.to_thread(_bulk, world.db, _RESULTS, "VA", 1_000_000, 1_000)
    name, epoch = _failed_load(world, _volume, landed=5, lost="kept")
    writer_l3, folds = _RowsL3(world.db), _ConfirmedFolds()
    recreator = DeltaRecreator(_tables(), writer_l3, world.log, recovery=world.recovery, folds=folds, page_size=1_000)

    assert await recreator.recreate(_RESULTS, name, epoch) == "recreated"

    assert (writer_l3.rows, writer_l3.statements) == (5, 1), writer_l3.sent
    assert all("'IL'" in repr(params) for _, params in writer_l3.sent), writer_l3.sent
    assert delta_files.read_delta_file_keys(_volume / name, table=_RESULTS).confirmed
    confirmed = read_delta_file(_volume / name, table=_RESULTS)
    assert confirmed.prefixes == ({"state": "IL"},), "a copy must drop what L3 no longer holds under the prefix"
    assert sorted((change.row["state"], change.row["geo_id"], change.deleted) for change in confirmed.changes) == [
        ("IL", 100 + i, False) for i in range(5)
    ]
    assert folds.told == [(_RESULTS, name, epoch)] and world.recovery.handed == []


async def test_a_failed_loads_copy_only_drop_is_not_read_from_l3_nor_confirmed_as_an_ordinary_clear(
    _volume: Path,
) -> None:
    """Flips if confirming a failed load request's readable file takes a copy-only drop it carries (the load's last
    request names its drops in its file) for an ordinary clear: the drop's prefix read from L3 apart (a needless read:
    the file's IL clear already reads every row under it) or written into the confirmed file as a clear. A failed
    request's drops never apply, so the confirm reads IL's 5 rows in one statement and the confirmed file clears IL
    alone, the dropped key's row kept as L3 holds it."""
    world = _world()
    await _warmed(world)
    name, epoch = _failed_load(world, _volume, landed=5, lost="kept", drops=[{"state": "IL", "geo_id": 102}])
    assert len(delta_files.read_delta_file_keys(_volume / name, table=_RESULTS).prefixes) == 2, (
        "the drop is in the file"
    )
    writer_l3 = _RowsL3(world.db)
    recreator = DeltaRecreator(_tables(), writer_l3, world.log, recovery=world.recovery, page_size=1_000)

    assert await recreator.recreate(_RESULTS, name, epoch) == "recreated"

    assert (writer_l3.rows, writer_l3.statements) == (5, 1), writer_l3.sent
    confirmed = read_delta_file(_volume / name, table=_RESULTS)
    assert confirmed.prefixes == ({"state": "IL"},), "a failed request's drop confirmed as a clear"
    assert sorted((change.row["state"], change.row["geo_id"], change.deleted) for change in confirmed.changes) == [
        ("IL", 100 + i, False) for i in range(5)
    ]


@pytest.mark.parametrize("lost", ["missing", "unreadable"])
async def test_a_copy_waiting_on_a_failed_loads_lost_file_ends_equal_to_l3_with_no_whole_reload_or_full(
    _volume: Path, lost: str
) -> None:
    """Flips if a copy waiting on a failed load request's unconfirmed file that is lost (missing or unreadable) is sent
    to wait for a full and reload the table whole (the writer's whole-table recovery), reads L3 itself, or does not end
    equal to L3 once the writer has rebuilt the file from the load's prefix."""
    world = _world()
    await _warmed(world)
    _failed_load(world, _volume, landed=2, lost=lost)
    reloads = _whole_reloads(_RESULTS)

    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        await world.follower.catch_up()
        await asyncio.wait_for(_until(lambda: not world.follower.status().waiting_for_file), timeout=5)
        assert await world.follower.catch_up()

    assert _same(world, _RESULTS) and _same(world, _TALLIES)
    assert ("IL", 100) in [row[:2] for row in _copy(world.backend, _RESULTS)]
    assert ("IL", 0) not in [row[:2] for row in _copy(world.backend, _RESULTS)], "the prefix's clear was not applied"
    assert world.copy_l3.statements == 0
    assert world.recovery.handed == []
    assert not world.follower.status().waiting_for_full
    assert _whole_reloads(_RESULTS) == reloads, "a whole reload"
    world.follower.stop()


async def test_an_unconfirmed_record_naming_no_prefix_is_the_one_left_to_the_whole_table_recovery(
    _volume: Path,
) -> None:
    """Flips if the last resort is lost: a failed load's record naming no prefix (one the record's own check refuses,
    so only an unchecked record) has nothing to rebuild its lost file by, and the table goes to the recovery once."""
    world = _world()
    world.log.counts[_RESULTS] += 1
    epoch = f"{_RESULTS}-inc:{world.log.counts[_RESULTS]}"
    name = f"{_RESULTS}/no-prefix.arrow"
    world.log.records[(_RESULTS, epoch)] = EpochChange.model_construct(
        table=_RESULTS, token=epoch, whole_table=True, delta_file=name, delta_file_unconfirmed=True
    )

    assert await world.recreator.recreate(_RESULTS, name, epoch) == "recovering"

    assert world.recovery.handed == [(_RESULTS, epoch, name)]
    assert world.writer_l3.statements == 0


async def test_a_resets_lost_file_is_never_rebuilt_without_its_clear(_volume: Path) -> None:
    """Flips if the writer, asked for a reset's lost delta file (``reset_table``: the clear, the one empty prefix,
    then the rows written after it), answers ``recreated`` with a file that does not say the clear. A reset's record
    names no prefix and no rows, so a rebuild from the record's prefixes writes a file that says nothing: a reader
    applying it keeps every row from before the reset. Whatever the writer does instead (refuse, recover, or write the
    clear), it never hands back a reset's file without the clear."""
    world = _world()
    delta = TableDelta(name=_RESULTS, types=_TYPES, key=_KEY)
    delta.clears_table()
    delta.rows([_row("VA", 1, 11)], list(_NAMES))
    name = write_delta_file(_volume, delta, "reset")
    world.log.counts[_RESULTS] += 1
    epoch = f"{_RESULTS}-inc:{world.log.counts[_RESULTS]}"
    world.log.records[(_RESULTS, epoch)] = EpochChange(
        table=_RESULTS, token=epoch, whole_table=True, reason="reset", delta_file=name, part=(0, 1)
    )
    (_volume / name).unlink()

    outcome = await world.recreator.recreate(_RESULTS, name, epoch)

    if outcome == "recreated":
        rebuilt = read_delta_file(_volume / name, table=_RESULTS)
        assert {} in [dict(prefix) for prefix in rebuilt.prefixes], f"rebuilt with clears {rebuilt.prefixes}"


def _lost_reset(volume: Path, log: _Log, rows: Sequence[dict[str, Any]], **fields: Any) -> tuple[str, str]:
    """a reset's commit as ``reset_table`` leaves it: its file (the clear, then the rows the transaction wrote after
    it) and its record (whole table, reason reset, naming the file and no rows), the file then lost."""
    delta = TableDelta(name=_RESULTS, types=_TYPES, key=_KEY)
    delta.clears_table()
    delta.rows(list(rows), list(_NAMES))
    name = write_delta_file(volume, delta, "reset")
    log.counts[_RESULTS] += 1
    epoch = f"{_RESULTS}-inc:{log.counts[_RESULTS]}"
    log.records[(_RESULTS, epoch)] = EpochChange(
        table=_RESULTS, token=epoch, whole_table=True, reason="reset", delta_file=name, part=(0, 1), **fields
    )
    (volume / name).unlink()
    return name, epoch


async def test_a_resets_lost_file_is_rebuilt_as_its_clear_and_its_commits_own_rows_read_by_its_bracket(
    _volume: Path,
) -> None:
    """Flips if a reset's lost file is rebuilt without the clear, without a row its own commit wrote after the clear
    (the red test's ``VA,1,11`` among them), or by reading more of the table than the commit's rows: the rows are read
    back by the commit's bracket ``[s_min, s_max]`` (one range no wider than its milliseconds), then by key, never the
    table's other rows. A record built before any reset stamp (the only kind today) is the one rebuilt here, from its
    ``s_min``."""
    db, log, recovery = _Db(), _Log(), _Recovery()
    older = [_row("IL", geo, geo) for geo in range(1, 41)]
    commit = [_row("VA", 1, 11), _row("VA", 2, 12)]
    db.insert(_RESULTS, [*older, *commit])
    stamped = {("VA", 1): _S_MIN + 2, ("VA", 2): _S_MIN + 5}
    stamped |= {("IL", geo): _S_MIN - (3 << 15) for geo in range(1, 41)}
    bracket = _Bracket(stamped)
    writer_l3 = _L3(db)
    recreator = DeltaRecreator(_tables(), writer_l3, log, recovery=recovery, page_size=50, notes=bracket)
    name, epoch = _lost_reset(_volume, log, commit, s_min=_S_MIN, s_max=_S_MAX)
    read_before = _counted("delta_file_recreate_keys_read_total", {"table": _RESULTS})

    assert await recreator.recreate(_RESULTS, name, epoch) == "recreated"

    rebuilt = read_delta_file(_volume / name, table=_RESULTS)
    assert [dict(prefix) for prefix in rebuilt.prefixes] == [{}], "the whole table's clear, alone"
    assert sorted(
        (change.row["state"], change.row["geo_id"], change.row["votes"], change.deleted) for change in rebuilt.changes
    ) == [("VA", 1, 11, False), ("VA", 2, 12, False)]
    assert _counted("delta_file_recreate_keys_read_total", {"table": _RESULTS}) - read_before == 2, (
        "the commit's two rows read by key, none of the table's 40 others"
    )
    [asked] = bracket.asked
    floor, ceiling = epoch_range(asked)
    assert floor <= _S_MIN and _S_MAX <= ceiling and ceiling - floor < 1 << 15, (floor, ceiling)
    assert delta_files.read_delta_key_rows(_volume / name, state_column="state").recreated
    assert recovery.handed == []


async def test_a_resets_lost_file_whose_record_names_no_bracket_is_never_rebuilt_as_the_clear_alone(
    _volume: Path,
) -> None:
    """Flips if a reset's lost file whose record names no bracket (a broker built before ``s_max``) is rebuilt as the
    clear alone: its commit's rows (``VA,1,11``) exist only in the lost file and in L3, so every copy applying a bare
    clear would lose them. A copy's ask hands the table to decision 28's recovery; a reader's named ask is answered
    ``no_bracket`` and starts none; nothing is written either way."""
    db, log, recovery = _Db(), _Log(), _Recovery()
    db.insert(_RESULTS, [_row("VA", 1, 11)])
    writer_l3 = _L3(db)
    bracket = _Bracket({("VA", 1): _S_MIN + 2})
    recreator = DeltaRecreator(_tables(), writer_l3, log, recovery=recovery, page_size=50, notes=bracket)
    name, epoch = _lost_reset(_volume, log, [_row("VA", 1, 11)], s_min=_S_MIN)

    assert await recreator.recreate_named(_RESULTS, name, epoch) == "no_bracket"
    assert recovery.handed == [] and not (_volume / name).exists()
    assert await recreator.recreate(_RESULTS, name, epoch) == "recovering"
    assert recovery.handed == [(_RESULTS, epoch, name)] and not (_volume / name).exists()
    assert writer_l3.statements == 0 and bracket.asked == [], "nothing read from L3 for a bare guess"


async def test_a_rebuilt_reset_file_applied_drops_the_held_rows_and_lands_its_commits_rows(_volume: Path) -> None:
    """Flips if a copy applying a reset's rebuilt file (the Arrow apply, ``HeldDeltaRows``) keeps a row it held from
    before the reset, or lacks a row the reset's own commit wrote: the clear first, then the commit's rows."""
    db, log = _Db(), _Log()
    commit = [_row("VA", 1, 11), _row("VA", 2, 12)]
    db.insert(_RESULTS, commit)
    bracket = _Bracket({("VA", 1): _S_MIN + 2, ("VA", 2): _S_MIN + 5})
    recreator = DeltaRecreator(_tables(), _L3(db), log, recovery=_Recovery(), page_size=50, notes=bracket)
    name, epoch = _lost_reset(_volume, log, commit, s_min=_S_MIN, s_max=_S_MAX)
    assert await recreator.recreate(_RESULTS, name, epoch) == "recreated"

    keys = [("VA", "1"), ("VA", "2"), ("IL", "3")]
    held = delta_files.HeldDeltaRows(_KEY, keys, _TYPES)
    before = [_row("VA", 1, 1, "old"), _row("IL", 3, 3, "old")]
    held.hold(pa.Table.from_pylist(before, schema=pa.schema(list(_TYPES.items()))))
    held.apply(delta_files.read_delta_table(_volume / name, table=_RESULTS), np.arange(len(keys), dtype=np.int64))
    table, _ = held.rows()
    assert sorted((row["state"], row["geo_id"], row["votes"]) for row in table.to_pylist()) == [
        ("VA", 1, 11),
        ("VA", 2, 12),
    ]


async def test_a_recreation_failing_after_every_copy_gave_up_is_retrieved_and_logged(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recreation whose every waiting copy timed out fails with its exception never retrieved (the
    writer's log of a local replay: "Task exception was never retrieved", name='recreate delta file ...'): the
    flight's own callback retrieves it and logs it."""
    world = _world()
    name = _save(_volume, _RESULTS, "lost", [_row("VA", 1, 11)])
    epoch = world.log.commit(_RESULTS, [("VA", 1)], name)
    (_volume / name).unlink()
    release = asyncio.Event()

    async def refused_after_the_copy_left(table_name: str, token: str) -> EpochChange | None:
        del table_name, token
        await release.wait()
        raise GenerationUnavailableError("the change log record by sequence was refused")

    monkeypatch.setattr(world.log, "change", refused_after_the_copy_left)
    loop = asyncio.get_running_loop()
    unretrieved: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: unretrieved.append(context))
    logged: list[str] = []
    monkeypatch.setattr(delta_recreate.log, "warning", lambda message, *args, **kwargs: logged.append(str(message)))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(world.recreator.recreate(_RESULTS, name, epoch), timeout=0.05)
        release.set()
        for _ in range(5):
            await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(None)
    assert not [context for context in unretrieved if "never retrieved" in str(context.get("message"))]
    assert any("recreation failed" in message for message in logged)


async def test_only_the_replica_serving_under_the_lease_answers_and_with_none_the_copy_hears_no_writer(
    _volume: Path,
) -> None:
    """Flips if a replica that does not hold the write lease recreates a file (two writers would race one name), or
    a request with no writer is anything but ``no_writer`` (the copy then asks again)."""
    world = _world()
    name = f"{_RESULTS}/lost.arrow"
    world.db.insert(_RESULTS, [_row("VA", 1, 11)])
    epoch = world.log.commit(_RESULTS, [("VA", 1)], name)
    replica_l3 = _L3(world.db)
    replica = DeltaRecreator(_tables(), replica_l3, world.log, recovery=world.recovery)
    ask = DeltaRecreateRequester(world.bus, _KEY_OF)

    assert await ask(_RESULTS, name, epoch) == "no_writer"

    async with serving_recreates(world.bus, _KEY_OF, world.recreator):
        assert await ask(_RESULTS, name, epoch) == "recreated"

    assert replica_l3.statements == 0, "the replica without the lease never answered"
    assert world.writer_l3.statements == 1
    assert world.bus.registrations == [], "the writer stops serving when it leaves the lease"
    del replica
    assert await ask(_RESULTS, name, epoch) == "no_writer"


# --- no full at all: the copy asks the writer for it (Pace's ruling of 2026-11-24) ---------------------------------


class _Fulls:
    """the writer's fold as the recreator asks it for a table's full (``_MissingFulls``): the full it lacks is
    published from L3's rows at the ask, standing in for the fold's rebuild (the cold start
    ``test_delta_fold.test_a_copys_ask_for_a_full_has_a_started_fold_rebuild_it_with_no_commit_told`` proves); each
    ask recorded."""

    def __init__(self, db: _Db, volume: Path) -> None:
        self.db = db
        self.volume = volume
        self.asked: list[str] = []

    async def full_owed(self, table: str) -> bool:
        self.asked.append(table)
        current = volume_fulls.current_full_manifest(self.volume)
        if current is not None and table in current.tables:
            return False
        schema = pa.schema(list(_TYPES.items()))
        held = {name: self.db.held(name) for name in (_RESULTS, _TALLIES)}

        def published() -> None:
            entries = {}
            for name in (_RESULTS, _TALLIES):
                rows = [dict(zip(_NAMES, row, strict=True)) for row in held[name]]
                parts = tuple(
                    volume_fulls.write_full_part(
                        self.volume,
                        name,
                        f"state:{state}",
                        pa.Table.from_pylist([row for row in rows if row["state"] == state], schema=schema),
                        f"{name}-inc:1",
                    )
                    for state in sorted({row["state"] for row in rows})
                )
                entries[name] = volume_fulls.FullTable(version=f"{name}-inc:1", parts=parts)
            volume_fulls.publish_full_manifest(self.volume, term=1, tables=entries)

        # L3 is read on the loop; the part files and manifest are written in a thread, as the writer's own process
        # writes them, off the loop the stall guard watches
        await asyncio.to_thread(published)
        return True


async def test_a_copy_starting_on_a_volume_with_no_full_asks_the_writer_for_it_and_loads_it_reading_no_l3(
    _volume: Path,
) -> None:
    """Flips if a copy that starts from the delta-files volume and finds no full there waits without asking the
    writer (a writer whose load had nothing new to write never began, so its fold never rebuilt the full and every
    copy waited for ever: local burst replay, 2026-11-24), asks other than through the writer's recreate request, reads
    L3 for it, or does not load the full the writer publishes and end equal to L3."""
    db, log, lock = _Db(), _Log(), _Scopes()
    for table in (_RESULTS, _TALLIES):
        rows = [_row("VA", i, 10 + i) for i in range(3)] + [_row("IL", i, 20 + i) for i in range(2)]
        db.insert(table, rows)
        log.commit(table, [(row["state"], row["geo_id"]) for row in rows], None)
    copy_l3 = _L3(db)
    backend = DuckDBBackend()
    _OPENED.append(backend.reset)
    backend.initialize(_metadata())
    registry = CollectionRegistry()
    for name in (_RESULTS, _TALLIES):
        registry.follow_generation(name)
    bus = _Bus()
    published = PublishedCopy(backend)
    follower = CopyFollower(
        registry,
        _tables(),
        published,
        copy_l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=50,
        stamp_table="scope_epochs",
        recreate=DeltaRecreateRequester(bus, _KEY_OF),
        fulls=volume_fulls.VolumeFulls(_volume, _tables(), poll_seconds=0.01),
        queries=published.queries,
    )
    fulls = _Fulls(db, _volume)
    recreator = DeltaRecreator(_tables(), _L3(db), log, fulls=fulls)
    asked = _counted("copy_follower_full_requests_total", {"table": _RESULTS, "outcome": "recovering"})
    async with serving_recreates(bus, _KEY_OF, recreator):
        await asyncio.wait_for(follower.start(), timeout=5)
        assert await follower.catch_up()

    assert fulls.asked == [_RESULTS], "the copy asked once, for the first table no full holds"
    assert [json.loads(request) for request in bus.requests] == [{"table": _RESULTS, "want": "full"}]
    assert _counted("copy_follower_full_requests_total", {"table": _RESULTS, "outcome": "recovering"}) - asked == 1
    assert copy_l3.statements == 0, "a copy never reads an opted-in table from L3 for a missing full"
    for table in (_RESULTS, _TALLIES):
        assert _copy(backend, table) == [(*row[:-1], _instant(row[-1])) for row in db.held(table)]
    follower.stop()


async def test_the_writer_answers_an_ask_for_a_full_present_or_recovering_and_refuses_one_it_cannot_serve(
    _volume: Path,
) -> None:
    """Flips if the writer answers an ask for a full the current one holds other than ``present``, one it lacks other
    than ``recovering`` (its fold set to rebuild it), or serves an ask for a table it does not fold, or with no fold
    wired, instead of refusing it (the copy hears ``failed`` and asks again)."""
    db, log = _Db(), _Log()
    db.insert(_RESULTS, [_row("VA", 1, 11)])
    db.insert(_TALLIES, [_row("VA", 1, 12)])
    bus = _Bus()
    fulls = _Fulls(db, _volume)
    ask = DeltaRecreateRequester(bus, _KEY_OF)
    async with serving_recreates(bus, _KEY_OF, DeltaRecreator(_tables(), _L3(db), log, fulls=fulls)):
        assert await ask.full(_RESULTS) == "recovering"
        assert await ask.full(_TALLIES) == "present"
        assert await ask.full("elsewhere") == "failed"
    async with serving_recreates(bus, _KEY_OF, DeltaRecreator(_tables(), _L3(db), log)):
        assert await ask.full(_RESULTS) == "failed"
    assert fulls.asked == [_RESULTS, _TALLIES]
    assert await ask.full(_RESULTS) == "no_writer"


class _StatesFulls(_Fulls):
    """the writer's fold as a copy past its held cap asks it (0.96.1): each ask for some states recorded."""

    def __init__(self, db: _Db, volume: Path) -> None:
        super().__init__(db, volume)
        self.folded: list[tuple[str, frozenset[str]]] = []
        self.bars: list[str] = []

    def fold_states(self, table: str, states: frozenset[str], *, at: str = "") -> bool:
        self.folded.append((table, states))
        self.bars.append(at)
        return True

    def confirmed(self, table: str, *, file: str, epoch: str) -> None:
        raise AssertionError("no file is confirmed here")


async def test_an_ask_for_some_states_reaches_the_writers_fold_and_an_older_writer_answers_it_as_a_full(
    _volume: Path,
) -> None:
    """Flips if a copy's ask for some states of a table (past its held cap, 0.96.1) does not reach the writer's fold as
    those states with the copy's bar (0.96.6), is answered other than ``recovering`` once the fold folds them, or breaks a writer whose fold cannot
    (an older writer's reads it as an ask for the table's full and answers as before; the copy asks again). Before it
    the copy had no way to ask, and the full it waited for never came (cobalt prod, 2026-12-01)."""
    db, log = _Db(), _Log()
    db.insert(_RESULTS, [_row("VA", 1, 11)])
    db.insert(_TALLIES, [_row("VA", 1, 12)])
    bus = _Bus()
    fulls = _StatesFulls(db, _volume)
    ask = DeltaRecreateRequester(bus, _KEY_OF)
    async with serving_recreates(bus, _KEY_OF, DeltaRecreator(_tables(), _L3(db), log, fulls=fulls, folds=fulls)):
        assert await ask.full_of_states(_RESULTS, frozenset({"state:VA", "state:IL"}), "inc:9") == "recovering"
    assert fulls.folded == [(_RESULTS, frozenset({"state:VA", "state:IL"}))]
    assert fulls.bars == ["inc:9"], "the copy's bar reaches the fold (0.96.6): a round leaves out an ask a full answers"
    assert json.loads(bus.requests[-1]) == {
        "table": _RESULTS,
        "want": "full",
        "states": ["state:IL", "state:VA"],
        "at": "inc:9",
    }
    older = _Fulls(db, _volume)
    async with serving_recreates(bus, _KEY_OF, DeltaRecreator(_tables(), _L3(db), log, fulls=older)):
        # read as an ask for the table's full: owed once (its fold publishes it), then present; the copy asks again
        assert await ask.full_of_states(_TALLIES, frozenset({"state:VA"}), "inc:9") == "recovering"
        assert await ask.full_of_states(_TALLIES, frozenset({"state:VA"}), "inc:9") == "present"
    assert older.asked == [_TALLIES, _TALLIES]
