"""Whether a delta file a real 3tears writer saves counts as whole for the copy's columns (``DeltaTable.whole_rows``).

Why (reports design-delta-save-overlaps-the-copy.md, "Order 3 stopped at design", Finding 1, 2026-12-05): read from
the code and never run, the claim is that no file a real writer saves passes ``whole_rows`` for a copy's columns. The
writers record each row's write set from ``TableSchema.mutable_columns()`` (``upsert_set_columns``,
``bulk_update_columns``), which leaves out the key columns, immutable columns (``date_created``, the gone flag) and,
on a versioned table, ``epoch``; a COPY load records an empty set. ``read_delta_table`` reads the sets as the file
lists them and adds nothing back. If the claim is right, the as-is route (``copy_key_work.as_is_routed_of``) has never
fired on files 3tears writers produce.

The intent this pins: each of a plain upsert of new keys (one row at a time, and through a per-row store), a bulk
store's upsert, a versioned append through the Arrow door, and a load written by COPY replaces each key's row whole,
so its file is whole for the copy's columns, with or without ``epoch``. An update that sets only some columns is
never whole.

The world is ``test_delta_file_stamps``' (``test_save_arrow``'s recording hub, no database): the real collection,
the real ``SqlL3Backend`` and the real ``CallerTransaction`` save the file, and it is read back with the copy's reader.
No worker job runs here (``read_delta_table`` and ``whole_rows`` are called directly), so none goes through
``as_the_pool``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core.backends.protocol import DurableStore, LoadFile  # noqa: E402
from threetears.core.backends.sql import SqlL3Backend  # noqa: E402
from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.complete_copy import rail_arrow_types  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import DeltaTable, LoadDelta, read_delta_table  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, GONE_COLUMN, row_versions  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

from packages.core.tests.unit.collections.test_save_arrow import _collection, _Hub  # noqa: E402

#: a versioned table that opts in to delta files, as every reports delta-file table is: two mutable columns (so a
#: write can set some of them), and an immutable ``date_created``. ``epoch`` and the gone flag are added by
#: ``row_versions``, both immutable
_SCHEMA = TableSchema(
    name="whole_results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("note", STRING_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True, nullable=True),
        Column("date_updated", DATETIMETZ_TYPE, nullable=True),
    ],
    row_epoch=row_versions("office_key"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)

_AT = datetime(2026, 11, 4, 4, 41, 7, tzinfo=UTC)

#: two new keys, each written once, every column but the stamps named
_ROWS = [
    {"office_key": "sn_NC1", "geo_id": "00001", "votes": 1, "note": "a"},
    {"office_key": "sn_NC1", "geo_id": "00002", "votes": 2, "note": "b"},
]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


class _RowAtATime(DurableStore):
    """the real SQL store with its bulk and copy doors closed: what a store that saves one row at a time is to
    ``save_rows`` (not a ``BulkDurableStore``, not a ``CopyingStore``), so each row's write set is its own
    ``upsert_set_columns``. Every call it keeps goes to the real store, on the caller's connection."""

    def __init__(self, inner: SqlL3Backend) -> None:
        self.inner = inner

    async def fetch_one(self, table: str, pk: Mapping[str, Any], *, conn: Any = None) -> dict[str, Any] | None:
        return await self.inner.fetch_one(table, pk, conn=conn)

    async def upsert(self, table: str, row: Mapping[str, Any], **kwargs: Any) -> int:
        return await self.inner.upsert(table, row, **kwargs)

    async def delete(self, table: str, pk: Mapping[str, Any], *, conn: Any = None) -> None:
        await self.inner.delete(table, pk, conn=conn)

    async def scan(self, table: str, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return await self.inner.scan(table, filters)


async def _in_transaction(
    root: Path, step: Callable[[Any, Any], Awaitable[None]], *, per_row_store: bool = False
) -> DeltaTable:
    """run ``step(collection, conn)`` on a caller's transaction that took write 17's turn, through the real SQL store
    (or it a row at a time), and read the table's saved delta file back as the copy reads it."""
    hub = _Hub(write_arrow=True)
    collection = _collection(_SCHEMA)
    proxy = hub.proxy()
    store = SqlL3Backend(proxy)
    store.register_schema(_SCHEMA.name, _SCHEMA)
    collection.l3_pool = _RowAtATime(store) if per_row_store else store
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(17)
        await step(collection, conn)
    return read_delta_table(root / transaction.delta_files[_SCHEMA.name], table=_SCHEMA.name)


async def _upsert_one_row_at_a_time(root: Path) -> DeltaTable:
    """case 1a: each new key's row written alone (``save_to_store``, the single-row upsert: ``_record_one`` ->
    ``upsert_set_columns``), every column named."""

    async def step(collection: Any, conn: Any) -> None:
        for row in _ROWS:
            await collection.save_to_store({**row, "date_created": _AT, "date_updated": _AT}, conn=conn)

    return await _in_transaction(root, step)


async def _upsert_through_a_per_row_store(root: Path) -> DeltaTable:
    """case 1b: ``save_rows`` through a store that saves one row at a time (``_bulk_written``: each row's own
    ``upsert_set_columns``)."""

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_rows([dict(row) for row in _ROWS], conn=conn)

    return await _in_transaction(root, step, per_row_store=True)


async def _upsert_through_a_bulk_store(root: Path) -> DeltaTable:
    """case 2: ``save_rows`` through the real SQL store, a ``BulkDurableStore`` (``_bulk_written``: one
    ``bulk_update_columns`` list for every row; the versioned table's rows go as a COPY append)."""

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_rows([dict(row) for row in _ROWS], conn=conn)

    return await _in_transaction(root, step)


async def _versioned_append(root: Path) -> DeltaTable:
    """case 3: ``save_arrow`` through the Arrow door: the versioned table's plan is ``"append"``, and its file records
    ``bulk_update_columns`` (``schema_backed.save_arrow``, ``plan.kind == "append"``)."""
    rows = pa.table(
        {
            "office_key": [row["office_key"] for row in _ROWS],
            "geo_id": [row["geo_id"] for row in _ROWS],
            "votes": pa.array([row["votes"] for row in _ROWS], pa.int64()),
            "note": [row["note"] for row in _ROWS],
        }
    )

    async def step(collection: Any, conn: Any) -> None:
        assert await collection.save_arrow(rows, conn=conn) == rows.num_rows

    return await _in_transaction(root, step)


async def _load_by_copy(root: Path) -> DeltaTable:
    """case 4: ``load_files`` (COPY, insert-only) with its delta (``_save_load_delta``: a ``"load"`` segment, whose
    write set is empty). One file of one row: the test bus answers every load request one row loaded."""
    hub = _Hub(write_arrow=True)
    collection = _collection(_SCHEMA)
    collection.l3_pool = hub.proxy()
    given = pa.table(
        {"office_key": ["sn_NC1"], "geo_id": ["00001"], "votes": pa.array([1], pa.int64()), "note": ["a"]}
    )
    handed: list[dict[str, str]] = []
    await collection.load_files(
        [LoadFile(url="https://bucket/va.parquet", rows=1)],
        columns=["office_key", "geo_id", "votes", "note"],
        delta=LoadDelta(rows=[given]),
        on_commit=lambda files, _generations: handed.append(dict(files)),
        write_version=17,
    )
    [files] = handed
    return read_delta_table(root / files[_SCHEMA.name], table=_SCHEMA.name)


async def _update_of_some_columns(root: Path) -> DeltaTable:
    """case 5: a single-row write naming only ``votes`` of the mutable columns: its set is ``{"votes"}``."""

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_to_store({"office_key": "sn_NC1", "geo_id": "00001", "votes": 5}, conn=conn)

    return await _in_transaction(root, step)


#: each case: how it saves, and whether its file is meant to be whole for the copy's columns
_CASES: dict[str, tuple[Callable[[Path], Awaitable[DeltaTable]], bool]] = {
    "upsert one row at a time": (_upsert_one_row_at_a_time, True),
    "upsert through a per-row store": (_upsert_through_a_per_row_store, True),
    "upsert through a bulk store": (_upsert_through_a_bulk_store, True),
    "versioned append": (_versioned_append, True),
    "load by copy": (_load_by_copy, True),
    "update of some columns": (_update_of_some_columns, False),
}

#: the copies a follower may be given of the table (``FollowedTable.of``): every column, every one but the gone flag,
#: and every one but the gone flag and ``epoch``
_COPIES: dict[str, Sequence[str] | None] = {
    "every column": None,
    "no gone flag": [column.name for column in _SCHEMA.columns if column.name != GONE_COLUMN],
    "no gone flag, no epoch": [
        column.name for column in _SCHEMA.columns if column.name not in (GONE_COLUMN, EPOCH_COLUMN)
    ],
}


def _copy_columns(copy: str) -> tuple[str, ...]:
    """the copy's columns of the table exactly as the follower hands them to the as-is job
    (``tuple(self._reads[table.name].types)``: ``rail_arrow_types(table.columns)``)."""
    return tuple(rail_arrow_types(FollowedTable.of(_SCHEMA, columns=_COPIES[copy]).columns))


def _missing(delta: DeltaTable, columns: Sequence[str]) -> set[str]:
    """the copy's columns some row's recorded write set leaves out (the sets the file's rows use)."""
    missing: set[str] = set()
    for at in pc.unique(delta.written).to_pylist():  # one a write set (a handful), never one a row
        missing |= set(columns) - delta.sets[int(at)]
    return missing


@pytest.mark.parametrize("copy", list(_COPIES))
@pytest.mark.parametrize("case", list(_CASES))
async def test_a_real_writer_s_file_is_whole_for_the_copy_s_columns_exactly_where_its_write_replaces_the_row(
    root: Path, case: str, copy: str
) -> None:
    """Flips if a file a real writer saves is not whole (``whole_rows``) for the copy's columns where its write
    replaces each key's row (cases 1-4), or is whole where it sets only some columns (case 5).

    A failure on cases 1-4 means Finding 1 holds: the recorded write sets leave out key, immutable or epoch columns
    (or, for a load, every column), so the as-is route never takes a file 3tears writers produce and every such file
    goes through the merge. The asserts before ``whole_rows`` pin that the file is otherwise eligible (in key order,
    each key once, no delete marker, every copy column in the file), so a failure there is the write sets alone."""
    save, whole = _CASES[case]
    delta = await save(root)
    columns = _copy_columns(copy)
    assert delta.rows.num_rows
    assert delta.ordered
    assert not pc.any(delta.deleted).as_py()
    assert not delta.copy_only_rows
    assert set(columns) <= set(delta.rows.column_names)
    assert delta.whole_rows(columns) is whole


@pytest.mark.parametrize("copy", list(_COPIES))
@pytest.mark.parametrize("case", [case for case, (_, whole) in _CASES.items() if whole])
async def test_a_whole_write_s_recorded_sets_name_every_one_of_the_copy_s_columns(
    root: Path, case: str, copy: str
) -> None:
    """Flips if a write that replaces each key's row records a write set leaving out any of the copy's columns; the
    failure names exactly the columns left out (expected none). By reading: a per-row or bulk upsert and an append
    leave out the key columns, ``date_created``, ``epoch`` and the gone flag; a load leaves out every column."""
    save, _ = _CASES[case]
    delta = await save(root)
    assert _missing(delta, _copy_columns(copy)) == set()


@pytest.mark.parametrize("copy", list(_COPIES))
async def test_an_update_of_some_columns_records_the_others_as_unwritten(root: Path, copy: str) -> None:
    """Flips if a write naming only ``votes`` records ``note`` or ``date_updated`` as written: a copy would take the
    file's nulls over the held values the write left alone."""
    delta = await _update_of_some_columns(root)
    assert {"note", "date_updated"} <= _missing(delta, _copy_columns(copy))
