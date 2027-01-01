"""``SqlL3Backend.upsert_many`` on the L3 rail: each batch through the hub's Arrow write door (an Arrow ``l3.tx.copy``
naming the statement the multi-row ``INSERT`` stood for) whenever the hub announced it (``write_arrow``), the
``INSERT`` only where the door is declined, and then counted (``sql.upsert_many_statement``).

Why: the ``INSERT`` of a thousand rows binds up to 32,000 parameters, which the hub's database driver prepares and
encodes on its event loop. Each test drives the store over the proxy against a broker that keeps every request as the
hub receives it, no database.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pytest
from prometheus_client import REGISTRY
from threetears.core.backends import schema_sql
from threetears.core.backends.arrow_copy import (
    APPEND_FIELD,
    CONFLICT_COLUMNS_FIELD,
    COPY_ARROW_FIELD,
    NO_JSON_VECTOR_DOOR,
    ON_CONFLICT_FIELD,
    UPDATE_COLUMNS_FIELD,
    WRITE_ARROW_FIELD,
    copy_rows_arrow,
    split_copy_request,
)
from threetears.core.backends.broker_generation import COMMIT_S_MIN_FIELD, STAMP_S_MIN_FIELD, STAMPS_EPOCH_FIELD
from threetears.core.backends.nats_proxy import CONSTRAINT_VIOLATION_ERROR_CODE, NatsProxyL3Backend
from threetears.core.backends.sql import SLOW_UPSERT_STATEMENT, SqlL3Backend
from threetears.core.collections.generation import WRITE_GENERATION
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    SchemaBackedCollection,
    TableSchema,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, ROW_STAMPED
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import tenant_column
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.nats import Subject

_TX_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000967"))
_WHEN = datetime(2026, 11, 4, 4, 41, 7, tzinfo=UTC)
#: row epochs (``wall_ms << 15 | logical``), constants: a clock read at import is outside any test, and testament then
#: reuses no result of any test in the process
_LOW = (1_798_000_000_000 << 15) + 11
_HIGH = _LOW + 40

#: a page as wide as the widest statement the INSERT bound: 32 columns, the key and 31 more, one an instant
_WIDE = TableSchema(
    name="wide",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("seen_at", DATETIMETZ_TYPE, nullable=True),
        *(Column(f"c{n:02d}", INT_TYPE if n % 2 else STRING_TYPE, nullable=True) for n in range(30)),
    ],
    l1_eviction=TEST_L1_TABLE,
)


def _schema(name: str, on_conflict: str, **more: Any) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("n", INT_TYPE, nullable=True)],
        on_conflict=on_conflict,  # type: ignore[arg-type]
        l1_eviction=TEST_L1_TABLE,
        **more,
    )


_KEPT = _schema("kept", "ignore")
_ONCE = _schema("once", "raise")

#: a stamped table (ROW_STAMPED): one row a key, updated in place, its epoch rising
_RUNS = TableSchema(
    name="runs",
    primary_key="run_id",
    columns=[Column("run_id", STRING_TYPE), Column("state", STRING_TYPE, nullable=True)],
    row_epoch=ROW_STAMPED,
    l1_eviction=TEST_L1_TABLE,
)

_DOCS = TableSchema(
    name="docs",
    primary_key="id",
    columns=[Column("id", STRING_TYPE), Column("doc", JSONB_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
)

#: a table whose tenant column a write may change in place: its upsert records the move in its own SET terms
_WIDGETS = TableSchema(
    name="moving_widgets",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("customer_id", UUID_TYPE, nullable=True),
        Column("label", STRING_TYPE),
        Column("rows", BIGINT_TYPE),
        Column("date_updated", DATETIMETZ_TYPE),
    ],
    cas_column="date_updated",
    tenancy=tenant_column("customer_id"),
    row_epoch=ROW_STAMPED,
    write_generation=WRITE_GENERATION,
    moveable=("customer_id",),
    l1_eviction=Declared(Policy.EVICTABLE, "a test's stamped table whose tenant moves"),
)


def _slow(site: str) -> int:
    return int(REGISTRY.get_sample_value("threetears_slow_path_total", {"site": site}) or 0)


class _Hub:
    """the bus a proxy sends on: keeps each request (an Arrow copy's envelope and rows), answers ``tx.begin`` with
    ``begin``, each copy with ``counted`` of its rows (all of them by default), anything else with one row."""

    def __init__(self, *, door: bool = True, counted: Callable[[int], int] = lambda rows: rows) -> None:
        self.begin: dict[str, Any] = {"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True}
        if door:
            self.begin[WRITE_ARROW_FIELD] = True
        self.counted = counted
        self.fail_copy: dict[str, Any] | None = None
        self.sent: list[tuple[str, dict[str, Any], pa.Table | None]] = []

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        framed = split_copy_request(payload)
        rows = None
        if framed is not None:
            envelope, offset = framed
            body = json.loads(bytes(envelope))
            rows = pa_ipc.open_stream(payload[offset:]).read_all()
        else:
            body = json.loads(payload)
        self.sent.append((subject.path, body, rows))
        reply: dict[str, Any] = {"success": True, "row_count": 1}
        if subject.path.endswith("tx.begin"):
            reply = self.begin
        elif subject.path.endswith("tx.copy"):
            if self.fail_copy is not None:
                reply = self.fail_copy
            else:
                reply = {"success": True, "row_count": self.counted(rows.num_rows if rows is not None else 0)}
        return json.dumps(reply).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = AsyncMock(side_effect=self.request_raw)
        nats.max_payload = 64 * 1024 * 1024
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-123", identity_token=lambda: "token"
        )

    def copies(self) -> list[tuple[dict[str, Any], pa.Table | None]]:
        return [(body, rows) for subject, body, rows in self.sent if subject.endswith("tx.copy")]

    def statements(self) -> list[dict[str, Any]]:
        return [body for _subject, body, _rows in self.sent if "query" in body]


def _store(proxy: NatsProxyL3Backend) -> SqlL3Backend:
    store = SqlL3Backend(proxy)
    for schema in (_WIDE, _KEPT, _ONCE, _RUNS, _DOCS, _WIDGETS):
        store.register_schema(schema.name, schema)
    return store


def _wide_rows(count: int) -> list[dict[str, Any]]:
    # keys descending, so an order by key would show
    return [
        {
            "id": f"k{n:05d}",
            "seen_at": _WHEN + timedelta(seconds=n),
            **{f"c{c:02d}": (n + c if c % 2 else f"v{n}-{c}") for c in range(30)},
        }
        for n in range(count - 1, -1, -1)
    ]


async def _upserted(hub: _Hub, table: str, rows: list[dict[str, Any]], *, max_rows: int = 1000) -> int:
    proxy = hub.proxy()
    async with proxy.transaction() as conn:
        written: int = await _store(proxy).upsert_many(
            table, rows, max_rows=max_rows, max_bytes=SchemaBackedCollection.BULK_MAX_BYTES, conn=conn
        )
    return written


async def test_a_thousand_rows_of_32_columns_go_through_the_door_and_never_as_a_statement() -> None:
    hub = _Hub()
    assert await _upserted(hub, "wide", _wide_rows(1000)) == 1000
    assert hub.statements() == []
    copies = hub.copies()
    assert copies
    assert sum(rows.num_rows for _body, rows in copies if rows is not None) == 1000
    for body, rows in copies:
        assert rows is not None
        assert body[ON_CONFLICT_FIELD] == "update"
        assert body[CONFLICT_COLUMNS_FIELD] == ["id"]
        assert body[UPDATE_COLUMNS_FIELD] == [column.name for column in _WIDE.columns[1:]]
        assert body["columns"] == [column.name for column in _WIDE.columns]


async def test_an_ignoring_table_sends_do_nothing_and_answers_the_rows_the_hub_counted() -> None:
    # 10 of the 1,000 keys already held: DO NOTHING leaves them, and the count is the rows written, as the INSERT's
    # own command tag ("INSERT 0 990") counts them
    hub = _Hub(counted=lambda rows: rows - 10)
    rows = [{"id": f"k{n:04d}", "n": n} for n in range(1000)]
    assert await _upserted(hub, "kept", rows) == 990
    [(body, _rows)] = hub.copies()
    assert body[ON_CONFLICT_FIELD] == "update"
    assert body[CONFLICT_COLUMNS_FIELD] == ["id"]
    assert body[UPDATE_COLUMNS_FIELD] == []
    assert hub.statements() == []


async def test_a_raising_table_sends_a_plain_copy() -> None:
    hub = _Hub()
    await _upserted(hub, "once", [{"id": "a", "n": 1}, {"id": "b", "n": 2}])
    [(body, _rows)] = hub.copies()
    assert not {ON_CONFLICT_FIELD, CONFLICT_COLUMNS_FIELD, UPDATE_COLUMNS_FIELD, APPEND_FIELD} & body.keys()
    assert hub.statements() == []


async def test_a_stamped_table_updates_its_epoch_and_names_the_rows_lowest_stamp() -> None:
    hub = _Hub()
    rows = [{"run_id": f"r{i}", "state": "NC", EPOCH_COLUMN: epoch} for i, epoch in enumerate((_HIGH, _LOW, _HIGH))]
    await _upserted(hub, "runs", rows)
    [(body, sent)] = hub.copies()
    # the hub writes the epoch as GREATEST(<table>.epoch + 1, EXCLUDED.epoch) for a request whose rows stamp
    assert body[UPDATE_COLUMNS_FIELD] == ["state", EPOCH_COLUMN]
    assert (body[STAMPS_EPOCH_FIELD], body[STAMP_S_MIN_FIELD]) == (True, _LOW)
    assert sent is not None and sent.column(EPOCH_COLUMN).to_pylist() == [_HIGH, _LOW, _HIGH]


async def test_the_callers_row_order_is_kept() -> None:
    hub = _Hub()
    rows = _wide_rows(40)
    await _upserted(hub, "wide", rows, max_rows=15)
    sent = [key for _body, table in hub.copies() if table is not None for key in table.column("id").to_pylist()]
    assert sent == [row["id"] for row in rows]
    assert sent != sorted(sent)


@pytest.mark.parametrize(
    ("table", "rows", "why"),
    [
        # a hub that announced no write_arrow_json_vector (test_json_vector_door.py: one that did takes it)
        pytest.param("docs", [{"id": "a", "doc": {"k": 1}}], "a jsonb column", id="jsonb-without-json-vector"),
        pytest.param(
            "moving_widgets",
            [
                {
                    "id": "w1",
                    "customer_id": "0193a2b4-0000-7000-8000-00000000000a",
                    "label": "x",
                    "rows": 1,
                    "date_updated": _WHEN,
                    EPOCH_COLUMN: _LOW,
                }
            ],
            "a tenant move",
            id="tenant-move",
        ),
    ],
)
async def test_a_write_the_door_declines_is_the_insert_and_counts_the_slow_path(
    table: str, rows: list[dict[str, Any]], why: str
) -> None:
    del why
    hub = _Hub()
    before = _slow(SLOW_UPSERT_STATEMENT)
    await _upserted(hub, table, rows)
    assert hub.copies() == []
    # a tenant move's INSERT is wrapped in the statement appending its moves (with_moves_appended)
    [statement] = [body for body in hub.statements() if f"INSERT INTO {table} (" in body["query"]]
    assert "VALUES ($1" in statement["query"]
    assert _slow(SLOW_UPSERT_STATEMENT) == before + 1


async def test_a_hub_without_the_door_gets_today_s_insert_counted() -> None:
    hub = _Hub(door=False)
    before = _slow(SLOW_UPSERT_STATEMENT)
    assert await _upserted(hub, "kept", [{"id": "a", "n": 1}]) == 1
    assert hub.copies() == []
    [statement] = hub.statements()
    assert statement["query"].startswith("INSERT INTO kept")
    assert not {ON_CONFLICT_FIELD, CONFLICT_COLUMNS_FIELD, UPDATE_COLUMNS_FIELD} & statement.keys()
    assert _slow(SLOW_UPSERT_STATEMENT) == before + 1


def _subjects(hub: _Hub) -> list[str]:
    return [subject.rpartition(".")[2] if ".tx." in subject else "query" for subject, _body, _rows in hub.sent]


async def _upserted_alone(hub: _Hub, table: str, rows: list[dict[str, Any]], *, max_rows: int = 1000) -> int:
    """``upsert_many`` handed no transaction, as the L2-first saver (``save_many_to_store``) calls it."""
    written: int = await _store(hub.proxy()).upsert_many(
        table, rows, max_rows=max_rows, max_bytes=SchemaBackedCollection.BULK_MAX_BYTES
    )
    return written


async def test_a_write_outside_a_transaction_goes_through_the_door_in_one_transaction_of_its_own() -> None:
    # Pace 2026-12-03: a big write sent with no transaction around it goes through the bulk door too
    hub = _Hub()
    before = _slow(SLOW_UPSERT_STATEMENT)
    rows = [{"id": f"k{n:04d}", "n": n} for n in range(2500)]
    assert await _upserted_alone(hub, "kept", rows) == 2500
    assert hub.statements() == []
    assert _subjects(hub) == ["begin", "copy", "copy", "copy", "commit"]
    assert [table.num_rows for _body, table in hub.copies() if table is not None] == [1000, 1000, 500]
    assert {body["tx_id"] for body, _rows in hub.copies()} == {_TX_ID}
    assert _slow(SLOW_UPSERT_STATEMENT) == before


async def test_a_stamped_write_outside_a_transaction_commits_naming_its_lowest_stamp() -> None:
    # the hub marks a transaction whose requests stamp, and refuses its commit unless it names its lowest stamp
    hub = _Hub()
    rows = [{"run_id": f"r{i}", "state": "NC", EPOCH_COLUMN: epoch} for i, epoch in enumerate((_HIGH, _LOW, _HIGH))]
    await _upserted_alone(hub, "runs", rows)
    [commit] = [body for subject, body, _rows in hub.sent if subject.endswith("tx.commit")]
    assert commit[COMMIT_S_MIN_FIELD] == _LOW
    [(copy, _sent)] = hub.copies()
    assert (copy[STAMPS_EPOCH_FIELD], copy[STAMP_S_MIN_FIELD]) == (True, _LOW)


async def test_a_failed_write_outside_a_transaction_rolls_its_own_back_and_lands_nothing() -> None:
    hub = _Hub()
    hub.fail_copy = {
        "success": False,
        "error_code": CONSTRAINT_VIOLATION_ERROR_CODE,
        "error_message": 'duplicate key value violates unique constraint "once_pkey"',
        "sqlstate": "23505",
        "constraint_name": "once_pkey",
        "table_name": "once",
    }
    with pytest.raises(asyncpg.UniqueViolationError):
        await _upserted_alone(hub, "once", [{"id": "a", "n": 1}])
    assert _subjects(hub) == ["begin", "copy", "rollback"]


async def test_a_write_outside_a_transaction_to_a_hub_without_the_door_is_the_insert_in_its_own_counted() -> None:
    hub = _Hub(door=False)
    before = _slow(SLOW_UPSERT_STATEMENT)
    assert await _upserted_alone(hub, "kept", [{"id": "a", "n": 1}]) == 1
    assert _subjects(hub) == ["begin", "execute", "commit"]
    [statement] = hub.statements()
    assert statement["query"].startswith("INSERT INTO kept") and statement["tx_id"] == _TX_ID
    assert _slow(SLOW_UPSERT_STATEMENT) == before + 1


async def test_a_write_outside_a_transaction_the_door_declines_opens_none_and_is_the_insert_counted() -> None:
    # a tenant move is declined whatever the hub announces: no transaction is opened for it
    hub = _Hub()
    before = _slow(SLOW_UPSERT_STATEMENT)
    row = {
        "id": "w1",
        "customer_id": "0193a2b4-0000-7000-8000-00000000000a",
        "label": "x",
        "rows": 1,
        "date_updated": _WHEN,
        EPOCH_COLUMN: _LOW,
    }
    await _upserted_alone(hub, "moving_widgets", [row])
    assert "begin" not in _subjects(hub) and hub.copies() == []
    [statement] = [body for body in hub.statements() if "INSERT INTO moving_widgets (" in body["query"]]
    assert "tx_id" not in statement
    assert _slow(SLOW_UPSERT_STATEMENT) == before + 1


async def test_a_jsonb_write_outside_a_transaction_opens_its_own_and_is_the_insert_counted_to_a_hub_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # whether the hub carries a jsonb column is in its tx.begin reply alone (write_arrow_json_vector): the write opens
    # its own transaction to hear it; this hub says nothing of it, so the INSERT goes inside, counted with that reason
    reasons: list[tuple[str, str]] = []
    monkeypatch.setattr("threetears.core.backends.sql.slow_path", lambda site, rows, why: reasons.append((site, why)))
    hub = _Hub()
    assert await _upserted_alone(hub, "docs", [{"id": "a", "doc": {"k": 1}}]) == 1
    assert _subjects(hub) == ["begin", "execute", "commit"]
    [statement] = hub.statements()
    assert statement["query"].startswith("INSERT INTO docs") and statement["tx_id"] == _TX_ID
    assert reasons == [(SLOW_UPSERT_STATEMENT, NO_JSON_VECTOR_DOOR)]


async def test_one_row_whose_arrow_alone_is_past_the_budget_goes_as_the_insert_counted() -> None:
    hub = _Hub()
    # a hub whose announced request cap leaves no room for any row's Arrow beside the envelope
    hub.begin["max_request_bytes"] = 1024
    before = _slow(SLOW_UPSERT_STATEMENT)
    assert await _upserted(hub, "kept", [{"id": "a", "n": 1}, {"id": "b", "n": 2}]) == 2
    assert hub.copies() == []
    # halved until one row remains, each row then its INSERT, in the caller's order
    statements = hub.statements()
    assert all(statement["query"].startswith("INSERT INTO kept") for statement in statements)
    assert [param for statement in statements for param in statement["params"]] == ["a", 1, "b", 2]
    assert _slow(SLOW_UPSERT_STATEMENT) == before + len(statements)


async def test_a_batch_whose_arrow_is_past_the_budget_is_halved_through_the_door() -> None:
    rows = [{"id": f"k{n:04d}", "n": n} for n in range(399, -1, -1)]
    records = [(row["id"], row["n"]) for row in rows]
    whole = len(copy_rows_arrow(["id", "n"], records).ipc)
    half = max(len(copy_rows_arrow(["id", "n"], part).ipc) for part in (records[:200], records[200:]))
    assert half < whole
    hub = _Hub()
    # room for half the rows' Arrow beside the envelope's allowance, not for all of them
    hub.begin["max_request_bytes"] = 64 * 1024 + half
    before = _slow(SLOW_UPSERT_STATEMENT)
    assert await _upserted(hub, "kept", rows) == 400
    assert hub.statements() == []
    sent = [table for _body, table in hub.copies() if table is not None]
    assert [table.num_rows for table in sent] == [200, 200]
    assert [key for table in sent for key in table.column("id").to_pylist()] == [row["id"] for row in rows]
    assert _slow(SLOW_UPSERT_STATEMENT) == before


async def test_a_raising_tables_plain_copy_past_the_budget_is_halved_through_the_door_never_json() -> None:
    # the one halving of every door write: a plain copy's as an upsert's, never the JSON copy nor the INSERT
    rows = [{"id": f"k{n:04d}", "n": n} for n in range(399, -1, -1)]
    records = [(row["id"], row["n"]) for row in rows]
    whole = len(copy_rows_arrow(["id", "n"], records).ipc)
    half = max(len(copy_rows_arrow(["id", "n"], part).ipc) for part in (records[:200], records[200:]))
    assert half < whole
    hub = _Hub()
    hub.begin["max_request_bytes"] = 64 * 1024 + half
    before = (_slow(SLOW_UPSERT_STATEMENT), _slow("nats_proxy.copy_json"))
    assert await _upserted(hub, "once", rows) == 400
    assert hub.statements() == []
    sent = [table for _body, table in hub.copies()]
    assert all(table is not None for table in sent)
    assert [table.num_rows for table in sent if table is not None] == [200, 200]
    assert (_slow(SLOW_UPSERT_STATEMENT), _slow("nats_proxy.copy_json")) == before


async def test_the_rows_become_arrow_off_the_loop_and_the_loop_converts_no_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: dict[str, set[int]] = {"arrow": set(), "value": set(), "params": set()}

    def watched(name: str, function: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            threads[name].add(threading.get_ident())
            return function(*args, **kwargs)

        return call

    backends = "threetears.core.backends"
    monkeypatch.setattr(f"{backends}.nats_proxy.copy_rows_arrow", watched("arrow", copy_rows_arrow))
    monkeypatch.setattr(f"{backends}.arrow_copy.transport_param", watched("value", schema_sql.transport_param))
    monkeypatch.setattr(f"{backends}.nats_proxy.transport_param", watched("value", schema_sql.transport_param))
    monkeypatch.setattr(schema_sql, "build_insert_params", watched("params", schema_sql.build_insert_params))
    hub = _Hub()
    await _upserted(hub, "wide", _wide_rows(300))
    loop = threading.get_ident()
    assert hub.statements() == []
    # the instant column is converted value by value, on the copy build thread
    assert threads["arrow"] and threads["value"] and threads["params"]
    assert loop not in threads["arrow"] | threads["value"] | threads["params"]


async def test_a_failed_copy_raises_what_the_insert_raised_and_is_not_sent_again() -> None:
    violation = {
        "success": False,
        "error_code": CONSTRAINT_VIOLATION_ERROR_CODE,
        "error_message": 'duplicate key value violates unique constraint "once_pkey"',
        "sqlstate": "23505",
        "constraint_name": "once_pkey",
        "table_name": "once",
    }
    hub = _Hub()
    hub.fail_copy = violation
    with pytest.raises(asyncpg.UniqueViolationError) as raised:
        await _upserted(hub, "once", [{"id": "a", "n": 1}])
    assert raised.value.constraint_name == "once_pkey"
    assert len(hub.copies()) == 1
    assert hub.statements() == []
