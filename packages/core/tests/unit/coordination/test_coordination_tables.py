"""the coordination tables, their migration, the shared collection, the flusher and the sweep.

What this pins:

- the migration creates exactly what the collections declare, so a consumer's table cannot drift
  from the table its collection reads;
- one collection per table per registry, however many primitives are built over it;
- a write-behind buffer is drained without anyone calling ``flush_pending``, and again on close;
- the sweep deletes only expired rows, in bounded batches, at most once per interval.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.l2_order import L2_ORDER_FLOOR, l2_order_of
from threetears.core.collections.flush import WriteBuffer
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import BIGINT_TYPE, BOOL_TYPE, BYTES_TYPE, INT_TYPE, STRING_TYPE
from threetears.core.config import DefaultCoreConfig
from threetears.core.coordination.flusher import PeriodicFlusher
from threetears.core.coordination.migrations import PACKAGE_NAME, register
from threetears.core.coordination.revocation import RedemptionLedger
from threetears.core.coordination.migrations.v001_create_coordination_tables import create_coordination_tables
from threetears.core.coordination.migrations.v002_add_l2_order_columns import add_l2_order_columns
from threetears.core.coordination.migrations.v003_create_collection_write_marks import (
    create_collection_write_marks,
)
from threetears.core.coordination.migrations.v004_index_write_marks_by_table import index_write_marks_by_table
from threetears.core.coordination.migrations.v006_drop_write_mark_triggers import drop_write_mark_triggers
from threetears.core.coordination.migrations.v005_range_expiry_indexes import range_expiry_indexes
from threetears.core.coordination.migrations.v007_revocations_carry_their_epoch import revocations_carry_their_epoch
from threetears.core.coordination.migrations.v008_drop_collection_write_marks import drop_collection_write_marks
from threetears.core.coordination.migrations.v009_create_ledger_tables import create_ledger_tables
from threetears.core.coordination.ledger_tables import LEDGER_TABLE_SCHEMAS
from threetears.core.coordination.tables import (
    COORDINATION_TABLE_SCHEMAS,
    CoordinationClaimsCollection,
    CoordinationCountersCollection,
    CoordinationRedemptionsCollection,
    CoordinationRevocationsCollection,
    coordination_collection,
    table_def_for,
)
from threetears.core.data.migrations import MigrationRunner, MigrationScope
from threetears.core.data.migrations.stamp_tables import StampingTable, bucket_statements
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeNatsClient


#: the table coordination v007 stamps, its key as declared at v007 (frozen: a later change of its key is its own
#: migration)
STAMPED_TABLES = (
    StampingTable("coordination_revocations", (("purpose", "text"), ("key", "text")), tenancy=("schema", None)),
)


def _running_flush_loops() -> list[asyncio.Task[Any]]:
    """the write-behind flush loops live on the running event loop.

    A flush loop is a background task named ``coordination-flush``; whether one is running is
    observable on the loop itself, which is where a leaked one would keep running.

    :return: every unfinished flush-loop task
    :rtype: list[asyncio.Task[Any]]
    """
    return [task for task in asyncio.all_tasks() if task.get_name() == "coordination-flush" and not task.done()]


class _ForeignCollection:
    """some other collection a consumer registered under a coordination table's name."""

    def __init__(self, table_name: str) -> None:
        self.table_name = table_name


class _RecordingStore:
    """a DataStore that records the DDL it is given."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, sql: str, *params: Any) -> str:
        del params
        self.statements.append(" ".join(sql.split()))
        return "CREATE TABLE"


#: an order a row already carries, which the backfill leaves alone
_ORDERED_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


class _BackfillStore:
    """a migration's DataStore over held rows: records every statement, answers a keyset page's first read with a
    table's rows (fewer than a page, so the read ends there)."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *params: Any) -> str:
        self.statements.append((" ".join(sql.split()), params))
        return "UPDATE 1" if sql.startswith("UPDATE") else "ALTER TABLE"

    async def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append((" ".join(sql.split()), params))
        return next((rows for table, rows in self.rows.items() if f" FROM {table} " in sql), [])


class _SweepStore:
    """an L3 backend that answers the sweep's DELETE (its page's keys, as ``RETURNING`` names them) and remembers how
    it was called."""

    def __init__(self, deleted: int = 0) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.deleted = deleted

    async def execute(self, query: str, *params: Any, namespace: str | None = None) -> str:
        del namespace
        self.calls.append((" ".join(query.split()), params))
        return f"DELETE {self.deleted}"

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.calls.append((" ".join(query.split()), params))
        return [{"purpose": "p", "key": f"k{n}"} for n in range(self.deleted)]


# parity-with: threetears.core.collections.generation.GenerationSource
class _FakeGenerations:
    def __init__(self) -> None:
        self.count = 0

    async def current(self, table_name: str) -> str:
        del table_name
        return f"i:{self.count}"

    async def advance(self, table_name: str) -> str:
        del table_name
        self.count += 1
        return f"i:{self.count}"


class _Nats(FakeNatsClient):
    """the shared collections bucket, with no listener subscribed in these tests."""


class _RowStore:
    """an in-process L3 that stores rows, for the tier round-trips."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    async def fetch_one(self, table: str, pk: dict[str, Any], *, conn: Any = None) -> dict[str, Any] | None:
        del table, conn
        row = self.rows.get((pk["purpose"], pk["key"]))
        return dict(row) if row is not None else None

    async def upsert(self, table: str, data: dict[str, Any], **kwargs: Any) -> int:
        del table, kwargs
        self.rows[(data["purpose"], data["key"])] = dict(data)
        return 1

    async def upsert_ordered(self, table: str, data: dict[str, Any], *, conn: Any = None) -> int:
        # the conditional write the SQL backend generates: land only over an older stored order.
        del conn
        stored = self.rows.get((data["purpose"], data["key"]))
        stored_order = None if stored is None else l2_order_of(stored)
        incoming = l2_order_of(data)
        if stored_order is not None and incoming is not None and stored_order >= incoming:
            return 0
        return await self.upsert(table, data)

    async def delete(self, table: str, pk: dict[str, Any], *, conn: Any = None) -> None:
        del table, conn
        self.rows.pop((pk["purpose"], pk["key"]), None)

    async def scan(self, table: str, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        del table, filters
        return [dict(row) for row in self.rows.values()]

    async def execute(self, query: str, *params: Any, namespace: str | None = None) -> str:
        del query, params, namespace
        return "DELETE 0"

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        """the expiry sweep's page (``keyed.delete_before``), which deletes nothing here: no key returned."""
        del query, params
        return []


def _registry(*, l3: Any = None, l2: Any = None) -> CollectionRegistry:
    l1 = SQLiteBackend(db_name=f"coord_{uuid.uuid4().hex[:8]}")
    registry = CollectionRegistry()
    registry.configure(
        l1_backend=l1,
        l2_client=l2,
        l3_pool=l3,
        kv_key_scope="coord-principal" if l2 is not None else None,
    )
    # the revocations table caches absences, so any registry with L3 needs a generation source.
    # In production that is threetears.epoch's; a consumer with L3 and no epoch access cannot run
    # that table, which is why the refusal is at construction.
    registry.set_generation_source(_FakeGenerations())
    return registry


def _split_top_level(body: str) -> list[str]:
    """split a CREATE TABLE body on its top-level commas, so ``PRIMARY KEY (a, b)`` stays whole."""
    parts: list[str] = []
    buffer: list[str] = []
    depth = 0
    for char in body:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(buffer))
            buffer = []
        else:
            buffer.append(char)
    if buffer:
        parts.append("".join(buffer))
    return parts


def _config() -> DefaultCoreConfig:
    return DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")


class TestTheMigrationMatchesTheDeclaredSchemas:
    @pytest.mark.asyncio
    async def test_every_declared_table_and_index_is_created(self) -> None:
        store = _RecordingStore()
        await create_coordination_tables(store)  # type: ignore[arg-type]
        # a stamped table's restore index is v007's: its bucket is a generated column v001's DDL definition cannot
        # carry, so v007 adds the bucket, the index and its declaration, to a table v001 just created as to an older one
        restore = [statement for table in STAMPED_TABLES for statement in bucket_statements(table, yugabyte=False)]
        created = " | ".join([*store.statements, *restore])
        for schema in COORDINATION_TABLE_SCHEMAS:
            assert f"CREATE TABLE IF NOT EXISTS {schema.name}" in created
            for index in schema.indexes:
                assert index.name in created, f"{schema.name}: index {index.name} was never created"

    @pytest.mark.asyncio
    async def test_each_created_table_is_exactly_what_its_schema_declares(self) -> None:
        # asserted statement-for-statement, not by substring: the renderer's type map, its
        # nullability rule and the composite key are what a consumer's table is made of, and a
        # "column name appears somewhere" check passes on all three being wrong.
        store = _RecordingStore()
        await create_coordination_tables(store)  # type: ignore[arg-type]
        creates = [s for s in store.statements if s.startswith("CREATE TABLE")]
        assert len(creates) == len(COORDINATION_TABLE_SCHEMAS), "a declared table was not created"
        for schema, statement in zip(COORDINATION_TABLE_SCHEMAS, creates, strict=True):
            body = statement.split("(", 1)[1].rsplit(")", 1)[0]
            rendered = [part.strip() for part in _split_top_level(body)]
            pk_clause = [part for part in rendered if part.upper().startswith("PRIMARY KEY")]
            assert pk_clause == ["PRIMARY KEY (purpose, key)"], f"{schema.name}: wrong primary key"
            declared = {
                column.name: (
                    "TEXT"
                    if column.column_type == STRING_TYPE
                    else "INTEGER"
                    if column.column_type == INT_TYPE
                    else "BYTEA"
                    if column.column_type == BYTES_TYPE
                    else "BIGINT"
                    if column.column_type == BIGINT_TYPE
                    else "BOOLEAN"
                    if column.column_type == BOOL_TYPE
                    else "TIMESTAMPTZ"
                )
                for column in schema.columns
            }
            columns = {part.split(" ", 1)[0]: part.split(" ", 1)[1] for part in rendered if part not in pk_clause}
            assert set(columns) == set(declared), f"{schema.name}: rendered columns differ from the declaration"
            for name, sql in columns.items():
                assert sql.startswith(declared[name]), f"{schema.name}.{name}: rendered as {sql!r}"
                # the key columns carry the table's identity and can never be NULL; everything
                # else follows its own declaration.
                if name in {"purpose", "key"}:
                    assert "NOT NULL" in sql, f"{schema.name}.{name}: a key column may not be nullable"

    def test_the_primary_key_is_purpose_and_key_on_every_table(self) -> None:
        # the purpose column is what a bucket name used to be; without it in the key, two throttles
        # in one process would share rows.
        for schema in COORDINATION_TABLE_SCHEMAS:
            assert schema.primary_key == ("purpose", "key")
            pk_columns = [c for c in table_def_for(schema).columns if c.primary_key]
            assert [c.name for c in pk_columns] == ["purpose", "key"]
            assert all(not c.nullable for c in pk_columns)

    def test_it_registers_as_one_package_at_the_scope_the_consumer_asks_for(self) -> None:
        platform_runner = MigrationRunner()
        assert register(platform_runner).scope is MigrationScope.PLATFORM
        agent_runner = MigrationRunner()
        # scriob re-registers 3tears platform packages at agent scope; the tables are the same.
        assert register(agent_runner, scope=MigrationScope.AGENT).scope is MigrationScope.AGENT
        assert register(MigrationRunner()).name == PACKAGE_NAME

    def test_v002_adds_the_order_columns_and_is_registered_after_v001(self) -> None:
        versions = register(MigrationRunner()).versions
        assert versions == {
            1: create_coordination_tables,
            2: add_l2_order_columns,
            3: create_collection_write_marks,
            4: index_write_marks_by_table,
            5: range_expiry_indexes,
            6: drop_write_mark_triggers,
            7: revocations_carry_their_epoch,
            8: drop_collection_write_marks,
            9: create_ledger_tables,
        }

    @pytest.mark.asyncio
    async def test_v009_creates_exactly_the_ledger_tables_with_their_order_columns(self) -> None:
        # the ledger tables are compare-and-swap tables v002 never alters, so v009 must create them
        # with the order columns already in place, and touch nothing v001 created.
        store = _RecordingStore()
        await create_ledger_tables(store)  # type: ignore[arg-type]
        creates = [s for s in store.statements if s.startswith("CREATE TABLE")]
        assert [statement.split()[5] for statement in creates] == [schema.name for schema in LEDGER_TABLE_SCHEMAS]
        assert {schema.name for schema in LEDGER_TABLE_SCHEMAS} == {
            "coordination_ledger_accounts",
            "coordination_documents",
        }
        for statement in creates:
            assert "l2_epoch TIMESTAMPTZ" in statement and "l2_revision BIGINT" in statement, statement
            assert "PRIMARY KEY (purpose, key)" in statement, statement
        for schema in COORDINATION_TABLE_SCHEMAS:
            assert not [s for s in store.statements if f" {schema.name} " in f"{s} "], (
                f"v009 touched {schema.name}, which v001 creates"
            )

    @pytest.mark.asyncio
    async def test_v002_never_names_a_ledger_table(self) -> None:
        # an install applying v002 before v009 has no ledger tables yet; an ALTER naming one would fail.
        store = _BackfillStore({})
        await add_l2_order_columns(store)  # type: ignore[arg-type]
        for schema in LEDGER_TABLE_SCHEMAS:
            assert not [s for s, _ in store.statements if schema.name in s], f"v002 altered {schema.name}"

    @pytest.mark.asyncio
    async def test_every_expiry_index_is_range_sharded_on_expires_at(self) -> None:
        # YugabyteDB hashes an index's first column unless it is declared ASC; a hashed index answers no range,
        # and the sweep reads expires_at < $1
        store = _RecordingStore()
        await create_coordination_tables(store)  # type: ignore[arg-type]
        for schema in COORDINATION_TABLE_SCHEMAS:
            assert (
                f"CREATE INDEX IF NOT EXISTS idx_{schema.name}_expiry_range ON {schema.name} (expires_at ASC)"
                in store.statements
            ), store.statements

    @pytest.mark.asyncio
    async def test_v005_builds_each_range_expiry_index_before_it_drops_the_hashed_one(self) -> None:
        # built beside: the sweep always has an index to read
        store = _RecordingStore()
        await range_expiry_indexes(store)  # type: ignore[arg-type]
        for schema in COORDINATION_TABLE_SCHEMAS:
            build = store.statements.index(
                f"CREATE INDEX IF NOT EXISTS idx_{schema.name}_expiry_range ON {schema.name} (expires_at ASC)"
            )
            drop = store.statements.index(f"DROP INDEX IF EXISTS idx_{schema.name}_expiry")
            assert build < drop, store.statements

    @pytest.mark.asyncio
    async def test_v002_adds_both_columns_then_backfills_each_compare_and_swap_table_by_key(self) -> None:
        # one statement per execute, DDL before DML: YugabyteDB runs neither mixed into the other. The backfill reads
        # the rows a page at a time by key and writes the floor into the ones carrying no order by their keys: never
        # one UPDATE of every row.
        store = _BackfillStore(
            {
                "coordination_counters": [
                    {"purpose": "login", "key": "ip-1", "l2_epoch": None, "l2_revision": None},
                    {"purpose": "login", "key": "ip-2", "l2_epoch": _ORDERED_EPOCH, "l2_revision": 3},
                ]
            }
        )
        await add_l2_order_columns(store)  # type: ignore[arg-type]
        for table in ("coordination_counters", "coordination_claims", "coordination_redemptions"):
            statements = [s for s, _ in store.statements if f" {table} " in f"{s} " or f'"{table}"' in s]
            assert statements[:3] == [
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS l2_epoch TIMESTAMPTZ",
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS l2_revision BIGINT",
                f'SELECT "purpose", "key", "l2_epoch", "l2_revision" FROM {table} ORDER BY "purpose", "key" LIMIT 501',
            ], f"{table}: wrong v002 statements"
            assert not [s for s in statements if s.startswith("UPDATE") and "unnest" not in s], (
                f"{table}: an UPDATE named no key"
            )
        writes = [(s, p) for s, p in store.statements if s.startswith("UPDATE")]
        assert writes == [
            (
                'UPDATE "coordination_counters" SET "l2_epoch" = $1, "l2_revision" = $2 '
                'WHERE ("purpose", "key") IN (SELECT unnest($3::text[]), unnest($4::text[]))',
                (L2_ORDER_FLOOR.epoch, 0, ["login"], ["ip-1"]),
            )
        ], "only the row carrying no order is written, by its key"
        assert not [s for s, _ in store.statements if "coordination_revocations" in s], (
            "v002 touched a table nothing compare-and-swaps"
        )


class TestTheSharedCollection:
    def test_many_primitives_over_one_table_share_one_collection(self) -> None:
        # identity-edge builds seven route throttles in one process; the registry keys collections
        # by table, so seven collections would leave it holding only the last.
        registry = _registry()
        first = coordination_collection(registry, CoordinationCountersCollection, _config())
        second = coordination_collection(registry, CoordinationCountersCollection, _config())
        assert first is second
        assert registry.get_collection("coordination_counters") is first

    def test_each_table_gets_its_own_collection(self) -> None:
        registry = _registry()
        built = [
            coordination_collection(registry, cls, _config())
            for cls in (
                CoordinationCountersCollection,
                CoordinationClaimsCollection,
                CoordinationRevocationsCollection,
                CoordinationRedemptionsCollection,
            )
        ]
        assert len({c.table_name for c in built}) == 4

    def test_a_foreign_collection_on_the_table_is_refused(self) -> None:
        registry = _registry()
        coordination_collection(registry, CoordinationCountersCollection, _config())
        registry.register(_ForeignCollection("coordination_claims"))
        with pytest.raises(TypeError, match="already registered"):
            coordination_collection(registry, CoordinationClaimsCollection, _config())


class TestTheTiersAreOptional:
    """every tier combination a consumer actually has, exercised through a real read and write.

    Building the collection proves nothing: the L1 table these collections declare for themselves
    is what a read and a write need, and a suite that only constructs them cannot tell whether it
    was ever declared.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "with_l2, with_l3",
        [(False, True), (True, False), (True, True)],
        # no "l1-only": redemptions keep no L1 copy, and a ledger refuses a registry without an L2 fence
        ids=["l1-and-l3", "l1-and-l2", "all-three"],
    )
    async def test_a_row_round_trips_on_every_tier_combination(self, with_l2: bool, with_l3: bool) -> None:
        nats = _Nats() if with_l2 else None
        store = _RowStore() if with_l3 else None
        registry = _registry(l2=nats, l3=store)
        collection = coordination_collection(registry, CoordinationRedemptionsCollection, _config())

        entity = collection.create(
            {"purpose": "jti", "key": "token-1", "expires_at": datetime.now(UTC) + timedelta(hours=1)}
        )
        await collection.save_entity(entity)

        fetched = await collection.get(("jti", "token-1"))
        assert fetched is not None, "a written row could not be read back"
        assert fetched.to_dict()["key"] == "token-1"
        if with_l3:
            assert store is not None and ("jti", "token-1") in store.rows
        await collection.delete(("jti", "token-1"))
        assert await collection.get(("jti", "token-1")) is None

    @pytest.mark.asyncio
    async def test_a_compare_and_swap_round_trips_on_every_tier(self) -> None:
        for nats, store in ((None, None), (None, _RowStore()), (_Nats(), None), (_Nats(), _RowStore())):
            registry = _registry(l2=nats, l3=store)
            collection = coordination_collection(registry, CoordinationCountersCollection, _config())
            outcome = await collection.l2_cas_mutate(
                ("throttle", "ip-1"),
                lambda row: (
                    "upsert",
                    {
                        "purpose": "throttle",
                        "key": "ip-1",
                        "count": 1 if row is None else int(row["count"]) + 1,
                        "window_start": datetime.now(UTC),
                        "expires_at": datetime.now(UTC) + timedelta(minutes=1),
                    },
                ),
            )
            assert outcome.row is not None and outcome.row["count"] == 1
            await collection.aclose()

    @pytest.mark.asyncio
    async def test_a_write_with_no_durable_tier_says_so_once(self, caplog: pytest.LogCaptureFixture) -> None:
        # running without L3 is deliberate for identity-edge and a wiring gap everywhere else, and
        # the writes succeed either way -- so the log line is the only thing that tells them apart.
        registry = _registry(l2=_Nats())
        collection = coordination_collection(registry, CoordinationRedemptionsCollection, _config())
        with caplog.at_level("WARNING"):
            for key in ("a", "b", "c"):
                entity = collection.create({"purpose": "jti", "key": key, "expires_at": None})
                await collection.save_entity(entity)
        warnings = [r for r in caplog.records if "no durable tier" in r.getMessage()]
        assert len(warnings) == 1, "a throttle's write path must not log once per write"

    def test_the_revocations_table_caches_absences_and_writes_l3_synchronously(self) -> None:
        assert CoordinationRevocationsCollection.negative_cache_max_age is not None
        assert CoordinationRevocationsCollection.l3_write_policy == "synchronous"
        assert CoordinationRedemptionsCollection.l3_write_policy == "synchronous"
        assert CoordinationCountersCollection.l3_write_policy == "write_behind"
        assert CoordinationClaimsCollection.l3_write_policy == "write_behind"


class TestTheFlusher:
    @pytest.mark.asyncio
    async def test_it_drains_the_buffer_without_anyone_calling_flush_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry = _registry()
        flushed = asyncio.Event()

        async def _fake_flush(buf: WriteBuffer, reg: CollectionRegistry) -> int:
            del buf, reg
            flushed.set()
            return 1

        monkeypatch.setattr("threetears.core.coordination.flusher.flush_pending", _fake_flush)
        flusher = PeriodicFlusher(WriteBuffer(), registry, interval_seconds=0.01)
        flusher.ensure_running()
        flusher.ensure_running()  # idempotent: every write calls it
        # waited for, not timed: how many intervals pass in a fixed sleep depends on the load.
        await asyncio.wait_for(flushed.wait(), timeout=5)
        await flusher.aclose()
        assert not flusher.running

    @pytest.mark.asyncio
    async def test_closing_flushes_what_is_still_buffered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        registry = _registry()
        calls: list[str] = []

        async def _fake_flush(buf: WriteBuffer, reg: CollectionRegistry) -> int:
            del buf, reg
            calls.append("flush")
            return 0

        monkeypatch.setattr("threetears.core.coordination.flusher.flush_pending", _fake_flush)
        flusher = PeriodicFlusher(WriteBuffer(), registry, interval_seconds=3600.0)
        flusher.ensure_running()
        await flusher.aclose()
        assert calls == ["flush"], "a clean shutdown lost the buffered writes"

    @pytest.mark.asyncio
    async def test_a_failing_flush_does_not_end_the_loop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        registry = _registry()
        attempts: list[int] = []
        retried = asyncio.Event()

        async def _failing_flush(buf: WriteBuffer, reg: CollectionRegistry) -> int:
            del buf, reg
            attempts.append(1)
            if len(attempts) > 1:
                retried.set()
            raise RuntimeError("L3 unavailable")

        monkeypatch.setattr("threetears.core.coordination.flusher.flush_pending", _failing_flush)
        flusher = PeriodicFlusher(WriteBuffer(), registry, interval_seconds=0.01)
        flusher.ensure_running()
        # waited for, not timed: a loaded loop can run one interval in the time a fixed sleep
        # expected several, which read as the loop having stopped.
        try:
            await asyncio.wait_for(retried.wait(), timeout=5)
        except TimeoutError:
            pytest.fail(f"the loop stopped at the first L3 failure ({len(attempts)} attempt(s) in 5s)")
        await flusher.aclose()

    @pytest.mark.asyncio
    async def test_a_failed_advance_says_the_rows_were_written_and_the_loop_carries_on(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # flush_pending raises this only after every row landed and was acknowledged: there is
        # nothing to retry, and the log must not say there is.
        attempts: list[int] = []
        again = asyncio.Event()

        async def _advance_failed(buf: WriteBuffer, reg: CollectionRegistry) -> int:
            del buf, reg
            attempts.append(1)
            if len(attempts) > 1:
                again.set()
            raise GenerationUnavailableError("epoch bucket unreachable")

        monkeypatch.setattr("threetears.core.coordination.flusher.flush_pending", _advance_failed)
        flusher = PeriodicFlusher(WriteBuffer(), _registry(), interval_seconds=0.01)
        with caplog.at_level("ERROR", logger="threetears.core.coordination.flusher"):
            flusher.ensure_running()
            await asyncio.wait_for(again.wait(), timeout=5)

        async def _nothing_buffered(buf: WriteBuffer, reg: CollectionRegistry) -> int:
            del buf, reg
            return 0

        # the final flush finds nothing left, so closing is clean
        monkeypatch.setattr("threetears.core.coordination.flusher.flush_pending", _nothing_buffered)
        await flusher.aclose()
        messages = [r.getMessage() for r in caplog.records]
        assert any("rows were written" in m and "generation did not move" in m for m in messages), messages
        assert not any("retrying" in m for m in messages), messages

    @pytest.mark.asyncio
    async def test_a_failed_advance_in_the_final_flush_is_raised_to_whoever_closes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _advance_failed(buf: WriteBuffer, reg: CollectionRegistry) -> int:
            del buf, reg
            raise GenerationUnavailableError("epoch bucket unreachable")

        monkeypatch.setattr("threetears.core.coordination.flusher.flush_pending", _advance_failed)
        flusher = PeriodicFlusher(WriteBuffer(), _registry(), interval_seconds=3600.0)
        flusher.ensure_running()
        with pytest.raises(GenerationUnavailableError):
            await flusher.aclose()
        assert not flusher.running

    @pytest.mark.asyncio
    async def test_any_other_failure_in_the_final_flush_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _l3_down(buf: WriteBuffer, reg: CollectionRegistry) -> int:
            del buf, reg
            raise RuntimeError("L3 unavailable")

        monkeypatch.setattr("threetears.core.coordination.flusher.flush_pending", _l3_down)
        flusher = PeriodicFlusher(WriteBuffer(), _registry(), interval_seconds=3600.0)
        flusher.ensure_running()
        await flusher.aclose()
        assert not flusher.running

    def test_a_non_positive_interval_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must be positive"):
            PeriodicFlusher(WriteBuffer(), _registry(), interval_seconds=0)

    @pytest.mark.asyncio
    async def test_closing_the_registry_flushes_what_a_collection_still_holds(self) -> None:
        # the property close_collections exists for, asserted on a real registry holding a real
        # flusher: a mock that records the call passes whatever the method body does.
        store = _RowStore()
        registry = _registry(l2=_Nats(), l3=store)
        collection = coordination_collection(registry, CoordinationCountersCollection, _config())
        await collection.l2_cas_mutate(
            ("throttle", "ip-1"),
            lambda row: (
                "upsert",
                {
                    "purpose": "throttle",
                    "key": "ip-1",
                    "count": 1 if row is None else int(row["count"]) + 1,
                    "window_start": datetime.now(UTC),
                    "expires_at": datetime.now(UTC) + timedelta(minutes=1),
                },
            ),
        )
        collection.ensure_flushing()
        assert store.rows == {}, "precondition: a write-behind row waits for a flush"

        await registry.close_collections()

        assert ("throttle", "ip-1") in store.rows, "shutdown lost the buffered write"
        assert _running_flush_loops() == [], "shutdown left the flush loop running"

    @pytest.mark.asyncio
    async def test_one_collection_failing_to_close_does_not_abandon_the_rest(self) -> None:
        # a teardown that stops at the first failure leaves the task it was there to stop running.
        store = _RowStore()
        registry = _registry(l2=_Nats(), l3=store)
        counters = coordination_collection(registry, CoordinationCountersCollection, _config())
        claims = coordination_collection(registry, CoordinationClaimsCollection, _config())

        async def _refuse() -> None:
            raise RuntimeError("closing this one fails")

        counters.aclose = _refuse  # type: ignore[method-assign]
        closed: list[str] = []
        original = claims.aclose

        async def _record() -> None:
            closed.append("claims")
            await original()

        claims.aclose = _record  # type: ignore[method-assign]

        await registry.close_collections()

        assert closed == ["claims"], "a failing close abandoned the collections after it"

    @pytest.mark.asyncio
    async def test_closing_a_registry_with_nothing_to_close_is_a_no_op(self) -> None:
        registry = _registry()
        await registry.close_collections()

    @pytest.mark.asyncio
    async def test_a_write_behind_collection_gets_a_buffer_and_starts_flushing_itself(self) -> None:
        registry = _registry(l3=_SweepStore())
        collection = coordination_collection(registry, CoordinationCountersCollection, _config())
        assert collection.write_buffer is not None, "a declared write-behind policy got nowhere to wait"
        collection.ensure_flushing()
        collection.ensure_flushing()  # idempotent: called from every write
        assert len(_running_flush_loops()) == 1, "a write-behind collection must run exactly one flush loop"
        await collection.aclose()
        assert _running_flush_loops() == [], "closing the collection left its flush loop running"

    @pytest.mark.asyncio
    async def test_a_synchronous_collection_starts_no_flusher(self) -> None:
        registry = _registry(l3=_SweepStore())
        collection = coordination_collection(registry, CoordinationRevocationsCollection, _config())
        assert collection.write_buffer is None
        collection.ensure_flushing()
        assert _running_flush_loops() == []

    @pytest.mark.asyncio
    async def test_without_l3_nothing_flushes(self) -> None:
        # identity-edge runs these collections with no L3 at all; there is nothing to flush to.
        registry = _registry()
        collection = coordination_collection(registry, CoordinationCountersCollection, _config())
        collection.ensure_flushing()
        assert _running_flush_loops() == []


class TestTheSweep:
    @pytest.mark.asyncio
    async def test_it_deletes_only_expired_rows_in_a_bounded_batch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _SweepStore(deleted=7)
        registry = _registry(l3=store)
        collection = coordination_collection(registry, CoordinationCountersCollection, _config())
        evicted: list[tuple[Any, ...]] = []

        async def _evict(entity_ids: Any) -> None:
            evicted.extend(entity_ids)

        monkeypatch.setattr(collection, "invalidate_cache_many", _evict)
        cutoff = datetime(2026, 1, 1, tzinfo=UTC)
        assert await collection.sweep_expired(now=cutoff, batch=250) == 7
        assert len(store.calls) == 1, "one page a sweep: the throttle runs the next"
        sql, params = store.calls[0]
        assert 'DELETE FROM "coordination_counters"' in sql
        # an expired row only (a NULL expiry never compares less), the oldest first, at most the batch
        assert '"expires_at" < $1 ORDER BY "expires_at" LIMIT 250' in sql
        assert params == (cutoff,)
        # every row the store deleted is settled in every cache: evicted (and broadcast) by its key
        assert sorted(evicted) == sorted(("p", f"k{n}") for n in range(7))

    @pytest.mark.asyncio
    async def test_without_l3_it_does_nothing(self) -> None:
        registry = _registry()
        collection = coordination_collection(registry, CoordinationCountersCollection, _config())
        assert await collection.sweep_expired() == 0

    @pytest.mark.asyncio
    async def test_it_runs_at_most_once_per_interval(self) -> None:
        store = _SweepStore()
        registry = _registry(l3=store)
        collection = coordination_collection(registry, CoordinationCountersCollection, _config())
        assert await collection.sweep_expired_if_due() == 0
        await collection.sweep_expired_if_due()
        await collection.sweep_expired_if_due()
        assert len(store.calls) == 1, "the sweep ran on every call instead of once per interval"

    @pytest.mark.asyncio
    async def test_the_expiring_tables_all_declare_their_expiry_column(self) -> None:
        # correctness comes from expires_at_column (an expired row reads as absent at every tier);
        # the sweep is only table size.
        for cls in (
            CoordinationCountersCollection,
            CoordinationClaimsCollection,
            CoordinationRevocationsCollection,
            CoordinationRedemptionsCollection,
        ):
            assert cls.expires_at_column == "expires_at"
            assert "expires_at" in cls.datetime_columns
            assert any(c.name == "expires_at" for c in cls.schema.columns)


class TestRowExpiryShape:
    def test_a_counter_row_carries_its_window(self) -> None:
        columns = {c.name for c in CoordinationCountersCollection.schema.columns}
        assert {"count", "window_start", "expires_at"} <= columns

    def test_a_claim_row_carries_its_outcome(self) -> None:
        columns = {c.name for c in CoordinationClaimsCollection.schema.columns}
        assert {"status", "result", "error", "claim_metadata", "date_claimed", "date_completed"} <= columns

    def test_a_revocation_row_carries_the_moment_it_was_revoked_from(self) -> None:
        columns = {c.name for c in CoordinationRevocationsCollection.schema.columns}
        assert "revoked_at" in columns

    def test_a_redemption_row_is_presence_plus_expiry(self) -> None:
        columns = {c.name for c in CoordinationRedemptionsCollection.schema.columns}
        # presence plus expiry, plus the compare-and-swap order its persist is fenced on.
        assert columns == {"purpose", "key", "expires_at", "date_created", "date_updated", "l2_epoch", "l2_revision"}

    def test_every_compare_and_swap_table_carries_the_order_and_revocations_does_not(self) -> None:
        # counters, claims and redemptions are written through l2_cas_mutate, which refuses a table
        # that cannot store the order its swaps win; revocations is written through save_entity.
        for collection in (
            CoordinationCountersCollection,
            CoordinationClaimsCollection,
            CoordinationRedemptionsCollection,
        ):
            assert collection.schema.declares_l2_order, f"{collection.schema.name} cannot store the swap order"
        assert not CoordinationRevocationsCollection.schema.declares_l2_order

    def test_a_counter_window_becomes_its_expiry(self) -> None:
        # the shape 04b relies on: a row expires when its window closes, so a stale window is
        # absent rather than a count that has to be range-checked on read.
        window = timedelta(seconds=60)
        started = datetime(2026, 1, 1, tzinfo=UTC)
        assert started + window == datetime(2026, 1, 1, 0, 1, tzinfo=UTC)


class TestRedemptionsHoldNoMemory:
    """every redemption was cached in the writer's L1 until its expiry: identity-core grew by one row per refresh."""

    @pytest.mark.asyncio
    async def test_a_redeemed_key_leaves_no_row_in_l1_and_a_second_redemption_is_reuse(self) -> None:
        registry = _registry(l2=_Nats(), l3=_RowStore())
        ledger = RedemptionLedger(registry, purpose="jti", ttl_seconds=3600, config=_config())

        first = [await ledger.record_unique(f"token-{n}") for n in range(5)]
        again = await ledger.record_unique("token-0")

        l1 = registry.get_l1_backend("coordination_redemptions")
        held = (
            l1.execute_query("SELECT count(*) AS n FROM coordination_redemptions")[0]["n"]
            if l1.has_table("coordination_redemptions")
            else 0
        )
        assert held == 0
        assert first == [True] * 5
        assert again is False
        assert await ledger.was_redeemed("token-3") is True


class TestARecordedRevocationAbsenceStandsForARefresh:
    """the 60 s window sent nearly every 15-minute refresh's revocation check to L3; the generation decides."""

    def test_the_window_is_a_refresh_and_a_subclass_can_shorten_it(self) -> None:
        class _Short(CoordinationRevocationsCollection):
            negative_cache_max_age = timedelta(seconds=30)

        assert CoordinationRevocationsCollection.negative_cache_max_age == timedelta(minutes=15)
        assert _Short.negative_cache_max_age == timedelta(seconds=30)
