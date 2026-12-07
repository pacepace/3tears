"""Whether a delta file a real 3tears writer saves is true to L3 and counts as whole for the copy's columns
(``DeltaTable.whole_rows``).

Why (reports design-delta-save-overlaps-the-copy.md, "Order 3 stopped at design", Finding 1, and "Diagnosis: on a
versioned table a write's file can say less than L3 stored", 2026-12-05): every write of a versioned table is a plain
``INSERT`` of the key's whole new version, yet its file recorded the upsert's ``SET`` list (``mutable_columns()``:
no key column, no ``date_created``, no ``epoch``, no gone flag, and for a single row only the columns it named; a
COPY load none). A copy applying the file over a held version kept the held values of every column outside the set
while L3's newest version held NULL, the fixed default or the new ``date_created``; and no file a real writer saved
counted as whole, so the as-is route (``copy_key_work.as_is_routed_of``) never took one. The owner's ruling: on a
versioned table a write's file records every column as written (``schema_sql.versioned_write_set``). A table that
keeps no versions is unchanged: its upsert merges, and its file records the columns the statement sets.

What this pins:

- every write of a versioned table (a single row, ``save_rows`` a row at a time and in bulk, an Arrow append, a COPY
  load, and a single row naming only some columns) saves a file whole for the copy's columns, with or without
  ``epoch`` and the gone flag;
- an unversioned table's single row records the columns it named alone;
- after a partial write of a versioned table, through each of ``save_to_store``, ``save_rows`` a row at a time,
  ``save_rows`` in bulk and ``save_arrow``, leaving out a nullable column, a fixed ``server_default`` column or
  ``date_created``, the copy's row after applying the file over the key's held earlier version (the real merge,
  ``HeldDeltaRows``) equals the row L3 holds as the key's newest: the one version the write appended, read off what
  the fake hub was sent.

The world is ``test_delta_file_stamps``' (``test_save_arrow``'s recording hub, no database): the real collection,
the real ``SqlL3Backend`` and the real ``CallerTransaction`` save the file, and it is read back with the copy's reader.
No worker job runs here (``read_delta_table``, ``whole_rows`` and ``HeldDeltaRows.apply`` are called directly), so
none goes through ``as_the_pool``.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

import numpy as np  # noqa: E402

from threetears.core.backends.protocol import DurableStore, LoadFile  # noqa: E402
from threetears.core.backends.sql import SqlL3Backend  # noqa: E402
from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.complete_copy import rail_arrow_types  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaTable,
    HeldDeltaRows,
    LoadDelta,
    read_delta_table,
)
from threetears.core.collections.schema_backed import (  # noqa: E402
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, GONE_COLUMN, row_versions  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

from packages.core.tests.arrow_door_support import RecordingHub, collection_of  # noqa: E402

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

#: :data:`_SCHEMA` keeping no versions: an upsert that merges, whose file records the columns its statement sets
_UNVERSIONED = TableSchema(
    name="whole_results_unversioned",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("note", STRING_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True, nullable=True),
        Column("date_updated", DATETIMETZ_TYPE, nullable=True),
    ],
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
    ``save_rows`` (not a ``BulkDurableStore``, not a ``CopyingStore``), so each row goes as its own statement. Every
    call it keeps goes to the real store, on the caller's connection."""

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
    root: Path,
    step: Callable[[Any, Any], Awaitable[None]],
    *,
    schema: TableSchema = _SCHEMA,
    per_row_store: bool = False,
    hub: RecordingHub | None = None,
) -> DeltaTable:
    """run ``step(collection, conn)`` on a caller's transaction that took write 17's turn, through the real SQL store
    (or it a row at a time), and read the table's saved delta file back as the copy reads it."""
    hub = hub or RecordingHub(write_arrow=True)
    collection = collection_of(schema)
    proxy = hub.proxy()
    store = SqlL3Backend(proxy)
    store.register_schema(schema.name, schema)
    collection.l3_pool = _RowAtATime(store) if per_row_store else store
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(17)
        await step(collection, conn)
    return read_delta_table(root / transaction.delta_files[schema.name], table=schema.name)


def _enrolled(collection: Any, conn: Any, row: Mapping[str, Any]) -> None:
    """enroll the key a ``save_to_store`` wrote on the caller's transaction, as its callers do (``save_entity``):
    the store write records the row for the file and enrolls nothing, and a transaction refuses a file whose rows no
    write enrolled (``test_delta_files``' single-row writes enroll so too)."""
    transaction = CallerTransaction.enclosing(conn)
    assert transaction is not None
    transaction.enroll(collection, (row["office_key"], row["geo_id"]))


async def _upsert_one_row_at_a_time(root: Path) -> DeltaTable:
    """case 1a: each new key's row written alone (``save_to_store``, the single-row write: ``_record_one``), every
    column named."""

    async def step(collection: Any, conn: Any) -> None:
        for row in _ROWS:
            await collection.save_to_store({**row, "date_created": _AT, "date_updated": _AT}, conn=conn)
            _enrolled(collection, conn, row)

    return await _in_transaction(root, step)


async def _upsert_through_a_per_row_store(root: Path) -> DeltaTable:
    """case 1b: ``save_rows`` through a store that saves one row at a time (``_bulk_written``)."""

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_rows([dict(row) for row in _ROWS], conn=conn)

    return await _in_transaction(root, step, per_row_store=True)


async def _upsert_through_a_bulk_store(root: Path) -> DeltaTable:
    """case 2: ``save_rows`` through the real SQL store, a ``BulkDurableStore`` (``_bulk_written``; the versioned
    table's rows go as a COPY append)."""

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_rows([dict(row) for row in _ROWS], conn=conn)

    return await _in_transaction(root, step)


async def _versioned_append(root: Path) -> DeltaTable:
    """case 3: ``save_arrow`` through the Arrow door: the versioned table's plan is ``"append"``."""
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
    """case 4: ``load_files`` (COPY, insert-only) with its delta (``_save_load_delta``: a ``"load"`` segment). One file
    of one row: the test bus answers every load request one row loaded."""
    hub = RecordingHub(write_arrow=True)
    collection = collection_of(_SCHEMA)
    collection.l3_pool = hub.proxy()
    given = pa.table({"office_key": ["sn_NC1"], "geo_id": ["00001"], "votes": pa.array([1], pa.int64()), "note": ["a"]})
    handed: list[dict[str, str]] = []
    await collection.load_files(
        [LoadFile(url="https://bucket/va.parquet", rows=1)],
        columns=["office_key", "geo_id", "votes", "note"],
        delta=LoadDelta(rows=[given]),
        prefixes=[{"office_key": "sn_NC1"}],
        on_commit=lambda files, _generations: handed.append(dict(files)),
        write_version=17,
    )
    [files] = handed
    return read_delta_table(root / files[_SCHEMA.name], table=_SCHEMA.name)


#: a single-row write naming only ``votes`` of the mutable columns
_SOME_COLUMNS = {"office_key": "sn_NC1", "geo_id": "00001", "votes": 5}


async def _update_of_some_columns(root: Path, schema: TableSchema = _SCHEMA) -> DeltaTable:
    """case 5: a single-row write naming only ``votes`` of the mutable columns. On a versioned table it appends a
    whole new version (``note`` and the stamps NULL), so its set is every column; on one keeping no versions its upsert
    sets ``votes`` alone."""

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_to_store(dict(_SOME_COLUMNS), conn=conn)
        _enrolled(collection, conn, _SOME_COLUMNS)

    return await _in_transaction(root, step, schema=schema)


#: each case: how it saves, and whether its file is meant to be whole for the copy's columns. Case 5 was False until
#: the ruling of 2026-12-05: a partial write of a versioned table is a whole new version in L3, and its file says so
_CASES: dict[str, tuple[Callable[[Path], Awaitable[DeltaTable]], bool]] = {
    "upsert one row at a time": (_upsert_one_row_at_a_time, True),
    "upsert through a per-row store": (_upsert_through_a_per_row_store, True),
    "upsert through a bulk store": (_upsert_through_a_bulk_store, True),
    "versioned append": (_versioned_append, True),
    "load by copy": (_load_by_copy, True),
    "update of some columns": (_update_of_some_columns, True),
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


def _sets_used(delta: DeltaTable) -> set[frozenset[str]]:
    """each distinct write set the file's rows use."""
    return {delta.sets[int(at)] for at in pc.unique(delta.written).to_pylist()}


@pytest.mark.parametrize("copy", list(_COPIES))
@pytest.mark.parametrize("case", list(_CASES))
async def test_a_real_writer_s_file_is_whole_for_the_copy_s_columns_exactly_where_its_write_replaces_the_row(
    root: Path, case: str, copy: str
) -> None:
    """Flips if a file a real writer saves of a versioned table is not whole (``whole_rows``) for the copy's columns:
    every write of such a table appends the key's whole new version, a partial one included.

    A failure means the recorded write sets still leave out key, immutable, ``epoch`` or unnamed columns (or, for a
    load, every column), so the as-is route never takes a file 3tears writers produce and a copy merging the file keeps
    values L3 replaced. The asserts before ``whole_rows`` pin that the file is otherwise eligible (in key order, each
    key once, no delete marker, every copy column in the file), so a failure there is the write sets alone."""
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
    """Flips if a write of a versioned table records a write set leaving out any of the copy's columns; the failure
    names exactly the columns left out (expected none). Before the ruling: a per-row or bulk upsert and an append left
    out the key columns, ``date_created``, ``epoch`` and the gone flag; a load left out every column; a partial single
    row every column it did not name too."""
    save, _ = _CASES[case]
    delta = await save(root)
    assert _missing(delta, _copy_columns(copy)) == set()


async def test_an_update_of_some_columns_of_a_versioned_table_records_every_column(root: Path) -> None:
    """Flips if a single-row write of a versioned table naming only ``votes`` records anything but every column of the
    table as written: L3 appended a whole new version (``note`` and ``date_updated`` NULL, the gone flag false), so a
    copy keeping its held ``note`` or ``date_updated`` would hold what L3 no longer does.

    Corrected 2026-12-05 (never run before): it pinned the opposite, the unnamed columns recorded as unwritten, which
    is the upsert's rule and the cause of the disagreement the diagnosis found."""
    delta = await _update_of_some_columns(root)
    assert _sets_used(delta) == {frozenset(column.name for column in _SCHEMA.columns)}


async def test_an_update_of_some_columns_of_an_unversioned_table_records_the_named_columns_alone(root: Path) -> None:
    """Flips if a single-row write of a table keeping no versions records more than the columns its upsert's ``DO
    UPDATE SET`` names: ``votes`` alone (``note`` and ``date_updated`` left out keep their held values in L3, and the
    key and ``date_created`` are never set). The ruling for versioned tables leaves this table's files as they were."""
    delta = await _update_of_some_columns(root, _UNVERSIONED)
    assert _sets_used(delta) == {frozenset({"votes"})}


# -- L3 and the copy agree after a partial write of a versioned table -------------------------------------------------

#: a versioned table with a column of each kind a partial write can leave out: ``note`` nullable (L3 stores NULL),
#: ``status`` a fixed ``server_default`` (L3 stores the default), ``date_created`` immutable (L3 stores what the write
#: sent, or its stamp)
_KINDS = TableSchema(
    name="whole_kinds",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("note", STRING_TYPE, nullable=True),
        Column("status", STRING_TYPE, server_default="'active'::text"),
        Column("date_created", DATETIMETZ_TYPE, immutable=True, nullable=True),
        Column("date_updated", DATETIMETZ_TYPE, nullable=True),
    ],
    row_epoch=row_versions("office_key"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)

#: the value the database gives ``status`` when a write leaves it out, as :data:`_KINDS` declares it
_STATUS_DEFAULT = "active"

#: the key every partial write writes
_KEY_ROW = ("sn_NC1", "00001")

#: the key's first version's creation and update: what the copy holds, and what a writer carrying the creation
#: forward sends
_FIRST = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)

#: the key's earlier version as the copy holds it: written by an earlier commit, below any stamp drawn now
_HELD = {
    "office_key": _KEY_ROW[0],
    "geo_id": _KEY_ROW[1],
    "votes": 1,
    "note": "a",
    "status": "closed",
    "date_created": _FIRST,
    "date_updated": _FIRST,
    EPOCH_COLUMN: 1,
    GONE_COLUMN: False,
}

#: the new version's columns a write names, but the one its kind leaves out
_NAMED = {
    "office_key": _KEY_ROW[0],
    "geo_id": _KEY_ROW[1],
    "votes": 5,
    "note": "b",
    "status": "open",
    "date_created": _FIRST,
}

#: each kind of column, and the column of it the write leaves out
_LEFT_OUT = {
    "unnamed nullable": "note",
    "omitted fixed server_default": "status",
    "date_created not carried": "date_created",
}

_PATHS = ("save_to_store", "save_rows per row", "save_rows bulk", "save_arrow")

_TIMES = ("date_created", "date_updated")

_INTEGERS = ("votes", EPOCH_COLUMN)


def _normal(name: str, value: Any) -> Any:
    """one value as both sides are compared: a time as an aware UTC instant and an integer as an int, whichever form
    the rail sent it in (a statement's parameter or a copy's column may carry it as its text), the copy holding it as
    an Arrow value; everything else as it is."""
    if value is None:
        return None
    if name in _TIMES and isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        value = value.astimezone(UTC)
    if name in _INTEGERS:
        value = int(value)
    return value


def _arrow(row: Mapping[str, Any]) -> Any:
    """one row as the Arrow table ``save_arrow`` takes, each column typed as the table's."""
    kinds = {"votes": pa.int64(), "date_created": pa.timestamp("us", tz="UTC")}
    return pa.table({name: pa.array([value], kinds.get(name, pa.string())) for name, value in row.items()})


#: an ``INSERT``'s table and column list, the names quoted or not
_INSERT = re.compile(r'^INSERT INTO "?(?P<table>\w+)"? \((?P<columns>[^)]*)\) VALUES')


def _l3_newest(hub: RecordingHub, schema: TableSchema) -> dict[str, Any]:
    """the row the fake hub's L3 would answer as :data:`_KEY_ROW`'s newest: the version of it with the highest epoch
    among those the transaction appended, as the database stores an ``INSERT``. Every write of a versioned table is
    one (no conflict clause), sent as a statement (its column list and parameters) or an Arrow copy (its rows); a
    column the ``INSERT`` leaves out is stored as its fixed ``server_default`` (``status``; the gone flag false), any
    other as NULL. Nothing is carried from an earlier version: the database never does."""
    versions: list[dict[str, Any]] = []
    for body in hub.statements():
        matched = _INSERT.match(body["query"])
        if matched is None or matched["table"] != schema.name:
            continue
        named = [name.strip().strip('"') for name in matched["columns"].split(",")]
        versions.append(dict(zip(named, body["params"], strict=True)))
    for _envelope, rows, _size in hub.arrow_requests():
        versions.extend(rows.to_pylist())
    mine = [row for row in versions if (row.get("office_key"), row.get("geo_id")) == _KEY_ROW]
    assert mine, "the write sent L3 no version of the key"
    newest = max(mine, key=lambda row: int(row[EPOCH_COLUMN]))
    left_out = {"status": _STATUS_DEFAULT, GONE_COLUMN: False}
    return {
        column.name: _normal(column.name, newest[column.name] if column.name in newest else left_out.get(column.name))
        for column in schema.columns
    }


def _copy_after(delta: DeltaTable, schema: TableSchema) -> dict[str, Any]:
    """the copy's row of :data:`_KEY_ROW` after the file applies over the held earlier version :data:`_HELD`: the real
    merge (``HeldDeltaRows``, the copy's and the fold's), every column of the table held, ``epoch`` among them."""
    types = rail_arrow_types(schema.columns)
    held = HeldDeltaRows(schema.pk_columns, [_KEY_ROW], types)
    held.hold(pa.Table.from_pylist([_HELD], schema=pa.schema([pa.field(name, kind) for name, kind in types.items()])))
    held.apply(delta, np.arange(1, dtype=np.int64))
    rows, _ = held.rows()
    [row] = rows.to_pylist()
    return {name: _normal(name, value) for name, value in row.items()}


async def _partial(root: Path, path: str, left_out: str) -> tuple[DeltaTable, RecordingHub]:
    """one partial write of :data:`_KEY_ROW`'s new version through ``path``, naming every column of :data:`_NAMED` but
    ``left_out``; the file it saved and the hub it was sent to."""
    row = {name: value for name, value in _NAMED.items() if name != left_out}
    hub = RecordingHub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        if path == "save_to_store":
            # the single-row write stamps nothing: the update time is named, as its callers (save_entity) name it
            await collection.save_to_store({**row, "date_updated": _FIRST}, conn=conn)
            _enrolled(collection, conn, row)
        elif path == "save_arrow":
            assert await collection.save_arrow(_arrow(row), conn=conn) == 1
        else:
            await collection.save_rows([dict(row)], conn=conn)

    delta = await _in_transaction(root, step, schema=_KINDS, per_row_store=path == "save_rows per row", hub=hub)
    return delta, hub


@pytest.mark.parametrize("kind", list(_LEFT_OUT))
@pytest.mark.parametrize("path", _PATHS)
async def test_after_a_partial_write_of_a_versioned_table_the_copy_holds_l3_s_newest_row(
    root: Path, path: str, kind: str
) -> None:
    """Flips if a copy applying a partial write's file over the key's held earlier version ends with another row than
    L3's newest version of the key: for the column the write left out, the copy would keep the held value while L3
    holds NULL (a nullable column), its fixed default (a ``server_default`` column) or the value the write stamped or
    sent (``date_created``: the write's time from ``save_rows`` and ``save_arrow``, NULL from ``save_to_store``).

    By reading, before the ruling (the diagnosis' table): every cell disagreed but an unnamed nullable column through
    ``save_rows`` in bulk and ``save_arrow``, whose ``SET`` list names every column the statement emits; those two pin
    that the fix keeps them agreeing."""
    delta, hub = await _partial(root, path, _LEFT_OUT[kind])
    l3 = _l3_newest(hub, _KINDS)
    copy = _copy_after(delta, _KINDS)
    differing = {name: (copy[name], l3[name]) for name in l3 if copy.get(name) != l3[name]}
    assert differing == {}, f"(copy, L3) per differing column: {differing}"
    # the write left the column out: the comparison is of the value the database chose, not one the write named
    assert l3[_LEFT_OUT[kind]] != _HELD[_LEFT_OUT[kind]]
