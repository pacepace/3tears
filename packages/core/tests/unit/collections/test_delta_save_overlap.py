"""A table's delta file starts saving at its last write (``last=True``), while the transaction's requests run on, and
the COMMIT waits for it; a later write of the table is refused before it is sent; a transaction whose COMMIT does not
land waits for every save it started and removes their files at once (a lost reply keeps them); a table never marked
saves at the end, as before, under the same write id (design-delta-save-overlaps-the-copy.md, option (a))."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from asyncpg.exceptions import UniqueViolationError  # noqa: E402

from threetears.core.collections import caller_transaction  # noqa: E402
from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.delta_files import OWN_DELTA_SAVES, TableDelta  # noqa: E402
from threetears.core.collections.delta_save import save_in_worker  # noqa: E402
from threetears.core.collections.registry import CollectionRegistry  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig  # noqa: E402
from threetears.core.entities.base import BaseEntity  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

from packages.core.tests.durable_support import ConnOnlyPool  # noqa: E402

#: how long a stand-in request waits for a file to appear before it answers without one
_WAIT_S = 5.0


class _Row(BaseEntity):
    """a result row, keyed within its race by its geography."""

    primary_key_field = "geo_id"


def _collection(name: str) -> Any:
    schema = TableSchema(
        name=name,
        primary_key=("office_key", "geo_id"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("geo_id", STRING_TYPE),
            Column("votes", INT_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )
    collection = collection_for_schema(schema, entity_class=_Row)(CollectionRegistry(), DefaultCoreConfig(), None)
    collection.l3_pool = ConnOnlyPool()
    return collection


def _rows(count: int, start: int = 0) -> list[dict[str, Any]]:
    return [{"office_key": "sn_NC1", "geo_id": f"{i:05d}", "votes": i} for i in range(start, start + count)]


def _files(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*.arrow"))


class _Conn:
    """an asyncpg-shaped connection. With ``wait_for_file``, each statement stays in flight until a delta file is on
    the volume (or :data:`_WAIT_S` passes), and notes the files it saw: the overlap made observable. At its COMMIT it
    notes the files on the volume, then lands, or raises as the database refusing it (``refused``) or as a reply that
    never came back (``lost``)."""

    def __init__(self, root: Path, *, wait_for_file: bool = False, refused: bool = False, lost: bool = False) -> None:
        self.root = root
        self.wait_for_file = wait_for_file
        self.refused = refused
        self.lost = lost
        self.executed: list[str] = []
        self.seen_in_flight: list[list[str]] = []
        self.files_at_commit: list[str] | None = None
        self.committed = False

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        yield
        self.files_at_commit = _files(self.root)
        if self.refused:
            raise UniqueViolationError("duplicate key value violates unique constraint")
        if self.lost:
            raise ConnectionError("the commit's reply never came back")
        self.committed = True

    def transaction(self, **options: Any) -> Any:
        return self._transaction()

    async def execute(self, sql: str, *params: Any) -> str:
        self.executed.append(sql)
        if self.wait_for_file:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _WAIT_S
            while not _files(self.root) and loop.time() < deadline:
                await asyncio.sleep(0.005)
            self.seen_in_flight.append(_files(self.root))
        return "INSERT 0 1"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


class _Saves:
    """the transaction's saves, each held ``delay`` seconds before it runs (so it is still running when the body ends),
    with every file each made: the real save underneath."""

    def __init__(self, real: Callable[..., Awaitable[dict[str, str]]], delay: float) -> None:
        self.real = real
        self.delay = delay
        self.started = asyncio.Event()
        self.made: list[str] = []

    async def __call__(self, root: Path, deltas: Mapping[str, TableDelta], write_id: str) -> dict[str, str]:
        self.started.set()
        await asyncio.sleep(self.delay)
        saved = await self.real(root, deltas, write_id)
        self.made.extend(saved.values())
        return saved


@pytest.fixture
def saves(monkeypatch: pytest.MonkeyPatch) -> _Saves:
    held = _Saves(save_in_worker, 0.05)
    monkeypatch.setattr(caller_transaction, "save_in_worker", held)
    return held


async def test_a_table_s_last_write_starts_its_file_while_its_request_is_in_flight(root: Path) -> None:
    """Flips if a table's file waits for the transaction's end: marked done (``last=True``), it starts saving once the
    write has enrolled and recorded its keys, so it is on the volume while that write's own request is still in flight
    (the request waits for it), and the commit names it."""
    results, conn = _collection("results"), _Conn(root, wait_for_file=True)
    async with CallerTransaction(conn) as transaction:
        await results.save_rows(_rows(3), conn=conn, last=True)
    name = transaction.delta_files["results"]
    assert conn.seen_in_flight == [[name]], "the file was saved while the write's request was in flight"
    assert conn.committed and conn.files_at_commit == [name]


@pytest.mark.parametrize("after", ["save_rows", "save_arrow", "delete_rows", "enroll", "record_rows"])
async def test_a_write_of_a_table_after_its_last_is_refused_before_it_is_sent(root: Path, after: str) -> None:
    """Flips if anything of a table is taken after its last write (``last=True``): its file may already be saving, so
    a further write, enrolment or record of it raises before any request is sent, and the transaction rolls back
    with nothing left on the volume."""
    results, conn = _collection("results"), _Conn(root)
    with pytest.raises(ValueError, match="after its last one"):
        async with CallerTransaction(conn) as transaction:
            await results.save_rows(_rows(2), conn=conn, last=True)
            sent = len(conn.executed)
            try:
                if after == "save_rows":
                    await results.save_rows(_rows(1, start=5), conn=conn)
                elif after == "save_arrow":
                    await results.save_arrow(pa.Table.from_pylist(_rows(1, start=5)), conn=conn)
                elif after == "delete_rows":
                    await results.delete_rows([("sn_NC1", "00000")], conn=conn)
                elif after == "enroll":
                    transaction.enroll(results, ("sn_NC1", "00007"))
                else:
                    transaction.record_rows(results, _rows(1, start=7), ["votes"])
            finally:
                assert len(conn.executed) == sent, "nothing of the refused write was sent"
    assert not conn.committed
    assert _files(root) == []


async def test_the_commit_is_sent_only_once_every_started_save_finished(root: Path, saves: _Saves) -> None:
    """Flips if the COMMIT goes out while a save started at a done mark is still running: both tables' saves are held
    past the body's end, and both files are on the volume when the COMMIT is sent."""
    results, totals, conn = _collection("results"), _collection("totals"), _Conn(root)
    async with CallerTransaction(conn) as transaction:
        await results.save_rows(_rows(3), conn=conn, last=True)
        await totals.save_rows(_rows(1), conn=conn, last=True)
    assert conn.committed
    assert conn.files_at_commit == sorted(transaction.delta_files.values()) == sorted(saves.made)
    assert len(saves.made) == 2


class _Raised(Exception):
    """the body's own failure."""


@pytest.mark.parametrize("end", ["body_raised", "cancelled", "commit_refused", "reply_lost"])
async def test_a_commit_that_does_not_land_waits_for_its_saves_and_removes_their_files(
    root: Path, saves: _Saves, end: str
) -> None:
    """Flips if a save started at a done mark outlives a transaction whose COMMIT did not land, or leaves its file:
    when the body raises, is cancelled, or the database refuses the COMMIT, every started save is waited for
    (shielded), its file noted not landed and removed at once, nothing left in flight. A COMMIT whose reply was lost
    may have landed: its file is kept, an orphan for the sweep, as before."""
    results = _collection("results")
    conn = _Conn(root, refused=end == "commit_refused", lost=end == "reply_lost")

    async def body() -> None:
        async with CallerTransaction(conn):
            await results.save_rows(_rows(3), conn=conn, last=True)
            await asyncio.wait_for(saves.started.wait(), _WAIT_S)
            if end == "body_raised":
                raise _Raised
            if end == "cancelled":
                await asyncio.Event().wait()

    task = asyncio.get_running_loop().create_task(body())
    if end == "cancelled":
        await asyncio.wait_for(saves.started.wait(), _WAIT_S)
        await asyncio.sleep(0)
        task.cancel()
    raised = {
        "body_raised": _Raised,
        "cancelled": asyncio.CancelledError,
        "commit_refused": UniqueViolationError,
        "reply_lost": ConnectionError,
    }[end]
    with pytest.raises(raised):
        await task
    [made] = saves.made
    assert made not in OWN_DELTA_SAVES.in_flight
    assert not conn.committed
    if end == "reply_lost":
        assert _files(root) == [made] and made in OWN_DELTA_SAVES.orphans
        OWN_DELTA_SAVES.swept([made])
    else:
        assert _files(root) == [], "the file of a commit that did not land is removed at once"
        assert made not in OWN_DELTA_SAVES.orphans
    if end == "commit_refused":
        assert conn.files_at_commit == [made], "the save finished before the COMMIT was sent"


async def test_a_table_never_marked_done_saves_at_the_end_under_the_same_write_id(root: Path, saves: _Saves) -> None:
    """Flips if a table never marked done stops saving at the transaction's end, or a transaction's files take two
    write ids: the marked table's file starts at its mark, the other's at the end, both named by the one write id and
    both on the volume at the COMMIT."""
    results, totals, conn = _collection("results"), _collection("totals"), _Conn(root)
    async with CallerTransaction(conn) as transaction:
        await results.save_rows(_rows(3), conn=conn, last=True)
        await asyncio.wait_for(saves.started.wait(), _WAIT_S)
        await totals.save_rows(_rows(2), conn=conn)
    files = transaction.delta_files
    assert set(files) == {"results", "totals"}
    assert Path(files["results"]).stem == Path(files["totals"]).stem, "one write id for the transaction's files"
    assert conn.files_at_commit == sorted(files.values())
    assert len(saves.made) == 2, "two saves: the marked table's at its mark, the other's at the end"
