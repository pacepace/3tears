"""An Arrow table saved or deleted on a caller's transaction as it is, through the hub's Arrow write door.

What the pod sends is the contract the hub's broker implements (``WIRE.md``; the hub's
``test_l3_arrow_writes_real_database`` holds the other half). Pinned here, against a hub on a recording bus:

- to a hub whose ``tx.begin`` announces ``write_arrow``: ``save_arrow`` sends an Arrow ``l3.tx.copy`` whose envelope
  names the upsert (``on_conflict``, the key, the bulk upsert's ``SET`` list) and whose rows are the columns the bulk
  upsert would bind, typed, stamped; ``copy=True`` sends new rows ordered by key; ``delete_arrow`` sends the key's
  columns alone, ``delete: true``. No statement is sent;
- the rows are cut by Arrow slices, every request within the budget, the rows in order;
- keys, settlement and L1 are those of ``save_rows`` / ``delete_rows``; a key twice is refused before anything is sent;
- with no door (a hub without ``write_arrow``, a direct connection) or rows the door cannot carry, the write is
  ``save_rows`` / ``delete_rows`` exactly;
- the Arrow work runs off the event loop.
"""

from __future__ import annotations

import asyncio
import gc
import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from collections.abc import Mapping, Sequence
from typing import Any, Final
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as pa_ipc
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import MetaData
from threetears.nats import Subject

from threetears.core.backends import arrow_copy, nats_proxy, sql
from threetears.core.backends.arrow_copy import (
    APPEND_FIELD,
    CONFLICT_COLUMNS_FIELD,
    DELETE_FIELD,
    JSON_COLUMNS_FIELD,
    ON_CONFLICT_FIELD,
    ROWS_DIGEST_FIELD,
    UPDATE_COLUMNS_FIELD,
    WRITE_ARROW_FIELD,
    rows_digest,
    split_copy_request,
)
from threetears.core.backends.broker_generation import COMMIT_S_MIN_FIELD
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.schema_sql import build_bulk_insert_sql, encode_jsonb
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections import WRITE_GENERATION, schema_backed
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.epoch_change import ChangedRow, EpochChange
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    NUMERIC_TYPE,
    STRING_TYPE,
    VECTOR_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.ddl.row_epoch import (
    EPOCH_COLUMN,
    GONE_COLUMN,
    ROW_STAMPED,
    UnstampedWriteError,
    epoch_wall_ms,
    next_epoch,
    row_versions,
    wall_clock_ms,
)
from threetears.core.entities.base import BaseEntity
from threetears.core.testing.l1_tables import TEST_L1_TABLE

from ..backends.vector_float4 import vector_float4_bits

_TX_ID = "019d9a00-0000-7000-8000-0000000000aa"

SCHEMA = TableSchema(
    name="results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("share", NUMERIC_TYPE, nullable=True, precision=12, scale=4),
        Column("called_at", DATETIMETZ_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True),
        Column("date_updated", DATETIMETZ_TYPE),
    ],
    l1_eviction=TEST_L1_TABLE,
)

#: the columns every request sends for SCHEMA, in the order the bulk upsert binds them
_SENT = ["office_key", "geo_id", "votes", "share", "called_at", "date_created", "date_updated"]


#: the slow-path site of a column converted a value at a time before it is Arrow
CONVERTED_COLUMN = "arrow_copy.converted_column"


def _slow(site: str) -> int:
    """the times ``site`` took its slow path in this process (``threetears_slow_path_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_total", {"site": site}) or 0)


def _slow_rows(site: str) -> int:
    """the rows ``site`` carried through its slow path in this process (``threetears_slow_path_rows_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_rows_total", {"site": site}) or 0)


class _ResultRow(BaseEntity):
    """a result row: its own id is the geography, within the race its key leads with."""

    primary_key_field = "geo_id"


class _Hub:
    """the bus a proxy sends on: keeps each request's subject and bytes, answers ``tx.begin`` with ``begin`` and each
    Arrow copy with the rows its stream carries."""

    def __init__(self, **begin: Any) -> None:
        self.raw: list[tuple[str, bytes]] = []
        self.begin = {"success": True, "tx_id": _TX_ID, "copy_arrow": True, **begin}
        self.threads: list[str] = []

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        self.raw.append((subject.path, payload))
        reply: dict[str, Any] = {"success": True, "row_count": 1}
        if subject.path.endswith("tx.begin"):
            reply = self.begin
        elif split_copy_request(payload) is not None:
            reply = {"success": True, "row_count": _arrow_request(payload)[1].num_rows}
        return json.dumps(reply).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = self.request_raw
        nats.max_payload = 64 * 1024 * 1024
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-1", identity_token=lambda: "token"
        )

    def arrow_requests(self) -> list[tuple[dict[str, Any], pa.Table, int]]:
        """each Arrow copy request sent: its envelope, its rows and its size in bytes."""
        return [(*_arrow_request(data), len(data)) for subject, data in self.raw if split_copy_request(data)]

    def statements(self) -> list[dict[str, Any]]:
        """each JSON request carrying a statement."""
        return [
            body
            for _subject, data in self.raw
            if split_copy_request(data) is None and "query" in (body := json.loads(data))
        ]


def _arrow_request(data: bytes) -> tuple[dict[str, Any], pa.Table]:
    split = split_copy_request(data)
    assert split is not None
    envelope, offset = split
    ipc = data[offset:]
    body = json.loads(bytes(envelope))
    assert body[ROWS_DIGEST_FIELD] == rows_digest(ipc)
    return body, pa_ipc.open_stream(ipc).read_all()


def _collection(schema: TableSchema = SCHEMA, **attributes: Any) -> Any:
    registry = CollectionRegistry()
    entity = _ResultRow if len(schema.pk_columns) > 1 else None
    cls = collection_for_schema(schema, entity_class=entity)
    for name, value in attributes.items():
        setattr(cls, name, value)
    return cls(registry, DefaultCoreConfig(), None)


def _table(count: int, *, start: int = 0) -> pa.Table:
    """``count`` rows, keys descending so a copy's order by key shows; ``share`` a decimal, ``called_at`` naive (read
    as UTC into the timestamptz column, as a naive datetime is)."""
    numbers = list(range(start + count - 1, start - 1, -1))
    return pa.table(
        {
            "office_key": pa.array(["sn_NC1"] * count, pa.large_string()),
            "geo_id": [f"{n:05d}" for n in numbers],
            "votes": pa.array(numbers, pa.int32()),
            "share": pa.array([Decimal(f"{n}.25") for n in numbers], pa.decimal128(12, 4)),
            "called_at": pa.array(
                [datetime(2026, 11, 4, 4, 41, 7) + timedelta(seconds=n) for n in numbers],  # noqa: DTZ001 -- naive
                pa.timestamp("ms"),
            ),
        }
    )


async def _saved(hub: _Hub, table: pa.Table, *, copy: bool = False, collection: Any = None) -> Any:
    collection = collection or _collection()
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        assert await collection.save_arrow(table, conn=conn, copy=copy) == table.num_rows
    return collection


# -- the door: what is sent ------------------------------------------------------------------------------------------


async def test_an_upsert_goes_as_one_arrow_request_naming_the_key_and_the_bulk_upserts_set_list() -> None:
    hub = _Hub(write_arrow=True)
    await _saved(hub, _table(3))
    [(envelope, rows, _size)] = hub.arrow_requests()
    assert hub.statements() == []
    assert envelope["table"] == "results"
    assert envelope["tx_id"] == _TX_ID
    assert envelope["columns"] == _SENT == rows.column_names
    assert envelope[ON_CONFLICT_FIELD] == "update"
    assert envelope[CONFLICT_COLUMNS_FIELD] == ["office_key", "geo_id"]
    # the bulk statement's SET list: every mutable column, never the immutable date_created
    assert envelope[UPDATE_COLUMNS_FIELD] == ["votes", "share", "called_at", "date_updated"]
    sql = build_bulk_insert_sql(SCHEMA, rows=1)
    assert all(f"{name} = EXCLUDED.{name}" in sql for name in envelope[UPDATE_COLUMNS_FIELD])
    assert DELETE_FIELD not in envelope
    assert envelope[JSON_COLUMNS_FIELD] == []
    assert rows.schema.types == [
        pa.string(),
        pa.string(),
        pa.int64(),
        pa.decimal128(12, 4),
        pa.timestamp("us", tz="UTC"),
        pa.timestamp("us", tz="UTC"),
        pa.timestamp("us", tz="UTC"),
    ]
    assert rows.column("geo_id").to_pylist() == ["00002", "00001", "00000"]
    assert rows.column("share").to_pylist() == [Decimal("2.2500"), Decimal("1.2500"), Decimal("0.2500")]
    assert rows.column("called_at").to_pylist()[0] == datetime(2026, 11, 4, 4, 41, 9, tzinfo=UTC)
    created, updated = rows.column("date_created").to_pylist(), rows.column("date_updated").to_pylist()
    assert len(set(created)) == 1 and created == updated


async def test_a_copy_sends_new_rows_ordered_by_key_and_names_no_conflict() -> None:
    hub = _Hub(write_arrow=True)
    await _saved(hub, _table(3), copy=True)
    [(envelope, rows, _size)] = hub.arrow_requests()
    assert not {ON_CONFLICT_FIELD, CONFLICT_COLUMNS_FIELD, UPDATE_COLUMNS_FIELD, DELETE_FIELD} & envelope.keys()
    assert rows.column("geo_id").to_pylist() == ["00000", "00001", "00002"]
    assert rows.column("votes").to_pylist() == [0, 1, 2]


async def test_a_delete_sends_the_keys_columns_alone() -> None:
    hub = _Hub(write_arrow=True)
    collection = _collection()
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        assert await collection.delete_arrow(_table(3), conn=conn) == 3
    [(envelope, rows, _size)] = hub.arrow_requests()
    assert hub.statements() == []
    assert envelope[DELETE_FIELD] is True
    assert not {ON_CONFLICT_FIELD, CONFLICT_COLUMNS_FIELD, UPDATE_COLUMNS_FIELD} & envelope.keys()
    assert envelope["columns"] == ["office_key", "geo_id"] == rows.column_names
    assert rows.column("geo_id").to_pylist() == ["00002", "00001", "00000"]


async def test_a_nullable_column_the_rows_leave_out_is_sent_all_null_and_a_required_one_is_refused() -> None:
    hub = _Hub(write_arrow=True)
    await _saved(hub, _table(2).drop_columns(["votes"]))
    [(_envelope, rows, _size)] = hub.arrow_requests()
    assert rows.column_names == _SENT
    assert rows.column("votes").null_count == 2
    with pytest.raises(KeyError, match="geo_id"):
        await _saved(_Hub(write_arrow=True), _table(2).drop_columns(["geo_id"]))


async def test_the_rows_are_cut_by_arrow_slices_every_request_within_the_budget() -> None:
    budget = 64 * 1024 + 4000
    hub = _Hub(write_arrow=True, max_request_bytes=budget)
    await _saved(hub, _table(400))
    requests = hub.arrow_requests()
    assert len(requests) > 1
    assert all(size <= budget for _envelope, _rows, size in requests)
    sent = [geo for _envelope, rows, _size in requests for geo in rows.column("geo_id").to_pylist()]
    assert sent == [f"{n:05d}" for n in range(399, -1, -1)]
    assert all(envelope[CONFLICT_COLUMNS_FIELD] == ["office_key", "geo_id"] for envelope, _r, _s in requests)


def _request_rows(hub: _Hub) -> list[int]:
    return [rows.num_rows for _envelope, rows, _size in hub.arrow_requests()]


async def test_an_upsert_request_carries_no_more_rows_than_a_bulk_statement() -> None:
    # the hub merges a request as one statement under the transaction's statement timeout: an upsert cut by bytes
    # alone was one statement for a whole page (5,000 rows, ~5.8 s on YugabyteDB, cancelled at five)
    hub = _Hub(write_arrow=True)
    await _saved(hub, _table(2500))
    assert _request_rows(hub) == [1000, 1000, 500]
    sent = [geo for _envelope, rows, _size in hub.arrow_requests() for geo in rows.column("geo_id").to_pylist()]
    assert sent == [f"{n:05d}" for n in range(2499, -1, -1)]


async def test_a_delete_request_names_no_more_keys_than_a_bulk_statement() -> None:
    hub = _Hub(write_arrow=True)
    collection = _collection()
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        assert await collection.delete_arrow(_table(2500), conn=conn) == 2500
    assert _request_rows(hub) == [1000, 1000, 500]


async def test_a_copy_is_cut_by_its_bytes_alone_unless_the_caller_bounds_its_rows() -> None:
    hub = _Hub(write_arrow=True)
    await _saved(hub, _table(2500), copy=True)
    assert _request_rows(hub) == [2500]
    bounded = _Hub(write_arrow=True)
    collection = _collection()
    proxy = bounded.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        assert await collection.save_arrow(_table(2500), conn=conn, copy=True, max_rows=1200) == 2500
    assert _request_rows(bounded) == [1200, 1200, 100]


async def test_a_bound_under_one_row_is_refused() -> None:
    collection = _collection()
    proxy = _Hub(write_arrow=True).proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        with pytest.raises(ValueError, match="max_rows"):
            await collection.save_arrow(_table(2), conn=conn, max_rows=0)
        with pytest.raises(ValueError, match="max_rows"):
            await collection.delete_arrow(_table(2), conn=conn, max_rows=0)


# -- keys, settlement, L1 --------------------------------------------------------------------------------------------


async def test_two_rows_with_one_key_are_refused_before_anything_is_sent() -> None:
    hub = _Hub(write_arrow=True)
    doubled = pa.concat_tables([_table(2), _table(1)])
    with pytest.raises(ValueError, match="share a key"):
        await _saved(hub, doubled)
    assert hub.arrow_requests() == [] and hub.statements() == []


async def test_every_row_is_settled_as_save_rows_settles_it() -> None:
    settled: dict[str, list[Any]] = {}
    for how in ("save_rows", "save_arrow"):
        collection = _collection()
        proxy = _Hub(write_arrow=True).proxy()
        collection.l3_pool = proxy

        async def settle(keys: Any, *, rows: Any = None, how: str = how) -> None:
            settled[how] = [list(keys), list(rows) if rows is not None else None]

        collection.invalidate_cache_many = settle
        async with proxy.acquire() as conn, CallerTransaction(conn):
            if how == "save_rows":
                await collection.save_rows(_table(3).to_pylist(), conn=conn)
            else:
                await collection.save_arrow(_table(3), conn=conn)
    assert settled["save_arrow"][0] == settled["save_rows"][0] == [("sn_NC1", f"{n:05d}") for n in (2, 1, 0)]


async def test_a_collection_with_invalidation_columns_settles_each_row_with_them() -> None:
    changed: dict[str, list[Any]] = {}
    for how in ("save_rows", "save_arrow"):
        collection = _collection(invalidation_columns=("office_key", "votes"))
        proxy = _Hub(write_arrow=True).proxy()
        collection.l3_pool = proxy

        async def settle(keys: Any, *, rows: Any = None, how: str = how, collection: Any = collection) -> None:
            changed[how] = [collection.changed_row(key, row).model_dump() for key, row in zip(keys, rows, strict=True)]

        collection.invalidate_cache_many = settle
        async with proxy.acquire() as conn, CallerTransaction(conn):
            if how == "save_rows":
                await collection.save_rows(_table(3).to_pylist(), conn=conn)
            else:
                await collection.save_arrow(_table(3), conn=conn)
    assert changed["save_arrow"] == changed["save_rows"]
    assert changed["save_arrow"][0]["columns"] == {"office_key": "sn_NC1", "votes": "2"}


def _cached_results(rows: int, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, SQLiteBackend]:
    """a results collection over a real SQLite L1 that holds ``rows`` of its rows."""
    metadata = MetaData()
    SCHEMA.to_sqlalchemy_table(metadata)
    l1 = SQLiteBackend(db_name=f"arrow_evict_{threading.get_ident()}_{rows}")
    l1.initialize(metadata)
    registry = CollectionRegistry()
    registry.configure(l1_backend=l1)
    collection = collection_for_schema(SCHEMA, entity_class=_ResultRow)(registry, DefaultCoreConfig(), None)
    now = datetime.now(UTC)
    for row in _table(rows).to_pylist():
        assert collection.write_to_cache_sync({**row, "date_created": now, "date_updated": now})

    async def settle(keys: Any, *, rows: Any = None) -> None:
        pass

    # the settle evicts again as the transaction ends; these tests pin the write's own eviction
    monkeypatch.setattr(collection, "invalidate_cache_many", settle)
    return collection, l1


@pytest.mark.parametrize("how", ["save_arrow", "delete_arrow"])
async def test_every_key_leaves_l1_in_one_write(monkeypatch: pytest.MonkeyPatch, how: str, l1_statements: Any) -> None:
    collection, l1 = _cached_results(40, monkeypatch)
    proxy = _Hub(write_arrow=True).proxy()
    collection.l3_pool = proxy
    statements = l1_statements(l1)
    async with proxy.acquire() as conn, CallerTransaction(conn):
        await getattr(collection, how)(_table(40), conn=conn)
    assert statements.count("BEGIN IMMEDIATE") == 1
    assert [collection.exists_in_cache_sync(("sn_NC1", f"{n:05d}")) for n in range(40)] == [False] * 40


# -- no door: today's write ------------------------------------------------------------------------------------------


def _statement_shape(hub: _Hub) -> list[tuple[str, list[Any]]]:
    """each statement sent, its stamps left out (they are the write's time)."""
    return [
        (body["query"], [value for value in body["params"] if not str(value).startswith("20")])
        for body in hub.statements()
    ]


async def test_a_hub_without_the_door_is_sent_what_save_rows_sends() -> None:
    hubs = {how: _Hub() for how in ("save_rows", "save_arrow")}
    for how, hub in hubs.items():
        collection = _collection()
        proxy = hub.proxy()
        collection.l3_pool = proxy
        async with proxy.acquire() as conn, CallerTransaction(conn):
            if how == "save_rows":
                await collection.save_rows(_table(3).to_pylist(), conn=conn)
            else:
                await collection.save_arrow(_table(3), conn=conn)
    assert hubs["save_arrow"].arrow_requests() == []
    assert _statement_shape(hubs["save_arrow"]) == _statement_shape(hubs["save_rows"]) != []


async def test_a_hub_without_the_door_is_sent_what_delete_rows_sends() -> None:
    hubs = {how: _Hub() for how in ("delete_rows", "delete_arrow")}
    for how, hub in hubs.items():
        collection = _collection()
        proxy = hub.proxy()
        collection.l3_pool = proxy
        async with proxy.acquire() as conn, CallerTransaction(conn):
            if how == "delete_rows":
                await collection.delete_rows([("sn_NC1", f"{n:05d}") for n in (2, 1, 0)], conn=conn)
            else:
                await collection.delete_arrow(_table(3), conn=conn)
    assert hubs["delete_arrow"].arrow_requests() == []
    assert _statements(hubs["delete_arrow"]) == _statements(hubs["delete_rows"]) != []


def _statements(hub: _Hub) -> list[tuple[str, list[Any]]]:
    return [(body["query"], body["params"]) for body in hub.statements()]


class _Conn:
    """an asyncpg-shaped direct connection: no Arrow door; keeps each statement."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def transaction(self, **options: Any) -> Any:
        del options
        return _NoTransaction()

    async def execute(self, sql: str, *params: Any) -> str:
        self.executed.append((sql, params))
        return "INSERT 0 1"


class _NoTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _Pool:
    """a raw transport the collection wraps as its SQL store; writes go to the caller's connection."""


async def test_a_direct_connection_is_written_what_save_rows_writes() -> None:
    collection = _collection()
    collection.l3_pool = _Pool()
    conn = _Conn()
    async with CallerTransaction(conn):
        await collection.save_arrow(_table(3), conn=conn)
    [(sql, params)] = conn.executed
    assert sql == build_bulk_insert_sql(SCHEMA, rows=3)
    assert params[0:5] == ("sn_NC1", "00002", 2, Decimal("2.2500"), datetime(2026, 11, 4, 4, 41, 9, tzinfo=UTC))


@pytest.mark.parametrize(
    ("column", "values"),
    [
        ("votes", pa.array([1, 2], pa.uint64())),  # past int64
        ("called_at", pa.array([1000, 2000], pa.timestamp("ns"))),  # finer than the door
        ("share", pa.array([b"a", b"b"], pa.binary())),  # no door type
    ],
)
async def test_a_column_the_door_does_not_carry_is_written_as_save_rows_writes_it(column: str, values: Any) -> None:
    hub = _Hub(write_arrow=True)
    table = _table(2)
    table = table.set_column(table.schema.get_field_index(column), column, values)
    collection = _collection()
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        await collection.save_arrow(table, conn=conn)
    # save_rows' write on a hub with the door: its bulk upsert of the rows as Python values, through the same door
    # (SqlL3Backend.upsert_many), never a multi-row INSERT
    assert hub.statements() == []
    [(envelope, rows, _size)] = hub.arrow_requests()
    assert envelope["columns"] == _SENT
    assert envelope[ON_CONFLICT_FIELD] == "update"
    assert envelope[CONFLICT_COLUMNS_FIELD] == ["office_key", "geo_id"]
    assert envelope[UPDATE_COLUMNS_FIELD] == ["votes", "share", "called_at", "date_updated"]
    assert rows.num_rows == 2


_DOCS = TableSchema(
    name="docs",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("doc", JSONB_TYPE, nullable=True),
        Column("emb", VECTOR_TYPE, nullable=True, vector_dim=3),
    ],
    l1_eviction=TEST_L1_TABLE,
)


async def test_a_jsonb_column_to_a_hub_without_write_arrow_json_vector_is_written_as_save_rows_writes_it() -> None:
    hub = _Hub(write_arrow=True)
    await _saved(hub, pa.table({"id": ["a"], "doc": ['{"k": 1}']}), collection=_collection(_DOCS))
    assert hub.arrow_requests() == []
    assert len(hub.statements()) == 1


async def test_a_jsonb_column_to_a_hub_without_write_arrow_json_vector_is_counted_once_with_that_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if save_arrow counts its own fallback beside the INSERT's, or the INSERT is counted with another reason
    than the hub's missing write_arrow_json_vector."""
    reasons: list[tuple[str, str]] = []
    monkeypatch.setattr(sql, "slow_path", lambda site, rows, why: reasons.append((site, why)))
    monkeypatch.setattr(schema_backed, "slow_path", lambda site, rows, why: reasons.append((site, why)))
    await _saved(_Hub(write_arrow=True), pa.table({"id": ["a"], "doc": ['{"k": 1}']}), collection=_collection(_DOCS))
    assert reasons == [(sql.SLOW_UPSERT_STATEMENT, arrow_copy.NO_JSON_VECTOR_DOOR)]


#: vectors of awkward floats, whose text Arrow builds and pgvector's strtof reads to the float4 save_rows' text lands
_EMB_VALUES = [[27.560086250305176, 1e-7, -0.0], None, [1e22, 5e-324, 1.0]]


@pytest.mark.parametrize(
    ("doc", "emb"),
    [
        pytest.param(
            pa.array(['{"k":1,"z":[true,null]}', "null", '{"\u00fcn\u00ef": "\u2713", "f": 0.1}'], pa.large_string()),
            pa.array(["[27.560086250305176, 1e-07, -0.0]", None, "[1e+22, 5e-324, 1.0]"], pa.large_string()),
            id="text",
        ),
        pytest.param(
            pa.array(['{"k": 1, "z": [true, null]}', None, '{"ünï": "✓", "f": 0.1}']),
            pa.array(_EMB_VALUES, pa.list_(pa.float64())),
            id="text-and-float-list",
        ),
        pytest.param(
            pa.array([{"k": 1}, None, {"k": 3}], pa.struct([("k", pa.int64())])),
            pa.array([[0.5, 0.25, 0.125], None, [1.5, 2.5, 3.5]], pa.list_(pa.float32())),
            id="struct-and-float32-list",
        ),
        pytest.param(pa.nulls(3), pa.nulls(3), id="all-null"),
    ],
)
async def test_jsonb_and_vector_columns_go_through_the_door_as_utf8_text_save_rows_would_send(
    doc: Any, emb: Any
) -> None:
    table = pa.table({"id": ["a", "b", "c"], "doc": doc, "emb": emb})
    arrow_hub = _Hub(write_arrow=True, write_arrow_json_vector=True)
    await _saved(arrow_hub, table, collection=_collection(_DOCS))
    assert arrow_hub.statements() == []
    [(envelope, sent, _size)] = arrow_hub.arrow_requests()
    assert sent.schema.field("doc").type == pa.string() and sent.schema.field("emb").type == pa.string()
    assert envelope[JSON_COLUMNS_FIELD] == []
    # save_rows of the same rows read into Python, through the same door: the very text, byte for byte; a vector given
    # as a list of floats is Arrow's text, each number landing the float4 save_rows' text lands (test_vector_text_float4)
    rows_hub = _Hub(write_arrow=True, write_arrow_json_vector=True)
    collection = _collection(_DOCS)
    proxy = rows_hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        await collection.save_rows(table.to_pylist(), conn=conn)
    [(_envelope, from_rows, _size)] = rows_hub.arrow_requests()
    for name in ("id", "doc"):
        assert sent.column(name).to_pylist() == from_rows.column(name).to_pylist()
    emb_texts = sent.column("emb").to_pylist()
    assert [vector_float4_bits(t) for t in emb_texts] == [
        vector_float4_bits(t) for t in from_rows.column("emb").to_pylist()
    ]


async def test_a_vector_given_as_text_or_floats_is_laid_out_by_arrow_and_a_jsonb_column_is_counted_converted() -> None:
    before = _slow(CONVERTED_COLUMN)
    table = pa.table({"id": ["a"], "emb": pa.array(["[1.0, 2.0, 3.0]"], pa.large_string())})
    await _saved(_Hub(write_arrow=True, write_arrow_json_vector=True), table, collection=_collection(_DOCS))
    assert _slow(CONVERTED_COLUMN) == before
    # a list of float32 or float64 is turned to text by Arrow too, no longer read into Python a vector at a time
    for floats in (pa.float32(), pa.float64()):
        table = pa.table({"id": ["a"], "emb": pa.array([[1.0, 2.0, 1e-7]], pa.list_(floats))})
        await _saved(_Hub(write_arrow=True, write_arrow_json_vector=True), table, collection=_collection(_DOCS))
        assert _slow(CONVERTED_COLUMN) == before
    table = pa.table({"id": ["a"], "doc": pa.array(['{"k": 1}'])})
    await _saved(_Hub(write_arrow=True, write_arrow_json_vector=True), table, collection=_collection(_DOCS))
    assert _slow(CONVERTED_COLUMN) == before + 1


async def test_a_jsonb_and_vector_column_s_text_is_built_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    ran: dict[str, set[int]] = {"jsonb": set(), "vector": set()}

    def recorded(name: str, real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            ran[name].add(threading.get_ident())
            return real(*args, **kwargs)

        return call

    # each jsonb value's text, converted a value at a time on the build thread; the vectors' text, joined by Arrow's
    # binary_join on it too
    monkeypatch.setattr("threetears.core.backends.arrow_copy.encode_jsonb", recorded("jsonb", encode_jsonb))
    monkeypatch.setattr(pc, "binary_join", recorded("vector", pc.binary_join))
    table = pa.table({"id": ["a"], "doc": ['{"k": 1}'], "emb": pa.array([[1.0, 2.0, 3.0]], pa.list_(pa.float32()))})
    await _saved(_Hub(write_arrow=True, write_arrow_json_vector=True), table, collection=_collection(_DOCS))
    assert ran["jsonb"] and ran["vector"]
    assert loop_thread not in ran["jsonb"] | ran["vector"]


async def test_a_table_whose_conflict_clause_raises_is_upserted_as_save_rows_writes_it() -> None:
    schema = TableSchema(
        name="once",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("n", INT_TYPE, nullable=True)],
        on_conflict="raise",
        l1_eviction=TEST_L1_TABLE,
    )
    hub = _Hub(write_arrow=True)
    await _saved(hub, pa.table({"id": ["a"], "n": [1]}), collection=_collection(schema))
    # save_rows' write on a hub with the door: its bulk upsert as a plain copy (no conflict clause, as its INSERT had
    # none), the rows as Python values, never a multi-row INSERT
    assert hub.statements() == []
    [(envelope, _rows, _size)] = hub.arrow_requests()
    assert not {ON_CONFLICT_FIELD, CONFLICT_COLUMNS_FIELD, UPDATE_COLUMNS_FIELD, APPEND_FIELD} & envelope.keys()
    hub = _Hub(write_arrow=True)
    await _saved(hub, pa.table({"id": ["a"], "n": [1]}), copy=True, collection=_collection(schema))
    assert len(hub.arrow_requests()) == 1


async def test_an_ignoring_table_s_upsert_names_no_column_to_update() -> None:
    schema = TableSchema(
        name="kept",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("n", INT_TYPE, nullable=True)],
        on_conflict="ignore",
        l1_eviction=TEST_L1_TABLE,
    )
    hub = _Hub(write_arrow=True)
    await _saved(hub, pa.table({"id": ["a"], "n": [1]}), collection=_collection(schema))
    [(envelope, _rows, _size)] = hub.arrow_requests()
    assert envelope[ON_CONFLICT_FIELD] == "update" and envelope[UPDATE_COLUMNS_FIELD] == []


async def test_a_collection_with_invalidation_columns_deletes_as_delete_rows_does() -> None:
    hub = _Hub(write_arrow=True)
    collection = _collection(invalidation_columns=("office_key",))
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn):
        await collection.delete_arrow(_table(2), conn=conn)
    assert hub.arrow_requests() == []
    assert hub.statements() != []


async def test_the_announcement_is_read_at_each_begin() -> None:
    hub = _Hub(**{WRITE_ARROW_FIELD: True})
    proxy = hub.proxy()
    async with proxy.acquire() as conn:
        async with conn.transaction():
            assert conn.write_arrow is True
        hub.begin = {"success": True, "tx_id": _TX_ID}
        async with conn.transaction():
            assert conn.write_arrow is False
            with pytest.raises(ValueError, match="write_arrow"):
                await conn.write_arrow_rows("results", _table(1))


# -- off the loop ----------------------------------------------------------------------------------------------------


async def test_the_arrow_work_runs_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    ran: dict[str, int] = {}

    def recorded(name: str, real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            ran[name] = threading.get_ident()
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(nats_proxy, "write_request_rows", recorded("slices", arrow_copy.write_request_rows))
    monkeypatch.setattr(sql, "planned_write_table", recorded("plan", arrow_copy.planned_write_table))
    monkeypatch.setattr(schema_backed, "with_constant_columns", recorded("stamps", arrow_copy.with_constant_columns))
    monkeypatch.setattr(schema_backed, "arrow_python_columns", recorded("keys", arrow_copy.arrow_python_columns))
    await _saved(_Hub(write_arrow=True), _table(3))
    assert set(ran) == {"slices", "plan", "stamps", "keys"}
    assert loop_thread not in ran.values()


# -- the row epoch: every row of an Arrow write carries its write's epoch ---------------------------------------------

_VERSIONED = TableSchema(
    name="versioned_results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("share", NUMERIC_TYPE, nullable=True, precision=12, scale=4),
        Column("called_at", DATETIMETZ_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True),
        Column("date_updated", DATETIMETZ_TYPE),
    ],
    row_epoch=row_versions("office_key"),
    l1_eviction=TEST_L1_TABLE,
)


@pytest.mark.parametrize("copy", [False, True])
async def test_an_arrow_write_of_a_versioned_table_stamps_every_row_with_its_writes_epoch(copy: bool) -> None:
    hub = _Hub(write_arrow=True)
    collection = _collection(_VERSIONED)
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(17)
        await collection.save_arrow(_table(3), conn=conn, copy=copy)
        await collection.save_arrow(_table(3), conn=conn, copy=copy)
    first, second = hub.arrow_requests()
    epochs = []
    for envelope, rows, _size in (first, second):
        assert rows.schema.field(EPOCH_COLUMN).type == pa.int64()
        [epoch] = set(rows.column(EPOCH_COLUMN).to_pylist())
        assert _fresh(epoch)
        epochs.append(epoch)
        if not copy:
            # append-only L3, chunk 2: a rewrite appends the key's new version, never an upsert
            assert envelope[APPEND_FIELD] is True
            assert ON_CONFLICT_FIELD not in envelope and CONFLICT_COLUMNS_FIELD not in envelope
    # the same keys written twice in one version: the later write sorts newer
    assert epochs[1] > epochs[0]


async def test_an_arrow_write_of_a_versioned_table_on_a_transaction_that_took_no_turn_is_refused() -> None:
    hub = _Hub(write_arrow=True)
    collection = _collection(_VERSIONED)
    proxy = hub.proxy()
    collection.l3_pool = proxy
    with pytest.raises(UnstampedWriteError, match="took no write's turn"):
        async with proxy.acquire() as conn, CallerTransaction(conn):
            await collection.save_arrow(_table(3), conn=conn)
    assert hub.arrow_requests() == []


# -- append-only: a versioned table's writes append, its deletes are gone markers, a whole run one run marker ----------


def _writes(hub: _Hub) -> list[dict[str, Any]]:
    """each statement but the scope epochs touch the transaction sends before its COMMIT (every versioned write's rows
    have their scopes touched, ``stamped_send``): the versioned table's own statements."""
    return [statement for statement in hub.statements() if "SET last_epoch" not in statement["query"]]


def _touched(hub: _Hub) -> list[list[Any]]:
    """the scopes of each scope epochs touch the transaction sent before its COMMIT."""
    return [statement["params"][1] for statement in hub.statements() if "SET last_epoch" in statement["query"]]


async def _on_rail(hub: _Hub, step: Any, *, version: int = 17, collection: Any = None) -> Any:
    collection = collection or _collection(_VERSIONED)
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(version)
        return await step(collection, conn)


async def test_a_rewrite_of_a_versioned_table_as_python_rows_is_a_copy_that_appends() -> None:
    hub = _Hub(write_arrow=True)
    rows = [{"office_key": "sn_NC1", "geo_id": f"{n:05d}", "votes": n} for n in range(40)]
    await _on_rail(hub, lambda collection, conn: collection.save_rows(rows, conn=conn))
    # no statement of the table at all, so no ON CONFLICT: one copy request saying it appends; its one scope touched
    assert _writes(hub) == []
    assert _touched(hub) == [["sn_NC1"]]
    [(envelope, sent, _size)] = hub.arrow_requests()
    assert envelope[APPEND_FIELD] is True
    assert ON_CONFLICT_FIELD not in envelope and DELETE_FIELD not in envelope
    assert sent.num_rows == 40
    assert _fresh(sent.column(EPOCH_COLUMN)[0].as_py())


#: the key's first version's creation, which a writer of its new version carries forward
_FIRST_CREATED = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


async def test_a_versioned_tables_new_version_keeps_the_date_created_its_row_carries_as_python_rows() -> None:
    """Flips if an append stamps every row's ``date_created`` anew: a versioned table's write has no conflict clause to
    keep the immutable column, so the key's creation would move with each version. A row carrying none is new: the
    write's time."""
    hub = _Hub(write_arrow=True)
    rows = [
        {"office_key": "sn_NC1", "geo_id": "00001", "votes": 1, "date_created": _FIRST_CREATED},
        {"office_key": "sn_NC1", "geo_id": "00002", "votes": 2, "date_created": None},
    ]
    await _on_rail(hub, lambda collection, conn: collection.save_rows(rows, conn=conn))
    [(_envelope, sent, _size)] = hub.arrow_requests()
    by_key = dict(zip(sent.column("geo_id").to_pylist(), sent.column("date_created").to_pylist(), strict=True))
    [updated] = set(sent.column("date_updated").to_pylist())
    # a row's times go to the copy as their text
    assert by_key == {"00001": _FIRST_CREATED.isoformat(), "00002": updated}


async def test_a_versioned_tables_new_version_keeps_the_date_created_its_row_carries_as_arrow() -> None:
    """:func:`test_a_versioned_tables_new_version_keeps_the_date_created_its_row_carries_as_python_rows` through the
    Arrow write door: the carried times kept, a null stamped with the write's time, no Python value a row."""
    hub = _Hub(write_arrow=True)
    rows = _table(2).append_column("date_created", pa.array([_FIRST_CREATED, None], pa.timestamp("ms", tz="UTC")))
    await _on_rail(hub, lambda collection, conn: collection.save_arrow(rows, conn=conn))
    [(_envelope, sent, _size)] = hub.arrow_requests()
    assert sent.schema.field("date_created").type == pa.timestamp("us", tz="UTC")
    by_key = dict(zip(sent.column("geo_id").to_pylist(), sent.column("date_created").to_pylist(), strict=True))
    [updated] = set(sent.column("date_updated").to_pylist())
    assert by_key == {"00001": _FIRST_CREATED, "00000": updated}


async def test_an_upsert_of_a_table_keeping_no_versions_still_stamps_date_created_with_the_writes_time() -> None:
    """the carried creation is a versioned append's alone: an upsert's conflict clause keeps a held row's, and a new
    row is the write's time whatever it carries."""
    hub = _Hub(write_arrow=True)
    rows = _table(1).append_column("date_created", pa.array([_FIRST_CREATED], pa.timestamp("ms", tz="UTC")))
    await _saved(hub, rows)
    [(_envelope, sent, _size)] = hub.arrow_requests()
    assert sent.column("date_created").to_pylist() == sent.column("date_updated").to_pylist()


async def test_an_arrow_delete_of_a_versioned_table_appends_a_gone_marker_a_key_at_a_newer_epoch() -> None:
    hub = _Hub(write_arrow=True)
    keys = pa.table({"office_key": ["sn_NC1", "sn_NC1"], "geo_id": ["00001", "00002"]})

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_arrow(_table(2), conn=conn)
        assert await collection.delete_arrow(keys, conn=conn) == 2

    await _on_rail(hub, step)
    (_, written, _), (envelope, markers, _) = hub.arrow_requests()
    assert _writes(hub) == []
    assert _touched(hub) == [["sn_NC1"]]
    assert envelope[APPEND_FIELD] is True and DELETE_FIELD not in envelope
    assert markers.column_names == ["office_key", "geo_id", EPOCH_COLUMN, GONE_COLUMN]
    assert markers.column(GONE_COLUMN).to_pylist() == [True, True]
    [epoch] = set(markers.column(EPOCH_COLUMN).to_pylist())
    assert epoch > written.column(EPOCH_COLUMN)[0].as_py()


async def test_a_delete_of_a_versioned_tables_keys_appends_gone_markers_and_deletes_nothing() -> None:
    hub = _Hub(write_arrow=True)
    await _on_rail(
        hub, lambda collection, conn: collection.delete_rows([("sn_NC1", "00001"), ("sn_NC1", "00002")], conn=conn)
    )
    # to a hub with the door the markers are a copy that appends (no conflict clause, no DELETE), never the INSERT
    assert _writes(hub) == []
    assert _touched(hub) == [["sn_NC1"]]
    [(envelope, markers, _size)] = hub.arrow_requests()
    assert envelope["table"] == "versioned_results"
    assert envelope["columns"] == ["office_key", "geo_id", "epoch", "gone"]
    assert envelope[APPEND_FIELD] is True
    assert not {ON_CONFLICT_FIELD, CONFLICT_COLUMNS_FIELD, UPDATE_COLUMNS_FIELD, DELETE_FIELD} & envelope.keys()
    assert markers.column("geo_id").to_pylist() == ["00001", "00002"]
    assert markers.column("gone").to_pylist() == [True, True]


async def test_a_whole_run_of_a_versioned_table_deleted_names_its_epoch_and_scope_to_the_broker() -> None:
    hub = _Hub(write_arrow=True)
    await _on_rail(
        hub, lambda collection, conn: collection.delete_prefixes([{"office_key": "sn_NC1"}], conn=conn), version=23
    )
    [body] = [json.loads(data) for subject, data in hub.raw if subject.endswith("tx.delete_prefixes")]
    assert body["scope"] == "office_key"
    assert _fresh(body["epoch"])
    assert body["prefixes"] == [{"office_key": "sn_NC1"}]


class _Changes:
    """a generation source that records each advance's change record."""

    def __init__(self) -> None:
        self.changes: list[EpochChange] = []

    async def current(self, table_name: str) -> str:
        return f"inc:{len(self.changes)}"

    async def advance(self, table_name: str) -> str:
        return f"inc:{len(self.changes) + 1}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        partition: Mapping[str, str] | None = None,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        reason: str | None = None,
    ) -> str:
        token = f"inc:{len(self.changes) + 1}"
        self.changes.append(
            EpochChange(
                table=table_name,
                token=token,
                whole_table=rows is None and not keys_unknown,
                keys_unknown=keys_unknown,
                rows=list(rows) if rows is not None else [],
                partition=dict(partition) if partition else None,
                prefixes=[dict(prefix) for prefix in prefixes] if prefixes else None,
                reason=reason,
            )
        )
        return token


def _run(office_key: str, count: int) -> pa.Table:
    """``count`` rows of one run, the prefix ``office_key``."""
    rows = _table(count)
    return rows.set_column(0, "office_key", pa.array([office_key] * count, pa.large_string()))


async def test_a_run_replaced_in_one_transaction_is_its_marker_then_its_new_rows_stamped_newer() -> None:
    """Flips if a versioned table refuses its appends after its run marker in one transaction, if a row is stamped no
    newer than the marker (the marker would hide it), or if the commit's touched scopes or its one change record leave
    out the marker's scope or the rows'."""
    hub = _Hub(write_arrow=True)
    source = _Changes()
    collection = _collection(_VERSIONED, write_generation=WRITE_GENERATION)
    collection.registry.set_generation_source(source)

    async def step(collection: Any, conn: Any) -> None:
        assert await collection.delete_prefixes([{"office_key": "sn_NC1"}], conn=conn) == 1
        await collection.save_arrow(_run("sn_NC2", 3), conn=conn)
        await collection.save_rows([{"office_key": "sn_NC3", "geo_id": "00001", "votes": 1}], conn=conn)

    await _on_rail(hub, step, collection=collection)
    [marker] = [json.loads(data) for subject, data in hub.raw if subject.endswith("tx.delete_prefixes")]
    (_, arrow_rows, _), (_, python_rows, _) = hub.arrow_requests()
    [arrow_epoch] = set(arrow_rows.column(EPOCH_COLUMN).to_pylist())
    [python_epoch] = set(python_rows.column(EPOCH_COLUMN).to_pylist())
    assert marker["epoch"] < arrow_epoch < python_epoch
    # the marker's scope and the rows' touched in one statement before the COMMIT
    assert _touched(hub) == [["sn_NC1", "sn_NC2", "sn_NC3"]]
    # ONE epoch of the table: the marker's prefix, then each prefix the rows fall in, read again as key ranges
    [change] = source.changes
    assert change.whole_table and change.rows == []
    assert change.prefixes == [{"office_key": "sn_NC1"}, {"office_key": "sn_NC2"}, {"office_key": "sn_NC3"}]


async def test_a_run_marker_after_the_transaction_s_own_rows_of_the_table_is_refused() -> None:
    """Flips if a run marker is written after the transaction appended rows of its table: it would hide them."""
    hub = _Hub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_arrow(_run("sn_NC2", 2), conn=conn)
        await collection.delete_prefixes([{"office_key": "sn_NC2"}], conn=conn)

    with pytest.raises(ValueError, match="would hide\\s+them"):
        await _on_rail(hub, step)
    assert not [subject for subject, _ in hub.raw if subject.endswith("tx.delete_prefixes")]


def _fresh(epoch: int) -> bool:
    """whether an epoch is a fresh stamp of this process's clock (``wall_ms << 15 | logical``): its wall part no more
    than a minute behind the wall clock (the clock never goes back, so it may be ahead), and below the clock's next
    stamp."""
    return epoch_wall_ms(epoch) > wall_clock_ms() - 60_000 and epoch < next_epoch()


async def test_a_commit_on_the_rail_names_the_lowest_epoch_its_transaction_stamped() -> None:
    hub = _Hub(write_arrow=True)
    keys = pa.table({"office_key": ["sn_NC1"], "geo_id": ["00001"]})

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_arrow(_table(2), conn=conn)
        await collection.delete_arrow(keys, conn=conn)

    await _on_rail(hub, step)
    (_, written, _), (_, markers, _) = hub.arrow_requests()
    [commit] = [json.loads(data) for subject, data in hub.raw if subject.endswith("tx.commit")]
    assert commit[COMMIT_S_MIN_FIELD] == written.column(EPOCH_COLUMN)[0].as_py()
    assert commit[COMMIT_S_MIN_FIELD] < markers.column(EPOCH_COLUMN)[0].as_py()


async def test_a_commit_that_stamped_nothing_names_no_s_min() -> None:
    hub = _Hub(write_arrow=True)
    await _on_rail(hub, lambda collection, conn: asyncio.sleep(0))
    [commit] = [json.loads(data) for subject, data in hub.raw if subject.endswith("tx.commit")]
    assert COMMIT_S_MIN_FIELD not in commit


# -- a stamped table: every write stamps its rows live, a delete marks them gone in place, never a DELETE --------------

_STAMPED = TableSchema(
    name="stamped_results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("share", NUMERIC_TYPE, nullable=True, precision=12, scale=4),
        Column("called_at", DATETIMETZ_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True),
        Column("date_updated", DATETIMETZ_TYPE),
    ],
    row_epoch=ROW_STAMPED,
    l1_eviction=TEST_L1_TABLE,
)


async def _stamped_on_rail(hub: _Hub, step: Any) -> Any:
    collection = _collection(_STAMPED)
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(17)
        return await step(collection, conn)


async def test_a_write_of_a_stamped_table_stamps_its_rows_live_so_a_gone_key_comes_back() -> None:
    """Flips if a stamped table's write leaves a key its delete marked gone still gone: the rows carry the flag false
    and the upsert sets it."""
    hub = _Hub(write_arrow=True)
    await _stamped_on_rail(hub, lambda collection, conn: collection.save_arrow(_table(2), conn=conn))
    [(envelope, rows, _size)] = hub.arrow_requests()
    assert rows.column(GONE_COLUMN).to_pylist() == [False, False]
    assert GONE_COLUMN in envelope[UPDATE_COLUMNS_FIELD] and EPOCH_COLUMN in envelope[UPDATE_COLUMNS_FIELD]


@pytest.mark.parametrize("arrow", [False, True])
async def test_a_delete_of_a_stamped_tables_keys_marks_their_rows_gone_in_place_and_deletes_nothing(
    arrow: bool,
) -> None:
    """Flips if a stamped table's delete (by rows or by Arrow keys) sends a DELETE, or is not one keyed UPDATE setting
    the flag and raising the epoch past the delete's stamp."""
    hub = _Hub(write_arrow=True)
    keys = [("sn_NC1", "00001"), ("sn_NC1", "00002")]

    async def step(collection: Any, conn: Any) -> int:
        if arrow:
            table = pa.table({"office_key": [k[0] for k in keys], "geo_id": [k[1] for k in keys]})
            return int(await collection.delete_arrow(table, conn=conn))
        return int(await collection.delete_rows(keys, conn=conn))

    assert await _stamped_on_rail(hub, step) == 2
    assert hub.arrow_requests() == []
    [statement] = hub.statements()
    query = statement["query"]
    assert query.startswith(
        f'UPDATE "stamped_results" SET "{GONE_COLUMN}" = $1, "{EPOCH_COLUMN}" = GREATEST("{EPOCH_COLUMN}" + 1, '
    ), query
    assert "DELETE" not in query and f'NOT "{GONE_COLUMN}"' in query
    params = statement["params"]
    assert params[0] is True and _fresh(int(params[1]))


async def test_an_arrow_delete_of_a_stamped_table_sends_its_keys_as_arrow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if delete_arrow of a stamped table falls back to delete_rows' Python tuples (a tuple a key bound, the store's
    mark_gone of a list of keys) instead of handing the store its Arrow key columns, or marks them otherwise than one
    keyed UPDATE setting the flag and raising the epoch."""
    hub = _Hub(write_arrow=True)

    async def refused(*args: Any, **kwargs: Any) -> int:
        raise AssertionError("delete_arrow of a stamped table went through the tuple path")

    monkeypatch.setattr(schema_backed.SchemaBackedCollection, "delete_rows", refused)
    monkeypatch.setattr(SqlL3Backend, "mark_gone", refused)
    table = pa.table({"office_key": ["sn_NC1", "sn_NC1"], "geo_id": ["00001", "00002"]})

    async def step(collection: Any, conn: Any) -> int:
        return int(await collection.delete_arrow(table, conn=conn))

    assert await _stamped_on_rail(hub, step) == 2
    assert hub.arrow_requests() == []
    [statement] = hub.statements()
    query = statement["query"]
    assert query.startswith(
        f'UPDATE "stamped_results" SET "{GONE_COLUMN}" = $1, "{EPOCH_COLUMN}" = GREATEST("{EPOCH_COLUMN}" + 1, '
    ), query
    assert "DELETE" not in query and f'NOT "{GONE_COLUMN}"' in query
    assert statement["params"][0] is True and _fresh(int(statement["params"][1]))


async def test_rows_written_through_save_rows_are_counted_as_a_slow_path_and_the_door_is_not() -> None:
    site = "schema_backed.save_arrow"
    before, rows = _slow(site), _slow_rows(site)
    await _saved(_Hub(write_arrow=True), _table(3))
    assert _slow(site) == before
    # a copy to a hub without the door: save_rows copies the rows as Arrow again, and only this fallback is slower
    await _saved(_Hub(), _table(3), copy=True)
    assert (_slow(site), _slow_rows(site)) == (before + 1, rows + 3)


async def test_a_fallback_to_the_insert_is_counted_once_where_its_cause_is_known() -> None:
    """Flips if save_arrow's fallback counts its own slow path beside the bulk INSERT's (sql.upsert_many_statement): one
    slow write, counted twice."""
    site, insert = "schema_backed.save_arrow", sql.SLOW_UPSERT_STATEMENT
    before = (_slow(site), _slow(insert), _slow_rows(insert))
    hub = _Hub()
    await _saved(hub, _table(3))
    assert [statement["query"].startswith("INSERT INTO results") for statement in hub.statements()] == [True]
    assert (_slow(site), _slow(insert), _slow_rows(insert)) == (before[0], before[1] + 1, before[2] + 3)


# -- an Arrow write makes no Python object a row past the keys the enrolment takes -----------------------------------

#: the rows of the object-count tests: past where a dict or tuple a row shows plainly above the run's own allocations
_MANY: Final = 50_000

#: the states the many rows fall in: the write's distinct invalidation values
_STATES: Final = ("NC", "GA", "VA")

#: the Python objects a row an Arrow write or delete still makes: its key's value and its enrollment's tuple, which the
#: caller's transaction and the L1 eviction take a key at a time (CallerTransaction.enroll_all,
#: BaseCollection._evict_l1_many_off_loop). Everything else is held to _SLACK, not a count a row
_PER_ROW: Final = 2

#: the allocations a write or delete makes whatever its size: the requests, the transaction, the slices' lists, Arrow's
#: Python wrappers. Measured 2026-12-05: 217 (write) and 44 (delete) past two a row; the old code made 4.86 a row
#: (243,059) writing and 3.00 a row (150,048) deleting
_SLACK: Final = 5_000

_STATED = TableSchema(
    name="stated_results",
    primary_key=("geo_id",),
    columns=[
        Column("geo_id", STRING_TYPE),
        Column("state", STRING_TYPE, nullable=True),
        Column("votes", INT_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True),
        Column("date_updated", DATETIMETZ_TYPE),
    ],
    l1_eviction=TEST_L1_TABLE,
)


def _stated(count: int) -> pa.Table:
    """``count`` rows of one-column keys, each in one of :data:`_STATES` and every seventh in none."""
    return pa.table(
        {
            "geo_id": [f"g{n:07d}" for n in range(count)],
            "state": [None if n % 7 == 0 else _STATES[n % len(_STATES)] for n in range(count)],
            "votes": pa.array(range(count), pa.int64()),
        }
    )


def _blocks() -> int:
    """the interpreter's allocated blocks once garbage is collected: one or more a Python object alive."""
    gc.collect()
    return sys.getallocatedblocks()


async def test_an_arrow_write_makes_one_invalidation_dict_a_distinct_value_never_one_a_row() -> None:
    """Flips if save_arrow turns a row's invalidation columns into a dict of its own (or any Python object a row past
    its key and enrollment): a load of tens of millions of rows held tens of millions of dicts until its commit."""
    collection = _collection(_STATED, invalidation_columns=("state",))
    proxy = _Hub(write_arrow=True).proxy()
    collection.l3_pool = proxy
    rows = _stated(_MANY)
    held: dict[str, int] = {}

    async def settle(keys: Any, *, rows: Any = None) -> None:
        held["blocks"] = _blocks()
        held["keys"] = len(keys)
        held["dicts"] = len({id(row) for row in rows if row is not None})

    collection.invalidate_cache_many = settle
    async with proxy.acquire() as conn, CallerTransaction(conn):
        await collection.save_arrow(_stated(10), conn=conn)  # warmed: a first call's imports and caches
    before = _blocks()
    async with proxy.acquire() as conn, CallerTransaction(conn):
        await collection.save_arrow(rows, conn=conn)
    made = held["blocks"] - before
    assert held["keys"] == _MANY
    assert held["dicts"] == len(_STATES) + 1, held  # each state's, and the stateless rows'
    assert made <= _PER_ROW * _MANY + _SLACK, (made, made / _MANY)


async def test_an_arrow_delete_makes_no_python_object_a_key_past_its_key_and_enrollment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if delete_arrow turns its keys into a tuple each besides the key it enrols (the delta file's markers, read
    as Arrow) or any other Python object a key: measured where the delete records its markers, every key in hand."""
    collection = _collection(_STATED)
    proxy = _Hub(write_arrow=True).proxy()
    collection.l3_pool = proxy
    keys = _stated(_MANY).select(["geo_id"])
    held: dict[str, Any] = {}
    record = CallerTransaction.record_deletes

    def recorded(self: CallerTransaction, of: Any, named: Any, *, scope: Any = None) -> None:
        held["blocks"] = _blocks()
        held["named"] = named
        record(self, of, named, scope=scope)

    monkeypatch.setattr(CallerTransaction, "record_deletes", recorded)
    async with proxy.acquire() as conn, CallerTransaction(conn):
        await collection.delete_arrow(keys.slice(0, 10), conn=conn)  # warmed
    held.clear()
    before = _blocks()
    async with proxy.acquire() as conn, CallerTransaction(conn):
        assert await collection.delete_arrow(keys, conn=conn) == _MANY
    made = held["blocks"] - before
    assert isinstance(held["named"], pa.Table) and held["named"].equals(keys)
    assert made <= _PER_ROW * _MANY + _SLACK, (made, made / _MANY)


def _marked(collection: Any, named: Any) -> pa.Table:
    """the delete markers a delta file makes of ``named`` (the keys the delete recorded)."""
    delta = collection.table_delta()
    delta.deletes(named)
    [(kind, markers)] = delta.segments()
    assert kind == "deleted"
    return markers


def _typed_keys(*key: str) -> TableSchema:
    """a table keyed by ``key`` of :func:`_table`'s columns, keeping delta files."""
    return TableSchema(
        name="typed_keys",
        primary_key=key,
        columns=[
            Column("office_key", STRING_TYPE),
            Column("votes", INT_TYPE),
            Column("called_at", DATETIMETZ_TYPE),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


@pytest.mark.parametrize(
    ("key", "as_arrow"),
    [
        # a large_string and an int32, cast by Arrow as their Python values are typed: recorded as Arrow
        (("office_key", "votes"), True),
        # a naive timestamp, which the rail answers as text, spelled by Python alone: recorded as today's tuples
        (("office_key", "votes", "called_at"), False),
    ],
)
async def test_an_arrow_delete_records_the_markers_delete_rows_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: tuple[str, ...], as_arrow: bool
) -> None:
    """Flips if delete_arrow's keys make other delete markers in its delta file than delete_rows' tuples of them, or are
    recorded as a tuple a key where Arrow's cast types them as Python's values are."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    schema = _typed_keys(*key)
    keys = _table(5).select(list(key))
    recorded: dict[str, Any] = {}
    record = CallerTransaction.record_deletes
    for how in ("delete_rows", "delete_arrow"):

        def keep(self: CallerTransaction, of: Any, named: Any, *, scope: Any = None, how: str = how) -> None:
            recorded[how] = named
            record(self, of, named, scope=scope)

        monkeypatch.setattr(CallerTransaction, "record_deletes", keep)
        collection = _collection(schema)
        proxy = _Hub(write_arrow=True).proxy()
        collection.l3_pool = proxy
        async with proxy.acquire() as conn, CallerTransaction(conn):
            if how == "delete_rows":
                await collection.delete_rows([tuple(row.values()) for row in keys.to_pylist()], conn=conn)
            else:
                await collection.delete_arrow(keys, conn=conn)
    assert isinstance(recorded["delete_arrow"], pa.Table) is as_arrow
    collection = _collection(schema)
    assert _marked(collection, recorded["delete_arrow"]).equals(_marked(collection, recorded["delete_rows"]))


async def test_an_arrow_write_settles_each_row_with_its_own_invalidation_values_nulls_too() -> None:
    """Flips if a row's shared invalidation dict is another row's: each row's columns as save_rows settles them, a null
    state and two columns together included."""
    changed: dict[str, list[Any]] = {}
    for how in ("save_rows", "save_arrow"):
        collection = _collection(_STATED, invalidation_columns=("state", "votes"))
        proxy = _Hub(write_arrow=True).proxy()
        collection.l3_pool = proxy

        async def settle(keys: Any, *, rows: Any = None, how: str = how, collection: Any = collection) -> None:
            changed[how] = [collection.changed_row(key, row).model_dump() for key, row in zip(keys, rows, strict=True)]

        collection.invalidate_cache_many = settle
        rows = _stated(30).set_column(2, "votes", pa.array([n % 4 for n in range(30)], pa.int64()))
        async with proxy.acquire() as conn, CallerTransaction(conn):
            if how == "save_rows":
                await collection.save_rows(rows.to_pylist(), conn=conn)
            else:
                await collection.save_arrow(rows, conn=conn)
    assert changed["save_arrow"] == changed["save_rows"]
    assert changed["save_arrow"][0]["columns"] == {"state": None, "votes": "0"}
