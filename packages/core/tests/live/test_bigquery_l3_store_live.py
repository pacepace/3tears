"""what the BigQuery store does beyond the shared L3 contract, against a real BigQuery dataset.

The contract (``test_bigquery_l3_contract_live.py``) is what every L3 keeps. These are this store's own: how it
shapes and migrates a table, what two writers of one table do to each other, what a transaction that fails,
outlives its limit or loses its process leaves behind, raw statements, cancelled writes, and writes too large for
one job.

They run where the contract's do, by the same variable (``THREETEARS_TEST_BIGQUERY_DATASET``), and skip without
it. Each test writes a table of its own, named ``l3s_<run>_*``, where ``<run>`` is drawn for each run, so two runs
in one dataset share no table. The module deletes its run's tables (and each one's lock table) when it ends, and
before it starts any ``l3s_*`` table more than a day old, which a run that died left behind.

Run locally, from the repo root::

    THREETEARS_TEST_BIGQUERY_DATASET=<project>.<dataset> ./scripts/test-integration.sh --here -k bigquery
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from google.api_core import exceptions as google_exceptions
from google.cloud import bigquery

from threetears.core.backends import BigQueryL3Backend, l3_store
from threetears.core.backends.bigquery.ddl import lock_update
from threetears.core.backends.bigquery.store import BigQueryStoreFormatError
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    Column,
    Index,
    TableSchema,
    UniqueConstraintDef,
)
from threetears.core.testing.calibrate import budget_problem
from threetears.core.testing.l1_tables import TEST_L1_TABLE

pytestmark = [pytest.mark.integration, pytest.mark.live, pytest.mark.secrets]

_DATASET_VARIABLE = "THREETEARS_TEST_BIGQUERY_DATASET"
#: what every table these tests make is named by, and this run's own tables
_FAMILY = "l3s_"
_PREFIX = f"{_FAMILY}{uuid.uuid7().hex[-8:]}_"
#: how old a table of the family is before a run takes it for one a dead run left
_LEFT_BEHIND = timedelta(days=1)


def _dataset() -> tuple[str, str]:
    """the project and dataset the tests run in, or a skip saying what names them."""
    named = os.environ.get(_DATASET_VARIABLE, "")
    project, _, dataset = named.partition(".")
    if not project or not dataset:
        pytest.skip(f"{_DATASET_VARIABLE} is not set to <project>.<dataset>: the BigQuery store's live tests need one")
    return project, dataset


def _url() -> str:
    project, dataset = _dataset()
    return f"bigquery://{project}/{dataset}"


def _remove_tables() -> None:
    project, dataset = _dataset()
    client = bigquery.Client(project=project)
    old = datetime.now(UTC) - _LEFT_BEHIND
    try:
        for listed in client.list_tables(f"{project}.{dataset}"):
            own = listed.table_id.startswith(_PREFIX)
            left = listed.table_id.startswith(_FAMILY) and listed.created is not None and listed.created < old
            if own or left:
                client.delete_table(listed.reference, not_found_ok=True)
    finally:
        client.close()  # type: ignore[no-untyped-call]


@pytest.fixture(scope="module", autouse=True)
def own_tables_removed() -> Iterator[None]:
    """delete what a dead run left before the tests run, and this run's tables after."""
    _remove_tables()
    yield
    _remove_tables()


@pytest.fixture
async def store() -> AsyncIterator[BigQueryL3Backend]:
    """an open store over the dataset."""
    async with l3_store(_url()) as opened:
        assert isinstance(opened, BigQueryL3Backend)
        yield opened


@pytest.fixture
async def other() -> AsyncIterator[BigQueryL3Backend]:
    """a second store over the dataset with a client of its own, as another process holds one."""
    async with l3_store(_url()) as opened:
        assert isinstance(opened, BigQueryL3Backend)
        yield opened


@contextlib.asynccontextmanager
async def _opened(**options: Any) -> AsyncIterator[BigQueryL3Backend]:
    async with l3_store(_url(), **options) as opened:
        assert isinstance(opened, BigQueryL3Backend)
        yield opened


def _things(name: str, *extra: Column, **options: Any) -> TableSchema:
    return TableSchema(
        name=f"{_PREFIX}{name}",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("value", STRING_TYPE, nullable=True), *extra],
        l1_eviction=TEST_L1_TABLE,
        **options,
    )


def _counted(name: str) -> TableSchema:
    return TableSchema(
        name=f"{_PREFIX}{name}",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("n", INT_TYPE), Column("date_updated", DATETIMETZ_TYPE)],
        cas_column="date_updated",
        cas_null_safe=True,
        l1_eviction=TEST_L1_TABLE,
    )


def _use(store: BigQueryL3Backend, schema: TableSchema) -> str:
    store.register_schema(schema.name, schema)
    return schema.name


async def _ids(store: BigQueryL3Backend, table: str) -> list[str]:
    return sorted(row["id"] for row in await store.scan(table))


def _stored(table: str) -> bigquery.Table:
    project, dataset = _dataset()
    client = bigquery.Client(project=project)
    try:
        return client.get_table(f"{project}.{dataset}.{table}")
    finally:
        client.close()  # type: ignore[no-untyped-call]


class TestTheTable:
    async def test_a_table_is_created_as_declared_with_its_lock_table(self, store: BigQueryL3Backend) -> None:
        schema = _things("created", Column("seen", DATETIMETZ_TYPE, server_default="now()"))
        table = _use(store, schema)
        assert await store.fetch_one(table, {"id": "a"}) is None
        held = await asyncio.to_thread(_stored, table)
        assert [(field.name, field.field_type, field.mode) for field in held.schema] == [
            ("id", "STRING", "REQUIRED"),
            ("value", "STRING", "NULLABLE"),
            ("seen", "TIMESTAMP", "REQUIRED"),
        ]
        assert held.schema[2].default_value_expression == "CURRENT_TIMESTAMP()"
        assert held.clustering_fields == ["id"]
        assert await store.fetchval(f"SELECT COUNT(*) FROM {table}__tt3_lock") == 1  # noqa: S608 - a test's table

    async def test_rows_written_are_read_by_the_next_opening(self) -> None:
        schema = _things("reopened")
        async with _opened() as first:
            await first.upsert(_use(first, schema), {"id": "a", "value": "kept"})
        async with _opened() as second:
            assert await second.fetch_one(_use(second, schema), {"id": "a"}) == {"id": "a", "value": "kept"}

    async def test_a_new_nullable_column_is_added_to_a_stored_table(self) -> None:
        async with _opened() as first:
            await first.upsert(_use(first, _things("widened")), {"id": "a", "value": "old"})
        async with _opened() as second:
            table = _use(second, _things("widened", Column("note", STRING_TYPE, nullable=True)))
            assert await second.fetch_one(table, {"id": "a"}) == {"id": "a", "value": "old", "note": None}
            await second.upsert(table, {"id": "b", "value": "new", "note": "said"})
            assert await second.fetch_one(table, {"id": "b"}) == {"id": "b", "value": "new", "note": "said"}

    async def test_a_new_column_with_a_default_takes_it_in_stored_rows(self) -> None:
        async with _opened() as first:
            await first.upsert(_use(first, _things("defaulted")), {"id": "a", "value": "old"})
        wider = _things("defaulted", Column("tries", INT_TYPE, server_default="0"))
        async with _opened() as second:
            table = _use(second, wider)
            assert await second.fetch_one(table, {"id": "a"}) == {"id": "a", "value": "old", "tries": 0}
            # a row that leaves the column out takes the default too
            await second.upsert(table, {"id": "b", "value": "new"})
            assert await second.fetch_one(table, {"id": "b"}) == {"id": "b", "value": "new", "tries": 0}
            # BigQuery stores the added column nullable; the store holds a write to the declaration
            with pytest.raises(asyncpg.NotNullViolationError):
                await second.upsert(table, {"id": "c", "value": "x", "tries": None})
        # nothing is left to finish: a third store finds the table as declared
        async with _opened() as third:
            assert await third.fetch_one(_use(third, wider), {"id": "a"}) == {"id": "a", "value": "old", "tries": 0}
        held = await asyncio.to_thread(_stored, wider.name)
        assert not [label for label in held.labels if label.startswith("tt3_fill_")]

    async def test_a_new_column_defaulted_to_now_gives_stored_rows_the_instant(self) -> None:
        before = datetime.now(UTC)
        async with _opened() as first:
            await first.upsert(_use(first, _things("stamped_later")), {"id": "a", "value": "old"})
        async with _opened() as second:
            table = _use(second, _things("stamped_later", Column("seen", DATETIMETZ_TYPE, server_default="now()")))
            row = await second.fetch_one(table, {"id": "a"})
        assert row is not None
        assert row["seen"] >= before

    @pytest.mark.parametrize(
        ("case", "changed"),
        [
            pytest.param("drop", [Column("id", STRING_TYPE)], id="drop"),
            pytest.param("retype", [Column("id", STRING_TYPE), Column("value", INT_TYPE, nullable=True)], id="retype"),
            pytest.param(
                "required",
                [Column("id", STRING_TYPE), Column("value", STRING_TYPE, nullable=True), Column("must", STRING_TYPE)],
                id="required-new",
            ),
        ],
    )
    async def test_a_table_declared_in_another_shape_is_refused(self, case: str, changed: list[Column]) -> None:
        name = f"reshaped_{case}"
        async with _opened() as first:
            await first.upsert(_use(first, _things(name)), {"id": "a", "value": "old"})
        declared = TableSchema(name=f"{_PREFIX}{name}", primary_key="id", columns=changed, l1_eviction=TEST_L1_TABLE)
        async with _opened() as second:
            table = _use(second, declared)
            with pytest.raises(BigQueryStoreFormatError, match="another shape"):
                await second.fetch_one(table, {"id": "a"})
            # nothing changed: the stored shape still registers, and its row reads
            assert await second.fetch_one(_use(second, _things(name)), {"id": "a"}) == {"id": "a", "value": "old"}

    async def test_a_unique_constraint_is_added_to_a_stored_table(self) -> None:
        unique = (UniqueConstraintDef("l3s_constrained_value_key", ("value",)),)
        async with _opened() as first:
            await first.upsert(_use(first, _things("constrained")), {"id": "a", "value": "old"})
        async with _opened() as second:
            table = _use(second, _things("constrained", unique_constraints=unique))
            with pytest.raises(asyncpg.UniqueViolationError, match="l3s_constrained_value_key"):
                await second.upsert(table, {"id": "b", "value": "old"})
            await second.upsert(table, {"id": "b", "value": "other"})
            assert await _ids(second, table) == ["a", "b"]

    async def test_a_unique_constraint_over_stored_duplicates_is_refused_naming_it(self) -> None:
        unique = (UniqueConstraintDef("l3s_duplicated_value_key", ("value",)),)
        async with _opened() as first:
            table = _use(first, _things("duplicated"))
            await first.upsert(table, {"id": "a", "value": "same"})
            await first.upsert(table, {"id": "b", "value": "same"})
        async with _opened() as second:
            _use(second, _things("duplicated", unique_constraints=unique))
            with pytest.raises(BigQueryStoreFormatError, match="l3s_duplicated_value_key"):
                await second.fetch_one(table, {"id": "a"})

    async def test_a_unique_index_declared_nulls_not_distinct_holds_one_null(self, store: BigQueryL3Backend) -> None:
        index = (Index("l3s_owned_value_key", "value", unique=True, nulls_not_distinct=True),)
        table = _use(store, _things("owned", indexes=index))
        await store.upsert(table, {"id": "a", "value": None})
        with pytest.raises(asyncpg.UniqueViolationError):
            await store.upsert(table, {"id": "b", "value": None})

    async def test_now_as_a_default_writes_the_instant(self, store: BigQueryL3Backend) -> None:
        table = _use(store, _things("stamped", Column("seen", DATETIMETZ_TYPE, server_default="now()")))
        await store.upsert(table, {"id": "a", "value": "v"})
        row = await store.fetch_one(table, {"id": "a"})
        assert row is not None
        assert row["seen"].utcoffset() is not None

    async def test_health_answers_while_bigquery_does(self, store: BigQueryL3Backend) -> None:
        await store.health()


class TestTwoWriters:
    """two stores, each with a client of its own, writing one table at once, as two processes do."""

    async def test_concurrent_first_writes_of_one_key_leave_one_row(
        self, store: BigQueryL3Backend, other: BigQueryL3Backend
    ) -> None:
        schema = _things("one_key")
        table = _use(store, schema)
        _use(other, schema)
        await store.fetch_one(table, {"id": "a"})
        await asyncio.gather(
            *(writer.upsert(table, {"id": "a", "value": str(i)}) for i, writer in enumerate([store, other] * 2)),
        )
        rows = await store.fetch(f"SELECT id FROM {table}")  # noqa: S608 - a test's table
        assert rows == [{"id": "a"}]

    async def test_concurrent_inserts_of_one_key_into_a_raising_table_land_once(
        self, store: BigQueryL3Backend, other: BigQueryL3Backend
    ) -> None:
        schema = _things("one_insert", on_conflict="raise")
        table = _use(store, schema)
        _use(other, schema)
        await store.fetch_one(table, {"id": "a"})
        outcomes = await asyncio.gather(
            store.upsert(table, {"id": "a", "value": "first"}),
            other.upsert(table, {"id": "a", "value": "second"}),
            return_exceptions=True,
        )
        assert sorted(type(outcome).__name__ for outcome in outcomes) == ["UniqueViolationError", "int"]
        assert len(await store.fetch(f"SELECT id FROM {table}")) == 1  # noqa: S608 - a test's table

    async def test_concurrent_writes_of_distinct_keys_all_land(
        self, store: BigQueryL3Backend, other: BigQueryL3Backend
    ) -> None:
        schema = _things("distinct_keys")
        table = _use(store, schema)
        _use(other, schema)
        await store.fetch_one(table, {"id": "k0"})
        await asyncio.gather(
            *(writer.upsert(table, {"id": f"k{i}", "value": str(i)}) for i, writer in enumerate([store, other] * 3)),
        )
        assert await _ids(store, table) == [f"k{i}" for i in range(6)]

    async def test_concurrent_writers_of_one_unique_value_land_once(
        self, store: BigQueryL3Backend, other: BigQueryL3Backend
    ) -> None:
        schema = _things("one_value", unique_constraints=(UniqueConstraintDef("l3s_one_value_key", ("value",)),))
        table = _use(store, schema)
        _use(other, schema)
        await store.fetch_one(table, {"id": "a"})
        outcomes = await asyncio.gather(
            store.upsert(table, {"id": "a", "value": "wanted"}),
            other.upsert(table, {"id": "b", "value": "wanted"}),
            return_exceptions=True,
        )
        assert sorted(type(outcome).__name__ for outcome in outcomes) == ["UniqueViolationError", "int"]
        assert len(await store.scan(table)) == 1

    async def test_read_modify_write_under_the_fence_loses_no_increment(
        self, store: BigQueryL3Backend, other: BigQueryL3Backend
    ) -> None:
        schema = _counted("counter")
        table = _use(store, schema)
        _use(other, schema)
        await store.upsert(table, {"id": "n", "n": 0, "date_updated": datetime.now(UTC)}, cas=None)

        async def increment(writer: BigQueryL3Backend) -> None:
            while True:
                row = await writer.fetch_one(table, {"id": "n"})
                assert row is not None
                written = await writer.upsert(
                    table,
                    {"id": "n", "n": row["n"] + 1, "date_updated": datetime.now(UTC)},
                    cas=row["date_updated"],
                )
                if written == 1:
                    return

        await asyncio.gather(*(increment(writer) for writer in [store, other] * 3))
        row = await store.fetch_one(table, {"id": "n"})
        assert row is not None
        assert row["n"] == 6

    async def test_an_open_transaction_is_unseen_and_holds_other_writers_until_it_ends(
        self, store: BigQueryL3Backend, other: BigQueryL3Backend
    ) -> None:
        schema = _things("held")
        table = _use(store, schema)
        _use(other, schema)
        await store.upsert(table, {"id": "a", "value": "committed"})
        async with store.transaction() as conn:
            await store.delete(table, {"id": "a"}, conn=conn)
            await store.upsert(table, {"id": "t", "value": "in the transaction"}, conn=conn)
            # another reader sees the last commit, and does not wait
            assert await other.fetch_one(table, {"id": "a"}) == {"id": "a", "value": "committed"}
            assert await other.fetch_one(table, {"id": "t"}) is None
            waiting = asyncio.ensure_future(other.upsert(table, {"id": "o", "value": "other"}))
            await asyncio.sleep(8)
            # the other store's write is refused and tried again for as long as the transaction is open
            assert not waiting.done()
        assert await waiting == 1
        assert await _ids(store, table) == ["o", "t"]


class TestTransactions:
    async def test_a_statement_that_fails_leaves_the_transaction_failed_and_nothing_kept(
        self, store: BigQueryL3Backend
    ) -> None:
        unique = (UniqueConstraintDef("l3s_failing_value_key", ("value",)),)
        table = _use(store, _things("failing", unique_constraints=unique))
        await store.upsert(table, {"id": "a", "value": "held"})
        async with store.transaction() as conn:
            await store.upsert(table, {"id": "b", "value": "fine"}, conn=conn)
            with pytest.raises(asyncpg.UniqueViolationError):
                await store.upsert(table, {"id": "c", "value": "held"}, conn=conn)
            with pytest.raises(asyncpg.InFailedSQLTransactionError):
                await store.fetch_one(table, {"id": "b"}, conn=conn)
            with pytest.raises(asyncpg.InFailedSQLTransactionError):
                await store.upsert(table, {"id": "d", "value": "later"}, conn=conn)
        # the block swallowed the failures and ended cleanly: nothing of it is kept all the same
        assert await _ids(store, table) == ["a"]
        await store.upsert(table, {"id": "e", "value": "after"})
        assert await _ids(store, table) == ["a", "e"]

    async def test_a_transaction_past_its_limit_is_refused_and_rolled_back(self) -> None:
        schema = _things("limited")
        async with _opened(transaction_limit=1.0) as hurried:
            table = _use(hurried, schema)
            await hurried.upsert(table, {"id": "a", "value": "before"})
            with pytest.raises(asyncpg.PostgresError) as refused:
                async with hurried.transaction() as conn:
                    await asyncio.sleep(1.5)
                    await hurried.upsert(table, {"id": "b", "value": "too late"}, conn=conn)
            assert refused.value.sqlstate == "25P04"
            await hurried.upsert(table, {"id": "c", "value": "after"})
            assert await _ids(hurried, table) == ["a", "c"]

    async def test_a_transaction_its_process_abandoned_is_ended_by_a_blocked_writer(
        self, store: BigQueryL3Backend
    ) -> None:
        schema = _things("abandoned")
        table = _use(store, schema)
        await store.upsert(table, {"id": "a", "value": "before"})
        project, dataset = _dataset()
        client = bigquery.Client(project=project)

        def abandon() -> str:
            """open a transaction that takes the table's lock row, as a writer does, and walk away from it."""
            begun = client.query("BEGIN TRANSACTION", job_config=bigquery.QueryJobConfig(create_session=True))
            begun.result()
            session = begun.session_info.session_id
            config = bigquery.QueryJobConfig(
                connection_properties=[bigquery.ConnectionProperty("session_id", session)],
                default_dataset=bigquery.DatasetReference(project, dataset),
            )
            client.query(lock_update(table), job_config=config).result()
            return str(session)

        def end(session: str) -> None:
            config = bigquery.QueryJobConfig(connection_properties=[bigquery.ConnectionProperty("session_id", session)])
            client.query("CALL BQ.ABORT_SESSION()", job_config=config).result()

        session = await asyncio.to_thread(abandon)
        try:
            # a store whose transactions live a second: the abandoned one is past any transaction's life once it
            # is half a minute old, and the writer it blocks then rolls it back
            async with _opened(transaction_limit=1.0, write_wait=180.0) as rescuer:
                _use(rescuer, schema)
                assert await rescuer.upsert(table, {"id": "b", "value": "after"}) == 1
            assert await _ids(store, table) == ["a", "b"]
        finally:
            with contextlib.suppress(google_exceptions.GoogleAPICallError):
                # the rescuer ended it, so BigQuery refuses this; it ends the session when the test failed first
                await asyncio.to_thread(end, session)
            client.close()  # type: ignore[no-untyped-call]

    async def test_a_table_first_used_inside_a_transaction_is_written_in_it(self, store: BigQueryL3Backend) -> None:
        # registered and never used: the transaction stores it before it begins
        table = _use(store, _things("first_used_inside"))
        async with store.transaction() as conn:
            await store.upsert(table, {"id": "a", "value": "1"}, conn=conn)
            assert await store.fetch_one(table, {"id": "a"}, conn=conn) == {"id": "a", "value": "1"}
        assert await _ids(store, table) == ["a"]

    async def test_a_table_registered_after_the_transaction_began_is_refused_saying_so(
        self, store: BigQueryL3Backend
    ) -> None:
        held = _use(store, _things("held_before"))
        late = _things("registered_late")
        with pytest.raises(RuntimeError, match="created or changed after the transaction began"):
            async with store.transaction() as conn:
                await store.upsert(held, {"id": "a", "value": "1"}, conn=conn)
                await store.upsert(_use(store, late), {"id": "b", "value": "2"}, conn=conn)
        # the transaction wrote nothing and made no table it could not read; run again, it stores both first
        assert await _ids(store, held) == []
        async with store.transaction() as conn:
            await store.upsert(held, {"id": "a", "value": "1"}, conn=conn)
            await store.upsert(late.name, {"id": "b", "value": "2"}, conn=conn)
        assert await _ids(store, held) == ["a"]
        assert await _ids(store, late.name) == ["b"]

    async def test_a_transaction_cancelled_mid_statement_rolls_back_whole(self, store: BigQueryL3Backend) -> None:
        table = _use(store, _things("cancelled_transaction"))
        await store.fetch_one(table, {"id": "a"})
        written = asyncio.Event()

        async def transaction() -> None:
            async with store.transaction() as conn:
                await store.upsert(table, {"id": "a", "value": "1"}, conn=conn)
                written.set()
                await store.upsert(table, {"id": "b", "value": "2"}, conn=conn)

        running = asyncio.ensure_future(transaction())
        await written.wait()
        await asyncio.sleep(0.5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await store.upsert(table, {"id": "c", "value": "3"})
        assert await _ids(store, table) == ["c"]

    async def test_a_cancelled_write_ends_whole_and_the_next_write_lands(self, store: BigQueryL3Backend) -> None:
        table = _use(store, _things("cancelled_write"))
        await store.fetch_one(table, {"id": "a"})
        rows = [{"id": f"k{i}", "value": str(i)} for i in range(50)]
        writing = asyncio.ensure_future(store.upsert_many(table, rows, max_rows=1000, max_bytes=1_000_000))
        await asyncio.sleep(1.0)
        writing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writing
        assert await store.upsert(table, {"id": "after", "value": "x"}) == 1
        ids = await _ids(store, table)
        # the cancelled job wrote every row or none
        assert ids in (["after"], sorted(["after", *(row["id"] for row in rows)]))


class TestRawStatements:
    async def test_a_batch_in_one_transaction_commits_whole_and_answers_its_tags(
        self, store: BigQueryL3Backend
    ) -> None:
        table = _use(store, _things("batched"))
        insert = f"INSERT INTO {table} (id, value) VALUES ($1, $2)"  # noqa: S608 - a test's table
        tags = await store.execute_batch(
            [{"query": insert, "params": ["a", "1"]}, {"query": insert, "params": ["b", "2"]}],
        )
        assert tags == ["INSERT 0 1", "INSERT 0 1"]
        assert await _ids(store, table) == ["a", "b"]

    async def test_a_batch_in_one_transaction_writes_nothing_when_a_statement_fails(
        self, store: BigQueryL3Backend
    ) -> None:
        table = _use(store, _things("batch_failed"))
        insert = f"INSERT INTO {table} (id, value) VALUES ($1, $2)"  # noqa: S608 - a test's table
        with pytest.raises(asyncpg.NotNullViolationError):
            await store.execute_batch(
                [{"query": insert, "params": ["a", "1"]}, {"query": insert, "params": [None, "2"]}],
            )
        assert await _ids(store, table) == []

    async def test_a_batch_outside_a_transaction_keeps_the_statements_before_a_failure(
        self, store: BigQueryL3Backend
    ) -> None:
        table = _use(store, _things("batch_loose"))
        insert = f"INSERT INTO {table} (id, value) VALUES ($1, $2)"  # noqa: S608 - a test's table
        with pytest.raises(asyncpg.NotNullViolationError):
            await store.execute_batch(
                [{"query": insert, "params": ["a", "1"]}, {"query": insert, "params": [None, "2"]}],
                transaction=False,
            )
        assert await _ids(store, table) == ["a"]

    async def test_statements_on_a_transactions_connection_roll_back_with_it(self, store: BigQueryL3Backend) -> None:
        table = _use(store, _things("raw_rolled_back"))
        insert = f"INSERT INTO {table} (id, value) VALUES ($1, $2)"  # noqa: S608 - a test's table
        value = f"SELECT value FROM {table} WHERE id = $1::text"  # noqa: S608 - a test's table
        with pytest.raises(RuntimeError, match="abandoned"):
            async with store.transaction() as conn:
                assert await conn.execute(insert, "a", "1") == "INSERT 0 1"
                assert await conn.execute(f"UPDATE {table} SET value = $1 WHERE id = $2", "2", "a") == "UPDATE 1"  # noqa: S608 - a test's table
                # the connection reads its own uncommitted writes, with the Postgres cast rewritten
                assert await conn.fetchval(value, "a") == "2"
                assert await conn.fetchrow(value, "a") == {"value": "2"}
                assert await conn.fetch(f"SELECT id FROM {table}") == [{"id": "a"}]  # noqa: S608 - a test's table
                raise RuntimeError("abandoned")
        assert await _ids(store, table) == []

    async def test_statements_on_an_acquired_connection_commit_each_on_its_own(self, store: BigQueryL3Backend) -> None:
        table = _use(store, _things("raw_acquired"))
        insert = f"INSERT INTO {table} (id, value) VALUES ($1, $2)"  # noqa: S608 - a test's table
        with pytest.raises(RuntimeError, match="abandoned"):
            async with store.acquire() as conn:
                await conn.execute(insert, "a", "1")
                # committed already: another read sees it while the block is still open
                assert await store.fetchval(f"SELECT value FROM {table} WHERE id = $1", "a") == "1"  # noqa: S608 - a test's table
                raise RuntimeError("abandoned")
        assert await _ids(store, table) == ["a"]

    async def test_a_transaction_opened_on_an_acquired_connection_rolls_back_whole(
        self, store: BigQueryL3Backend
    ) -> None:
        table = _use(store, _things("raw_by_hand"))
        insert = f"INSERT INTO {table} (id, value) VALUES ($1, $2)"  # noqa: S608 - a test's table
        async with store.acquire() as conn:
            with pytest.raises(RuntimeError, match="abandoned"):
                async with conn.transaction():
                    await conn.execute(insert, "a", "1")
                    raise RuntimeError("abandoned")
            await conn.execute(insert, "b", "2")
        assert await _ids(store, table) == ["b"]

    async def test_a_parameter_is_typed_by_the_column_the_statement_sets_it_against(
        self, store: BigQueryL3Backend
    ) -> None:
        table = _use(
            store,
            _things(
                "raw_typed", Column("data", JSONB_TYPE, nullable=True), Column("seen", DATETIMETZ_TYPE, nullable=True)
            ),
        )
        await store.execute(
            f"INSERT INTO {table} (id, value, data, seen) VALUES ($1, $2, $3, $4)",  # noqa: S608 - a test's table
            "a",
            None,
            '{"n": 1}',
            None,
        )
        # a text bound to a JSON column, and a null bound to an instant's column: each typed by its column
        await store.execute(f"UPDATE {table} SET data = $1, seen = $2 WHERE id = $3", {"n": 2}, None, "a")  # noqa: S608 - a test's table
        row = await store.fetch_one(table, {"id": "a"})
        assert row is not None
        assert (row["value"], row["data"], row["seen"]) == (None, {"n": 2}, None)

    async def test_a_comparison_with_every_element_of_an_array_reads_the_rows_named(
        self, store: BigQueryL3Backend
    ) -> None:
        table = _use(store, _things("raw_any"))
        await store.upsert_many(
            table, [{"id": key, "value": key.upper()} for key in "abcd"], max_rows=100, max_bytes=1_000_000
        )
        chosen = await store.fetch(f"SELECT id FROM {table} WHERE id = ANY($1) ORDER BY id", ["a", "c", "z"])  # noqa: S608 - a test's table
        assert [row["id"] for row in chosen] == ["a", "c"]
        others = await store.fetch(f"SELECT id FROM {table} WHERE id <> ALL($1::text[]) ORDER BY id", ["a", "c"])  # noqa: S608 - a test's table
        assert [row["id"] for row in others] == ["b", "d"]
        assert await store.fetch(f"SELECT id FROM {table} WHERE id = ANY($1)", []) == []  # noqa: S608 - a test's table
        inner = f"SELECT id FROM {table} WHERE id = ANY(SELECT id FROM {table} WHERE value = $1)"  # noqa: S608 - a test's table
        assert [row["id"] for row in await store.fetch(inner, "B")] == ["b"]

    async def test_a_statement_postgres_alone_runs_is_refused_before_any_job(self, store: BigQueryL3Backend) -> None:
        table = _use(store, _things("raw_refused"))
        with pytest.raises(ValueError, match="RETURNING has no BigQuery form"):
            await store.fetch(f"DELETE FROM {table} WHERE id = $1 RETURNING id", "a")  # noqa: S608 - a test's table
        with pytest.raises(ValueError, match="ON CONFLICT has no BigQuery form"):
            await store.execute(
                f"INSERT INTO {table} (id) VALUES ($1) ON CONFLICT (id) DO NOTHING",  # noqa: S608 - a test's table
                "a",
            )
        # refused before the table was stored or a job sent: nothing was written
        assert await _ids(store, table) == []


class TestWritesLargerThanOneJob:
    async def test_rows_that_fill_several_jobs_all_land_and_a_scan_reads_them_a_page_at_a_time(
        self, store: BigQueryL3Backend
    ) -> None:
        table = _use(store, _things("many"))
        # two columns a row and 8,000 parameters a job: three jobs, in one transaction; a scan reads 5,000 a page
        rows = [{"id": f"k{i:05d}", "value": str(i)} for i in range(9000)]
        assert await store.upsert_many(table, rows, max_rows=5000, max_bytes=64 * 1024 * 1024) == 9000
        read = await store.scan(table)
        assert [row["id"] for row in read] == [row["id"] for row in rows]
        assert read[-1] == {"id": "k08999", "value": "8999"}


_SIZED_ROWS = 100_000
_SIZED_ROUNDS = 2


def _fill(table: str) -> None:
    """give ``table`` its rows in one statement: each a key and a value of its own."""
    project, dataset = _dataset()
    client = bigquery.Client(project=project)
    try:
        client.query(
            f"INSERT INTO `{project}.{dataset}.{table}` (id, value) "  # noqa: S608 - a test's table
            f"SELECT CAST(n AS STRING), CAST(n AS STRING) FROM UNNEST(GENERATE_ARRAY(1, {_SIZED_ROWS})) AS n"
        ).result()
    finally:
        client.close()  # type: ignore[no-untyped-call]


def _by_hand(table: str) -> list[Any]:
    """the statements a store runs to widen ``table`` and check its new constraint, sent bare; the row it then
    reads."""
    project, dataset = _dataset()
    client = bigquery.Client(project=project)
    name = f"`{project}.{dataset}.{table}`"
    try:
        for statement in (
            f"ALTER TABLE {name} ADD COLUMN tries INT64",
            f"ALTER TABLE {name} ALTER COLUMN tries SET DEFAULT 0",
            f"UPDATE {name} SET tries = 0 WHERE tries IS NULL",  # noqa: S608 - a test's table
            f"SELECT 1 FROM {name} WHERE value IS NOT NULL GROUP BY value HAVING COUNT(*) > 1 LIMIT 1",  # noqa: S608 - a test's table
        ):
            client.query(statement).result()
        return list(client.query(f"SELECT id, value, tries FROM {name} WHERE id = '7'").result())  # noqa: S608 - a test's table
    finally:
        client.close()  # type: ignore[no-untyped-call]


async def test_ensure_table_speed_at_real_size() -> None:
    """``_fill_default``'s write of a new column's default into every stored row and ``_refuse_stored_duplicates``'s
    one grouping of them, reached through the first use of a table declared wider and newly unique, against the
    same statements sent by hand to a table of the same rows, interleaved."""
    best_path = best_bare = float("inf")
    for index in range(_SIZED_ROUNDS):
        narrow = _things(f"sized_path_{index}")
        bare = _things(f"sized_bare_{index}")
        async with _opened() as first:
            for schema in (narrow, bare):
                assert await first.fetch_one(_use(first, schema), {"id": "7"}) is None
                await asyncio.to_thread(_fill, schema.name)
        wider = _things(
            f"sized_path_{index}",
            Column("tries", INT_TYPE, server_default="0"),
            unique_constraints=(UniqueConstraintDef(f"l3s_sized_path_{index}_value_key", ("value",)),),
        )
        async with _opened() as second:
            table = _use(second, wider)
            began = time.perf_counter()
            row = await second.fetch_one(table, {"id": "7"})
            best_path = min(best_path, time.perf_counter() - began)
        assert row == {"id": "7", "value": "7", "tries": 0}
        began = time.perf_counter()
        by_hand = await asyncio.to_thread(_by_hand, bare.name)
        best_bare = min(best_bare, time.perf_counter() - began)
        assert [tuple(found.values()) for found in by_hand] == [("7", "7", 0)]
    problem = budget_problem(f"the first use of a widened table of {_SIZED_ROWS} rows", best_path, best_bare)
    assert problem is None, problem
