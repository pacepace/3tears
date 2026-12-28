"""the BigQuery store's own rules, over a client that answers from a script: which jobs a call sends, in which
session, and what a refusal does to a transaction. What BigQuery itself does with those jobs is the live contract's
(``tests/integration/test_bigquery_l3_contract_live.py``)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from google.api_core import exceptions as google_exceptions
from google.cloud import bigquery
from google.cloud.bigquery.table import Row

from packages.core.tests.unit.backends.bigquery_refusals import google_refusal
from threetears.core.backends.bigquery import store as store_module
from threetears.core.backends.bigquery.ddl import BigQueryStoreFormatError
from threetears.core.backends.bigquery.store import BigQueryL3Backend
from threetears.core.backends.row_filter import Membership, RowFilter
from threetears.core.collections.schema_backed import (
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    UniqueConstraint,
)
from threetears.core.ddl.row_epoch import ROW_STAMPED, row_versions
from threetears.core.exceptions import DataLayerUnavailableError

_ABORT = (
    "Transaction is aborted due to concurrent update against table proj:ds.things. "
    "Blocking job: proj:US.job_held under transaction: txn-1"
)


class _SessionInfo:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id


class _Job:
    """a query job as the client hands it back."""

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        affected: int | None = None,
        session: str | None = None,
        refusal: Exception | None = None,
        created: datetime | None = None,
    ) -> None:
        self._rows = rows or []
        self.num_dml_affected_rows = affected
        self.session_info = _SessionInfo(session) if session is not None else None
        self._refusal = refusal
        self.created = created

    def result(self) -> list[Row]:
        if self._refusal is not None:
            raise self._refusal
        return [Row(tuple(row.values()), {name: index for index, name in enumerate(row)}) for row in self._rows]

    def cancel(self) -> bool:
        return True


class _Sent:
    """one job the store sent."""

    def __init__(self, sql: str, config: bigquery.QueryJobConfig) -> None:
        self.sql = sql
        self.opens_session = bool(config.create_session)
        properties = config.connection_properties or []
        self.session = properties[0].value if properties else None
        self.parameters = {parameter.name: getattr(parameter, "value", None) for parameter in config.query_parameters}
        self.kinds = {parameter.name: getattr(parameter, "type_", None) for parameter in config.query_parameters}


class _Client:
    """the part of ``bigquery.Client`` the store uses; ``answer`` decides what each job returns."""

    def __init__(self, answer: Callable[[_Sent], _Job | None] | None = None) -> None:
        self.project = "proj"
        self.location = "US"
        self.sent: list[_Sent] = []
        self.closed = False
        self.jobs: dict[str, _Job] = {}
        self._answer = answer or (lambda sent: None)

    def query(
        self, sql: str, *, job_config: bigquery.QueryJobConfig, job_retry: Any, job_id: str | None = None
    ) -> _Job:
        sent = _Sent(sql, job_config)
        self.sent.append(sent)
        answered = self._answer(sent)
        if answered is not None:
            return answered
        if sql == "BEGIN TRANSACTION":
            return _Job(session=f"s-{len(self.sent)}")
        if sql.startswith("DECLARE"):
            return _Job([{"n": 1}])
        return _Job(affected=1)

    def get_job(self, job_id: str, *, project: str | None = None, location: str | None = None) -> _Job:
        return self.jobs[job_id]

    def close(self) -> None:
        self.closed = True

    def statements(self) -> list[str]:
        return [sent.sql for sent in self.sent]


def _schema(name: str = "things", **options: Any) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[
            Column("id", STRING_TYPE),
            Column("label", STRING_TYPE, nullable=True),
            Column("n", INT_TYPE, nullable=True),
        ],
        **options,
    )


@pytest.fixture(autouse=True)
def ensured(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """the tables the store asked to have created or checked; no test here creates one."""
    asked: list[str] = []

    def ensure(client: Any, dataset: Any, table: str, schema: TableSchema) -> None:
        asked.append(table)

    monkeypatch.setattr(store_module, "ensure_table", ensure)
    return asked


def _store(client: _Client, **options: Any) -> BigQueryL3Backend:
    store = BigQueryL3Backend(client, "ds", **options)  # type: ignore[arg-type]
    store.register_schema("things", _schema())
    return store


def _abort() -> google_exceptions.BadRequest:
    return google_refusal(google_exceptions.BadRequest, _ABORT)


class TestTables:
    async def test_registering_a_schema_asks_bigquery_nothing(self, ensured: list[str]) -> None:
        client = _Client()
        _store(client)
        assert ensured == []
        assert client.sent == []

    async def test_a_table_is_created_or_checked_once_on_its_first_use(self, ensured: list[str]) -> None:
        store = _store(_Client())
        await store.fetch_one("things", {"id": "a"})
        await store.fetch_one("things", {"id": "b"})
        assert ensured == ["things"]

    async def test_registering_a_changed_schema_checks_the_table_again(self, ensured: list[str]) -> None:
        store = _store(_Client())
        await store.fetch_one("things", {"id": "a"})
        store.register_schema("things", _schema())
        await store.fetch_one("things", {"id": "a"})
        wider = TableSchema(
            name="things",
            primary_key="id",
            columns=[*_schema().columns, Column("more", STRING_TYPE, nullable=True)],
        )
        store.register_schema("things", wider)
        await store.fetch_one("things", {"id": "a"})
        assert ensured == ["things", "things"]

    async def test_one_tables_slow_setup_holds_neither_another_tables_nor_a_registration(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if one lock is held across a table's setup jobs: a registration, which a collection makes on the
        event loop, and every other table's first use would wait out jobs that take seconds."""
        entered, release = threading.Event(), threading.Event()
        asked: list[str] = []

        def ensure(client: Any, dataset: Any, table: str, schema: TableSchema) -> None:
            asked.append(table)
            if table == "things":
                entered.set()
                assert release.wait(30)

        monkeypatch.setattr(store_module, "ensure_table", ensure)
        store = _store(_Client())
        slow = asyncio.create_task(store.fetch_one("things", {"id": "a"}))
        try:
            assert await asyncio.to_thread(entered.wait, 30)
            await asyncio.wait_for(asyncio.to_thread(store.register_schema, "others", _schema("others")), 10)
            await asyncio.wait_for(store.fetch_one("others", {"id": "a"}), 10)
            assert asked == ["things", "others"]
            assert not slow.done()
        finally:
            release.set()
        await slow

    async def test_a_schema_registered_while_its_table_is_checked_is_checked_on_the_next_use(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a check that began under the older schema marks the table checked for the newer one."""
        entered, release = threading.Event(), threading.Event()
        asked: list[TableSchema] = []

        def ensure(client: Any, dataset: Any, table: str, schema: TableSchema) -> None:
            asked.append(schema)
            if len(asked) == 1:
                entered.set()
                assert release.wait(30)

        monkeypatch.setattr(store_module, "ensure_table", ensure)
        store = _store(_Client())
        wider = TableSchema(
            name="things",
            primary_key="id",
            columns=[*_schema().columns, Column("more", STRING_TYPE, nullable=True)],
        )
        first = asyncio.create_task(store.fetch_one("things", {"id": "a"}))
        try:
            assert await asyncio.to_thread(entered.wait, 30)
            store.register_schema("things", wider)
        finally:
            release.set()
        await first
        await store.fetch_one("things", {"id": "a"})
        assert asked == [_schema(), wider]

    async def test_a_table_with_no_schema_is_refused(self, ensured: list[str]) -> None:
        store = _store(_Client())
        with pytest.raises(ValueError, match="no schema registered for 'other'"):
            await store.fetch_one("other", {"id": "a"})

    async def test_a_stamped_table_is_refused_at_registration(self) -> None:
        store = _store(_Client())
        with pytest.raises(BigQueryStoreFormatError, match="stamps its rows with an epoch"):
            store.register_schema("stamped", _schema("stamped", row_epoch=ROW_STAMPED))

    async def test_a_versioned_table_is_refused_at_registration(self) -> None:
        store = _store(_Client())
        with pytest.raises(BigQueryStoreFormatError, match="keeps every version of a row"):
            store.register_schema("versions", _schema("versions", row_epoch=row_versions("label")))

    async def test_the_dataset_is_named_with_its_project(self) -> None:
        assert _store(_Client()).dataset == "proj.ds"
        assert BigQueryL3Backend(_Client(), "other.ds").dataset == "other.ds"  # type: ignore[arg-type]


class TestLife:
    async def test_a_closed_store_refuses_statements(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        store.close()
        assert not store.is_open
        with pytest.raises(RuntimeError, match="is not open"):
            await store.fetch_one("things", {"id": "a"})
        with pytest.raises(RuntimeError, match="is not open"):
            await store.health()
        with pytest.raises(RuntimeError, match="is not open"):
            async with store.transaction():
                pass
        assert client.sent == []

    async def test_close_leaves_a_client_the_store_was_given_open(self) -> None:
        client = _Client()
        _store(client).close()
        assert not client.closed

    async def test_close_closes_a_client_the_store_owns(self) -> None:
        client = _Client()
        async with _store(client, owns_client=True):
            pass
        assert client.closed

    async def test_health_asks_bigquery_to_answer(self) -> None:
        client = _Client()
        await _store(client).health()
        assert client.statements() == ["SELECT 1"]


class TestAWriteOnItsOwn:
    async def test_a_write_that_may_insert_is_one_script_in_its_own_transaction(self, ensured: list[str]) -> None:
        client = _Client(lambda sent: _Job([{"n": 1}]) if sent.sql.startswith("DECLARE") else None)
        affected = await _store(client).upsert("things", {"id": "a", "label": "x"})
        assert affected == 1
        (sent,) = client.sent
        assert sent.session is None
        assert "BEGIN TRANSACTION;" in sent.sql
        assert "UPDATE `things__tt3_lock`" in sent.sql
        assert "COMMIT TRANSACTION;" in sent.sql

    async def test_a_delete_is_one_statement(self, ensured: list[str]) -> None:
        client = _Client()
        await _store(client).delete("things", {"id": "a"})
        (sent,) = client.sent
        assert sent.sql.startswith("DELETE FROM `things`")
        assert sent.session is None

    async def test_a_write_another_writer_ended_is_sent_again(
        self, ensured: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refusals = [_abort(), _abort()]
        client = _Client(lambda sent: _Job(refusal=refusals.pop()) if refusals else None)
        client.jobs["job_held"] = _Job(created=datetime.now(UTC))
        assert await _store(client).upsert("things", {"id": "a"}) == 1
        assert len(client.sent) == 3

    async def test_a_write_still_blocked_past_the_wait_raises_the_serialization_error(self, ensured: list[str]) -> None:
        client = _Client(lambda sent: _Job(refusal=_abort()))
        client.jobs["job_held"] = _Job(created=datetime.now(UTC))
        with pytest.raises(asyncpg.SerializationError, match="concurrent update"):
            await _store(client, write_wait=0.0).upsert("things", {"id": "a"})
        assert len(client.sent) == 1

    async def test_a_unique_violation_is_not_retried(self, ensured: list[str]) -> None:
        schema = _schema(unique_constraints=(UniqueConstraint("things_label_key", "label"),))
        client = _Client(
            lambda sent: _Job(refusal=google_refusal(google_exceptions.BadRequest, "3tears:23505:things_label_key")),
        )
        store = _store(client)
        store.register_schema("things", schema)
        with pytest.raises(asyncpg.UniqueViolationError, match="things_label_key"):
            await store.upsert("things", {"id": "a", "label": "x"})
        assert len(client.sent) == 1

    async def test_a_blocking_transaction_younger_than_the_limit_is_left_alone(self, ensured: list[str]) -> None:
        refusals = [_abort()]
        client = _Client(lambda sent: _Job(refusal=refusals.pop()) if refusals else None)
        client.jobs["job_held"] = _Job(session="s-other", created=datetime.now(UTC) - timedelta(seconds=200))
        await _store(client).upsert("things", {"id": "a"})
        assert "ROLLBACK TRANSACTION" not in client.statements()

    async def test_a_blocking_transaction_older_than_the_limit_is_rolled_back(self, ensured: list[str]) -> None:
        refusals = [_abort()]
        client = _Client(lambda sent: _Job(refusal=refusals.pop()) if refusals else None)
        client.jobs["job_held"] = _Job(session="s-other", created=datetime.now(UTC) - timedelta(seconds=400))
        await _store(client).upsert("things", {"id": "a"})
        ended = [(sent.sql, sent.session) for sent in client.sent[1:3]]
        assert ended == [("ROLLBACK TRANSACTION", "s-other"), ("CALL BQ.ABORT_SESSION()", "s-other")]

    async def test_a_blocking_write_that_holds_no_session_is_left_alone(self, ensured: list[str]) -> None:
        refusals = [_abort()]
        client = _Client(lambda sent: _Job(refusal=refusals.pop()) if refusals else None)
        client.jobs["job_held"] = _Job(created=datetime.now(UTC) - timedelta(seconds=4000))
        await _store(client).upsert("things", {"id": "a"})
        assert "ROLLBACK TRANSACTION" not in client.statements()

    async def test_a_blocker_that_cannot_be_looked_up_does_not_stop_the_retry(self, ensured: list[str]) -> None:
        refusals = [_abort()]
        client = _Client(lambda sent: _Job(refusal=refusals.pop()) if refusals else None)
        assert await _store(client).upsert("things", {"id": "a"}) == 1


class TestTransactions:
    async def test_a_transaction_is_a_session_committed_and_ended(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        async with store.transaction() as conn:
            await store.upsert("things", {"id": "a"}, conn=conn)
            await store.delete("things", {"id": "b"}, conn=conn)
        begin, upsert, delete, commit, abort = client.sent
        assert begin.sql == "BEGIN TRANSACTION"
        assert begin.opens_session
        assert begin.session is None
        # inside a transaction the script neither begins nor commits
        assert "BEGIN TRANSACTION;" not in upsert.sql
        assert "COMMIT TRANSACTION;" not in upsert.sql
        assert "UPDATE `things__tt3_lock`" in upsert.sql
        assert delete.sql.startswith("DELETE FROM `things`")
        assert commit.sql == "COMMIT TRANSACTION"
        assert abort.sql == "CALL BQ.ABORT_SESSION()"
        assert {sent.session for sent in client.sent[1:]} == {"s-1"}

    async def test_a_block_that_raises_is_rolled_back(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        with pytest.raises(KeyError):
            async with store.transaction() as conn:
                await store.upsert("things", {"id": "a"}, conn=conn)
                raise KeyError("stop")
        assert client.statements()[-2:] == ["ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]
        assert "COMMIT TRANSACTION" not in client.statements()

    async def test_a_cancelled_block_is_rolled_back_before_the_cancellation_is_raised(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        inside = asyncio.Event()

        async def work() -> None:
            async with store.transaction():
                inside.set()
                await asyncio.sleep(60)

        task = asyncio.ensure_future(work())
        await inside.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.statements() == ["BEGIN TRANSACTION", "ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]

    async def test_a_statement_that_fails_leaves_the_transaction_failed(self, ensured: list[str]) -> None:
        client = _Client(lambda sent: _Job(refusal=_abort()) if sent.sql.startswith("DECLARE") else None)
        store = _store(client)
        async with store.transaction() as conn:
            # raised to the caller, never retried: the store cannot replay the block
            with pytest.raises(asyncpg.SerializationError):
                await store.upsert("things", {"id": "a"}, conn=conn)
            sent = len(client.sent)
            with pytest.raises(asyncpg.InFailedSQLTransactionError):
                await store.fetch_one("things", {"id": "a"}, conn=conn)
            with pytest.raises(asyncpg.InFailedSQLTransactionError):
                await conn.execute("UPDATE things SET n = $1", 1)
            assert len(client.sent) == sent
        # a block that swallowed the failure still does not commit
        assert client.statements()[-2:] == ["ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]
        assert "COMMIT TRANSACTION" not in client.statements()

    async def test_a_transaction_past_the_limit_refuses_statements_and_rolls_back(
        self, ensured: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _Client()
        store = _store(client, transaction_limit=10.0)
        clock = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        with pytest.raises(asyncpg.PostgresError) as refused:
            async with store.transaction() as conn:
                clock[0] += 11
                await store.upsert("things", {"id": "a"}, conn=conn)
        assert refused.value.sqlstate == "25P04"
        assert client.statements() == ["BEGIN TRANSACTION", "ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]

    async def test_a_clean_block_past_the_limit_is_rolled_back_and_says_so(
        self, ensured: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _Client()
        store = _store(client, transaction_limit=10.0)
        clock = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        with pytest.raises(asyncpg.PostgresError) as refused:
            async with store.transaction() as conn:
                await store.upsert("things", {"id": "a"}, conn=conn)
                clock[0] += 11
        assert refused.value.sqlstate == "25P04"
        assert "COMMIT TRANSACTION" not in client.statements()
        assert client.statements()[-2:] == ["ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]

    async def test_a_commit_bigquery_refuses_is_rolled_back_and_raised(self, ensured: list[str]) -> None:
        client = _Client(lambda sent: _Job(refusal=_abort()) if sent.sql == "COMMIT TRANSACTION" else None)
        store = _store(client)
        with pytest.raises(asyncpg.SerializationError):
            async with store.transaction() as conn:
                await store.upsert("things", {"id": "a"}, conn=conn)
        assert client.statements()[-3:] == ["COMMIT TRANSACTION", "ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]

    async def test_a_rollback_bigquery_refuses_does_not_hide_the_block_s_error(self, ensured: list[str]) -> None:
        refusal = google_refusal(google_exceptions.BadRequest, "no transaction to roll back")
        client = _Client(lambda sent: _Job(refusal=refusal) if sent.sql == "ROLLBACK TRANSACTION" else None)
        store = _store(client)
        with pytest.raises(KeyError):
            async with store.transaction():
                raise KeyError("stop")
        assert client.statements()[-1] == "CALL BQ.ABORT_SESSION()"

    async def test_every_registered_table_is_stored_before_a_transaction_begins(self, ensured: list[str]) -> None:
        # a transaction reads no table made after it began
        client = _Client()
        store = _store(client)
        store.register_schema("others", _schema("others"))
        async with store.transaction():
            assert sorted(ensured) == ["others", "things"]
            assert client.statements() == ["BEGIN TRANSACTION"]

    async def test_a_table_stored_while_the_transaction_was_beginning_is_newer_than_it(self) -> None:
        loop = asyncio.get_running_loop()
        stores: list[BigQueryL3Backend] = []

        def answer(sent: _Sent) -> _Job | None:
            if sent.sql == "BEGIN TRANSACTION":
                # another task registers a table and reads it while BEGIN is in flight
                stores[0].register_schema("others", _schema("others"))
                asyncio.run_coroutine_threadsafe(stores[0].fetch_one("others", {"id": "a"}), loop).result(timeout=30)
            return None

        store = _store(_Client(answer))
        stores.append(store)
        async with store.transaction() as conn:
            with pytest.raises(RuntimeError, match="created or changed after the transaction began"):
                await store.upsert("others", {"id": "a"}, conn=conn)

    async def test_a_table_registered_after_the_transaction_began_is_refused_before_any_job(
        self, ensured: list[str]
    ) -> None:
        client = _Client()
        store = _store(client)
        async with store.transaction() as conn:
            store.register_schema("others", _schema("others"))
            with pytest.raises(RuntimeError, match="created or changed after the transaction began"):
                await store.upsert("others", {"id": "a"}, conn=conn)
            # nothing was sent, and nothing was created that the transaction could not read
            assert client.statements() == ["BEGIN TRANSACTION"]
            assert ensured == ["things"]
            with pytest.raises(asyncpg.InFailedSQLTransactionError):
                await store.fetch_one("things", {"id": "a"}, conn=conn)
        assert client.statements()[-2:] == ["ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]

    @pytest.mark.parametrize(
        "refusal",
        [
            "Invalid time travel timestamp 1765650000000 for table proj:ds.others@1765650000000",
            "Not found: Table proj:ds.others was not found in location US at [1:15]",
        ],
    )
    async def test_a_raw_statement_naming_such_a_table_is_refused_saying_so(
        self, ensured: list[str], refusal: str
    ) -> None:
        newer = google_refusal(google_exceptions.BadRequest, refusal)
        client = _Client(lambda sent: _Job(refusal=newer) if "others" in sent.sql else None)
        store = _store(client)
        async with store.transaction() as conn:
            store.register_schema("others", _schema("others"))
            with pytest.raises(RuntimeError, match="created or changed after the transaction began"):
                await conn.fetch("SELECT id FROM others")
            with pytest.raises(asyncpg.InFailedSQLTransactionError):
                await conn.fetch("SELECT id FROM things")
        assert client.statements()[-2:] == ["ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"]

    async def test_transactions_do_not_nest(self, ensured: list[str]) -> None:
        store = _store(_Client())
        async with store.transaction() as conn:
            with pytest.raises(RuntimeError, match="do not nest"):
                async with conn.transaction():
                    pass

    async def test_a_write_outside_the_transaction_its_task_holds_is_refused(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        with pytest.raises(RuntimeError, match="pass conn="):
            async with store.transaction():
                await store.upsert("things", {"id": "a"})
        # and the task may write on its own again once the transaction has ended
        assert await store.upsert("things", {"id": "a"}) == 1

    async def test_a_connection_refuses_statements_once_its_block_has_ended(self, ensured: list[str]) -> None:
        store = _store(_Client())
        async with store.transaction() as conn:
            pass
        with pytest.raises(RuntimeError, match="after the block that handed it out ended"):
            await store.upsert("things", {"id": "a"}, conn=conn)
        with pytest.raises(RuntimeError, match="after the block that handed it out ended"):
            await conn.fetch("SELECT 1")

    async def test_another_store_s_connection_is_refused(self, ensured: list[str]) -> None:
        store, other = _store(_Client()), _store(_Client())
        async with other.transaction() as conn:
            with pytest.raises(RuntimeError, match="another store"):
                await store.upsert("things", {"id": "a"}, conn=conn)

    async def test_an_acquired_connection_commits_each_statement_on_its_own(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        async with store.acquire() as conn:
            await store.upsert("things", {"id": "a"}, conn=conn)
        (sent,) = client.sent
        assert sent.session is None
        assert "BEGIN TRANSACTION;" in sent.sql

    async def test_an_acquired_connection_opens_a_transaction_by_hand(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        async with store.acquire() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE things SET n = $1 WHERE id = $2", 1, "a")
            await conn.execute("UPDATE things SET n = $1 WHERE id = $2", 2, "a")
        sessions = [sent.session for sent in client.sent]
        assert sessions == [None, "s-1", "s-1", "s-1", None]


class TestBulk:
    async def test_no_rows_send_no_job(self, ensured: list[str]) -> None:
        client = _Client()
        assert await _store(client).upsert_many("things", [], max_rows=10, max_bytes=1_000_000) == 0
        assert client.sent == []

    async def test_rows_that_fit_one_job_are_one_script(self, ensured: list[str]) -> None:
        client = _Client()
        rows = [{"id": "a", "label": "x"}, {"id": "b", "label": "y"}]
        assert await _store(client).upsert_many("things", rows, max_rows=10, max_bytes=1_000_000) == 2
        (sent,) = client.sent
        assert sent.session is None

    async def test_rows_that_fill_several_jobs_commit_together(self, ensured: list[str]) -> None:
        # three columns a row and 8,000 parameters a job: two statements of a thousand rows a job, so three jobs
        client = _Client()
        rows = [{"id": str(index), "label": "x"} for index in range(5000)]
        assert await _store(client).upsert_many("things", rows, max_rows=1000, max_bytes=64_000_000) == 5000
        statements = client.statements()
        assert statements[0] == "BEGIN TRANSACTION"
        assert statements[-2:] == ["COMMIT TRANSACTION", "CALL BQ.ABORT_SESSION()"]
        assert len(statements) == 6
        assert all(len(sent.parameters) <= 8000 for sent in client.sent)
        assert {sent.session for sent in client.sent[1:]} == {"s-1"}

    async def test_rows_given_a_connection_are_written_in_its_transaction(self, ensured: list[str]) -> None:
        client = _Client()
        store = _store(client)
        rows = [{"id": str(index), "label": "x"} for index in range(5000)]
        async with store.transaction() as conn:
            await store.upsert_many("things", rows, max_rows=1000, max_bytes=64_000_000, conn=conn)
        assert client.statements().count("BEGIN TRANSACTION") == 1
        assert len([sql for sql in client.statements() if sql.startswith("DECLARE")]) == 3


class TestReads:
    async def test_a_missing_row_reads_as_none(self, ensured: list[str]) -> None:
        client = _Client(lambda sent: _Job([]))
        assert await _store(client).fetch_one("things", {"id": "a"}) is None

    async def test_a_scan_reads_a_page_of_the_key_at_a_time(self, ensured: list[str]) -> None:
        # a page is 5000 rows: a full one is followed by another read
        pages = [
            [{"id": f"{index:05d}", "label": None, "n": index} for index in range(5000)],
            [{"id": "05000", "label": None, "n": 5000}],
        ]
        client = _Client(lambda sent: _Job(pages.pop(0)))
        rows = await _store(client).scan("things", {"label": None})
        assert [row["id"] for row in rows] == [f"{index:05d}" for index in range(5001)]
        first, second = client.sent
        assert "04999" not in first.parameters.values()
        # the second page starts after the last key of the first
        assert "04999" in second.parameters.values()

    async def test_a_scan_refuses_a_filter_on_a_column_the_table_does_not_hold(self, ensured: list[str]) -> None:
        with pytest.raises(ValueError, match="nope"):
            await _store(_Client()).scan("things", {"nope": 1})


class TestAFilteredRead:
    async def test_a_page_short_of_the_limit_ends_the_read_and_rows_hold_the_columns_asked_for(self) -> None:
        client = _Client(lambda sent: _Job([{"label": "x", "id": "a"}, {"label": None, "id": "b"}]))
        rows = await _store(client).fetch_where("things", RowFilter(not_null=["n"]), columns=["label"])
        assert rows == [{"label": "x"}, {"label": None}]
        assert client.statements() == [
            "SELECT `label`, `id` FROM `things` WHERE `n` IS NOT NULL ORDER BY `id` LIMIT 5000"
        ]

    async def test_a_full_page_is_followed_by_the_page_after_its_last_key(self) -> None:
        full = [{"id": f"k{n:04d}"} for n in range(5000)]
        pages = [full, [{"id": "z"}]]
        client = _Client(lambda sent: _Job(pages[len(client.sent) - 1]))
        rows = await _store(client).fetch_where("things", RowFilter(), columns=["id"])
        assert len(rows) == 5001
        assert rows[-1] == {"id": "z"}
        assert client.statements() == [
            "SELECT `id` FROM `things` ORDER BY `id` LIMIT 5000",
            "SELECT `id` FROM `things` WHERE ((`id` > @p1)) ORDER BY `id` LIMIT 5000",
        ]
        assert client.sent[1].parameters == {"p1": "k4999"}

    async def test_a_limit_met_ends_the_read(self) -> None:
        client = _Client(lambda sent: _Job([{"id": "a"}, {"id": "b"}]))
        rows = await _store(client).fetch_where("things", RowFilter(), columns=["id"], limit=2)
        assert rows == [{"id": "a"}, {"id": "b"}]
        assert len(client.sent) == 1

    async def test_the_newest_rows_are_one_statement(self) -> None:
        client = _Client(lambda sent: _Job([{"id": "b", "label": None, "n": 2}]))
        rows = await _store(client).fetch_where("things", RowFilter(), newest_by="n", limit=1)
        assert rows == [{"id": "b", "label": None, "n": 2}]
        assert client.statements() == [
            "SELECT `id`, `label`, `n` FROM `things` ORDER BY `n` DESC NULLS LAST, `id` LIMIT 1"
        ]

    async def test_a_table_a_membership_names_is_stored_before_the_read(self, ensured: list[str]) -> None:
        store = _store(_Client(lambda sent: _Job([])))
        store.register_schema("others", _schema("others"))
        await store.fetch_where("things", RowFilter(within=[Membership("label", "others", "label")]))
        assert sorted(ensured) == ["others", "things"]

    async def test_a_refused_filter_runs_no_job(self) -> None:
        client = _Client()
        with pytest.raises(ValueError, match="no column 'nope'"):
            await _store(client).fetch_where("things", RowFilter(equals={"nope": 1}))
        with pytest.raises(ValueError, match="needs a limit"):
            await _store(client).fetch_where("things", RowFilter(), newest_by="n")
        assert client.sent == []


class TestRawStatements:
    async def test_every_registered_table_is_stored_before_a_raw_statement_runs(self, ensured: list[str]) -> None:
        store = _store(_Client())
        store.register_schema("others", _schema("others"))
        await store.execute("UPDATE things SET n = $1", 1)
        await store.fetch("SELECT id FROM others")
        assert sorted(ensured) == ["others", "things"]

    async def test_a_select_is_rewritten_and_answers_dicts(self) -> None:
        client = _Client(lambda sent: _Job([{"id": "a", "n": 3}]))
        store = _store(client)
        assert await store.fetch("SELECT id, n FROM things WHERE id = $1", "a") == [{"id": "a", "n": 3}]
        assert await store.fetchrow("SELECT id, n FROM things WHERE id = $1", "a") == {"id": "a", "n": 3}
        assert await store.fetchval("SELECT id, n FROM things WHERE id = $1", "a") == "a"
        assert client.sent[0].sql == "SELECT id, n FROM things WHERE id = @p1"
        assert client.sent[0].parameters == {"p1": "a"}

    async def test_a_parameter_is_typed_by_the_registered_column_it_is_set_against(self) -> None:
        client = _Client()
        await _store(client).execute("UPDATE things SET n = $1 WHERE id = $2", None, "a")
        assert client.sent[0].sql == "UPDATE things SET n = @p1 WHERE id = @p2"
        assert client.sent[0].kinds == {"p1": "INT64", "p2": "STRING"}
        assert client.sent[0].parameters == {"p1": None, "p2": "a"}

    async def test_a_select_that_finds_nothing_answers_none(self) -> None:
        store = _store(_Client(lambda sent: _Job([])))
        assert await store.fetchrow("SELECT id FROM things") is None
        assert await store.fetchval("SELECT id FROM things") is None

    async def test_execute_answers_the_postgres_command_tag(self) -> None:
        store = _store(_Client(lambda sent: _Job(affected=3)))
        assert await store.execute("UPDATE things SET n = $1", 1) == "UPDATE 3"
        assert await store.execute("DELETE FROM things WHERE n = $1", 1) == "DELETE 3"
        assert await store.execute("INSERT INTO things (id) VALUES ($1)", "a") == "INSERT 0 3"

    async def test_a_select_another_writer_cannot_end_is_not_retried(self) -> None:
        client = _Client(lambda sent: _Job(refusal=_abort()))
        with pytest.raises(asyncpg.SerializationError):
            await _store(client).fetch("SELECT id FROM things")
        assert len(client.sent) == 1

    async def test_a_batch_runs_in_one_transaction(self) -> None:
        client = _Client()
        tags = await _store(client).execute_batch(
            [
                {"query": "UPDATE things SET n = $1", "params": [1]},
                {"query": "DELETE FROM things WHERE id = $1", "params": ["a"]},
            ]
        )
        assert tags == ["UPDATE 1", "DELETE 1"]
        assert client.statements()[0] == "BEGIN TRANSACTION"
        assert client.statements()[-2:] == ["COMMIT TRANSACTION", "CALL BQ.ABORT_SESSION()"]

    async def test_a_batch_without_a_transaction_runs_each_statement_alone(self) -> None:
        client = _Client()
        await _store(client).execute_batch([{"query": "UPDATE things SET n = $1", "params": [1]}], transaction=False)
        assert client.statements() == ["UPDATE things SET n = @p1"]

    async def test_a_batch_without_a_transaction_refused_part_way_never_asks_to_be_run_again(self) -> None:
        """Flips if a batch whose first statement committed raises the error that says nothing landed, run it again."""
        client = _Client(lambda sent: _Job(refusal=_abort()) if sent.sql.startswith("SELECT") else None)
        with pytest.raises(DataLayerUnavailableError):
            await _store(client).execute_batch(
                [{"query": "UPDATE things SET n = $1", "params": [1]}, {"query": "SELECT id FROM things"}],
                transaction=False,
            )
        assert len(client.sent) == 2

    async def test_a_batch_without_a_transaction_of_one_refused_statement_keeps_bigquery_s_error(self) -> None:
        """Flips if a one-statement batch, refused, is reported as possibly part-committed: nothing of it landed, so
        the error that asks for it to be run again is the true one."""
        client = _Client(lambda sent: _Job(refusal=_abort()) if sent.sql.startswith("SELECT") else None)
        with pytest.raises(asyncpg.SerializationError):
            await _store(client).execute_batch([{"query": "SELECT id FROM things"}], transaction=False)
        assert len(client.sent) == 1

    async def test_truncate_empties_the_table(self, ensured: list[str]) -> None:
        client = _Client()
        await _store(client).truncate("things")
        assert client.statements() == ["TRUNCATE TABLE `things`"]
