"""the row epoch (``design-append-only-l3.md``, chunk 1): its encoding, a table's declaration of it and the DDL that
follows, and the refusal of a write that carries none.

The epoch is the process's hybrid logical clock, ``wall_ms << 15 | logical`` (``test_hlc_epoch``): every later draw
sorts newer, from any thread. A versioned table's stored key is its key and then the epoch, newest first on YugabyteDB; a stamped table keeps its key and carries the column. Every write path the store owns refuses a row of such a
table without an epoch, before anything is sent.
"""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock

import pyarrow as pa
import pytest
from sqlalchemy import MetaData
from threetears.core.backends.protocol import ArrowWritePlan, LoadFile
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    Index,
    TableSchema,
    UniqueConstraintDef,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.ddl.row_epoch import (
    EPOCH_COLUMN,
    ROW_STAMPED,
    AppendOnlyWriteError,
    RowEpoch,
    UnstampedWriteError,
    bucket_epoch_index_name,
    next_epoch,
    row_versions,
)
from threetears.core.entities.base import BaseEntity
from threetears.core.testing.l1_tables import TEST_L1_TABLE


def _versioned(name: str = "ve_results", **extra: Any) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key=("office_key", "candidate"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("candidate", STRING_TYPE),
            Column("join_state_code", STRING_TYPE),
            Column("votes", INT_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        row_epoch=row_versions("join_state_code"),
        l1_eviction=TEST_L1_TABLE,
        **extra,
    )


def _stamped(name: str = "runs") -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="run_id",
        columns=[Column("run_id", STRING_TYPE), Column("state", STRING_TYPE, nullable=True)],
        row_epoch=ROW_STAMPED,
        l1_eviction=TEST_L1_TABLE,
    )


# -- the encoding ----------------------------------------------------------------------------------------------------


def test_an_epoch_fits_a_positive_bigint() -> None:
    epoch = next_epoch()
    assert 0 < epoch < 1 << 63


def test_each_draw_sorts_newer_than_every_draw_before_it_from_any_thread() -> None:
    drawn: list[list[int]] = [[] for _ in range(4)]

    def draw(into: list[int]) -> None:
        into.extend(next_epoch() for _ in range(2000))

    threads = [threading.Thread(target=draw, args=(each,)) for each in drawn]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    every = [epoch for each in drawn for epoch in each]
    assert len(set(every)) == len(every), "two write statements drew one epoch"
    assert all(each == sorted(each) for each in drawn), "a later draw on one thread sorted older"
    assert next_epoch() > max(every)


def test_a_versioned_declaration_names_its_scope_and_a_stamped_one_none() -> None:
    with pytest.raises(ValueError, match="scope"):
        RowEpoch(versions=True)
    with pytest.raises(ValueError, match="no scope"):
        RowEpoch(versions=False, scope="join_state_code")


# -- the declaration and its DDL --------------------------------------------------------------------------------------


def test_a_versioned_table_is_stored_by_its_key_then_the_epoch() -> None:
    schema = _versioned()
    assert schema.pk_columns == ("office_key", "candidate")
    assert schema.stored_key == ("office_key", "candidate", EPOCH_COLUMN)
    epoch = schema.column(EPOCH_COLUMN)
    assert (epoch.column_type, epoch.nullable, epoch.immutable, epoch.server_default) == (
        BIGINT_TYPE,
        False,
        True,
        None,
    )
    # its (scope, epoch, key...) index: a follower reads a keys-unknown record's keys (a restore's) by its (scope,
    # epoch) lead, cleanup pages a scope by the whole of it; one declaration naming both reads
    [index] = schema.indexes
    assert (index.name, tuple(index.columns)) == (
        "ve_results_scope_epoch",
        ("join_state_code", EPOCH_COLUMN, "office_key", "candidate"),
    )
    assert "packages/core/src/threetears/core/collections/epoch_reads.py::_range_page" in index.purpose
    assert "packages/core/src/threetears/core/collections/quiet_cleanup.py::QuietCleanup._candidates" in index.purpose
    # never in an upsert's SET: it is part of the stored key
    assert EPOCH_COLUMN not in [column.name for column in schema.mutable_columns()]


def test_a_stamped_table_keeps_its_key_and_sets_the_epoch_on_each_write() -> None:
    schema = _stamped()
    assert schema.stored_key == schema.pk_columns == ("run_id",)
    assert EPOCH_COLUMN in [column.name for column in schema.mutable_columns()]
    # its (bucket, epoch) index, which a restore probes and a follower reads a keys-unknown record's keys by, a bucket
    # at a time; the bucket is the L3 table's stored column, never one of the schema's
    [index] = schema.indexes
    assert (index.name, tuple(index.columns)) == ("runs_bucket_epoch", ("epoch_bucket", EPOCH_COLUMN))
    assert "packages/core/src/threetears/core/collections/epoch_reads.py::_range_page" in index.purpose
    assert "packages/core/src/threetears/core/collections/table_restore.py::ChangedTableRecords._probe" in index.purpose
    assert schema.get_column("epoch_bucket") is None


def test_a_table_that_declares_no_epoch_is_as_before() -> None:
    schema = TableSchema(name="plain", primary_key="k", columns=[Column("k", STRING_TYPE)], l1_eviction=TEST_L1_TABLE)
    assert schema.stored_key == ("k",)
    assert not schema.stamps_epoch
    assert schema.get_column(EPOCH_COLUMN) is None


def test_a_versioned_table_on_yugabyte_hashes_its_first_key_column_and_orders_the_epoch_newest_first() -> None:
    create, index, comment = _versioned().create_statements(yugabyte=True)
    assert comment.startswith('COMMENT ON INDEX "ve_results_scope_epoch" IS \'{"threetears_restore":1,')
    assert "epoch BIGINT NOT NULL" in create
    assert "PRIMARY KEY ((office_key) HASH, candidate ASC, epoch DESC)" in create
    assert "ve_results_scope_epoch ON ve_results (join_state_code, epoch, office_key, candidate)" in index


def test_a_versioned_table_on_postgres_keeps_the_epoch_last_in_its_primary_key() -> None:
    create, index, _comment = _versioned().create_statements(yugabyte=False)
    assert "PRIMARY KEY (office_key, candidate, epoch)" in create
    assert "ve_results_scope_epoch ON ve_results (join_state_code, epoch, office_key, candidate)" in index


def test_the_epoch_is_last_in_the_stored_key_whatever_the_columns_order() -> None:
    schema = TableSchema(
        name="ordered",
        primary_key=("b", "a"),
        columns=[Column("a", STRING_TYPE), Column("b", STRING_TYPE), Column("s", STRING_TYPE)],
        row_epoch=row_versions("s"),
        l1_eviction=TEST_L1_TABLE,
    )
    create, _index, _comment = schema.create_statements(yugabyte=True)
    assert "PRIMARY KEY ((b) HASH, a ASC, epoch DESC)" in create


def test_a_stamped_table_carries_the_column_its_restore_bucket_and_no_other_change() -> None:
    create, index, comment = _stamped().create_statements(yugabyte=True)
    assert "epoch BIGINT NOT NULL" in create
    assert "PRIMARY KEY (run_id)" in create
    assert "epoch_bucket SMALLINT GENERATED ALWAYS AS" in create
    assert index.strip().startswith("CREATE INDEX runs_bucket_epoch ON runs (epoch_bucket ASC, epoch) SPLIT AT VALUES")
    assert comment.startswith('COMMENT ON INDEX "runs_bucket_epoch" IS \'{"threetears_restore":1,"kind":"stamped",')


@pytest.mark.parametrize(
    ("extra", "what"),
    [
        ({"unique_constraints": (UniqueConstraintDef("results_one", ("office_key",)),)}, "unique constraint"),
        ({"indexes": (Index("results_u", "office_key", unique=True),)}, "unique index"),
        ({"cas_column": "date_updated"}, "cas_column"),
    ],
)
def test_a_versioned_table_refuses_what_would_fence_one_version_against_another(
    extra: dict[str, Any], what: str
) -> None:
    with pytest.raises(ValueError, match=what):
        _versioned(**extra)


def test_an_epoch_column_declared_otherwise_or_named_in_the_key_is_refused() -> None:
    with pytest.raises(ValueError, match="BIGINT NOT NULL"):
        TableSchema(
            name="t",
            primary_key="k",
            columns=[Column("k", STRING_TYPE), Column(EPOCH_COLUMN, BIGINT_TYPE, nullable=True)],
            row_epoch=ROW_STAMPED,
            l1_eviction=TEST_L1_TABLE,
        )
    with pytest.raises(ValueError, match="not named in primary_key"):
        TableSchema(
            name="t",
            primary_key=("k", EPOCH_COLUMN),
            columns=[Column("k", STRING_TYPE), Column(EPOCH_COLUMN, BIGINT_TYPE)],
            row_epoch=row_versions("k"),
            l1_eviction=TEST_L1_TABLE,
        )
    with pytest.raises(ValueError, match="scope"):
        TableSchema(
            name="t",
            primary_key="k",
            columns=[Column("k", STRING_TYPE)],
            row_epoch=row_versions("no_such_column"),
            l1_eviction=TEST_L1_TABLE,
        )


def test_an_upsert_of_a_versioned_table_is_planned_as_an_append_with_no_conflict_clause() -> None:
    # append-only L3, chunk 2: chunk 1's interim upsert on (key..., epoch) is gone; a rewrite appends a new version
    store = SqlL3Backend(MagicMock())
    store.register_schema("ve_results", _versioned())
    plan = store.arrow_write_plan(
        "ve_results",
        ["office_key", "candidate", "join_state_code", "date_created", "date_updated", EPOCH_COLUMN],
        [pa.string(), pa.string(), pa.string(), pa.timestamp("us", tz="UTC"), pa.timestamp("us", tz="UTC"), pa.int64()],
        kind="upsert",
        conn=MagicMock(write_arrow=True),
    )
    assert plan is not None
    assert plan.kind == "append"
    assert (plan.conflict_columns, plan.update_columns) == ((), ())


# -- a write that carries no epoch is refused -------------------------------------------------------------------------


class _Row(BaseEntity):
    primary_key_field = "candidate"


def _collection(schema: TableSchema) -> Any:
    store = SqlL3Backend(MagicMock())
    registry = CollectionRegistry()
    registry.configure(l3_pool=store)
    return collection_for_schema(schema, entity_class=_Row)(registry, DefaultCoreConfig(), None)


async def test_a_transaction_that_took_no_writes_turn_has_no_epoch_to_give() -> None:
    conn = MagicMock()
    transaction = CallerTransaction(conn)
    with pytest.raises(UnstampedWriteError, match="took no write's turn"):
        transaction.row_epoch("ve_results")
    transaction.note_write_version(41)
    first, second = transaction.row_epoch("ve_results"), transaction.row_epoch("ve_results")
    assert second > first


async def test_a_collection_write_on_no_transaction_or_one_that_took_no_turn_is_refused() -> None:
    collection = _collection(_versioned())
    row = {"office_key": "sn_NC1", "candidate": "a", "join_state_code": "NC"}
    with pytest.raises(UnstampedWriteError, match="joins no transaction"):
        await collection.save_to_store(row)


async def test_a_stamped_tables_write_on_no_transaction_is_stamped_from_the_clock_and_rises() -> None:
    # the hub's own update-in-place tables are written by no seqlock writer: a stamped write takes no turn
    collection = _collection(_stamped())
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(sql: str, *params: Any) -> str:
        sent.append((sql, params))
        return "INSERT 0 1"

    collection.l3_pool.execute = execute
    before = next_epoch()
    await collection.save_to_store({"run_id": "r1", "state": "done"})
    [(sql, params)] = sent
    assert "GREATEST(runs.epoch + 1, EXCLUDED.epoch)" in " ".join(sql.split())
    # the epoch is the one int sent; the gone flag (a bool, which Python counts an int) stamps the row live
    [stamp] = [value for value in params if isinstance(value, int) and not isinstance(value, bool)]
    assert stamp > before
    assert False in params, "the stamped write does not stamp its row live (gone = false)"


async def test_a_stamped_tables_write_on_a_transaction_that_took_no_turn_counts_in_its_s_min() -> None:
    collection = _collection(_stamped())
    conn = MagicMock()
    highest: list[int] = []

    async def before_commit(_conn: Any, s_max: int) -> None:
        highest.append(s_max)

    async with CallerTransaction(conn) as transaction:
        transaction.before_commit(before_commit)
        [stamp] = collection.stamped_values({"state": "done"}, conn=conn)[EPOCH_COLUMN].params
    # the transaction counted the stamp: its commit's steps ran, with it as the highest
    assert highest == [stamp]


def test_a_keyed_update_of_a_stamped_table_rises_its_epoch_and_a_versioned_one_is_refused() -> None:
    stamped = _collection(_stamped())
    before = next_epoch()
    values = stamped.stamped_values({"state": "done"})
    assert values["state"] == "done"
    term = values[EPOCH_COLUMN]
    assert term.sql == 'GREATEST("epoch" + 1, $1::bigint)'
    [stamp] = term.params
    assert stamp > before
    with pytest.raises(AppendOnlyWriteError, match="never updated in place"):
        _collection(_versioned()).stamped_values({"votes": 1})


async def test_every_store_write_of_a_row_with_no_epoch_is_refused_before_anything_is_sent() -> None:
    pool = MagicMock()
    store = SqlL3Backend(pool)
    store.register_schema("ve_results", _versioned())
    store.register_schema("runs", _stamped())
    row = {"office_key": "sn_NC1", "candidate": "a", "join_state_code": "NC", "votes": 1}
    with pytest.raises(UnstampedWriteError, match="has none"):
        await store.upsert("ve_results", row)
    with pytest.raises(UnstampedWriteError, match="has none"):
        await store.upsert_many("ve_results", [row], max_rows=10, max_bytes=1 << 20)
    with pytest.raises(UnstampedWriteError, match="has none"):
        await store.copy_many("ve_results", [row], max_rows=10, max_bytes=1 << 20, conn=MagicMock())
    with pytest.raises(UnstampedWriteError, match="has none"):
        await store.upsert_many("runs", [{"run_id": "r1", EPOCH_COLUMN: None}], max_rows=10, max_bytes=1 << 20)
    rows = pa.table({"office_key": ["sn_NC1"], "candidate": ["a"], "join_state_code": ["NC"]})
    plan = ArrowWritePlan(kind="upsert", columns=(), conflict_columns=("office_key", "candidate", EPOCH_COLUMN))
    with pytest.raises(UnstampedWriteError, match="has none"):
        await store.write_arrow("ve_results", rows, plan, conn=MagicMock())
    nulls = rows.append_column(EPOCH_COLUMN, pa.array([None], pa.int64()))
    with pytest.raises(UnstampedWriteError, match="has none"):
        await store.write_arrow("ve_results", nulls, plan, conn=MagicMock())
    with pytest.raises(UnstampedWriteError, match="has none"):
        await store.load_files(
            "ve_results",
            [LoadFile(url="file:///nowhere.parquet", rows=1)],
            columns=["candidate", "join_state_code"],
            constants={"office_key": "sn_NC1"},
            rows_per_transaction=10,
            timeout_ms=1000,
        )
    pool.execute.assert_not_called()
    pool.acquire.assert_not_called()


async def test_a_load_of_a_table_that_declares_an_epoch_names_its_writes_version() -> None:
    collection = _collection(_versioned())
    with pytest.raises(UnstampedWriteError, match="write_version"):
        await collection.load_files(
            [LoadFile(url="file:///nowhere.parquet", rows=1)],
            columns=["candidate", "join_state_code"],
            constants={"office_key": "sn_NC1"},
        )


def test_a_versioned_tables_cache_holds_one_row_a_key() -> None:
    """a process's L1 is made from ``to_sqlalchemy_table``: one row a key, the newest, never a row a version."""
    table = _versioned().to_sqlalchemy_table(MetaData())
    assert [column.name for column in table.primary_key.columns] == ["office_key", "candidate"]
    assert EPOCH_COLUMN in table.columns


def test_a_schema_qualified_stamped_tables_restore_index_is_named_by_the_bare_table() -> None:
    # the hub's audit table is declared platform_audit.audit_events; an index name is one plain identifier
    schema = _stamped("platform_audit.audit_events")
    assert bucket_epoch_index_name(schema.name) == "audit_events_bucket_epoch"
    assert "audit_events_bucket_epoch" in {index.name for index in schema.indexes}
