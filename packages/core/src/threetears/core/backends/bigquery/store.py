"""the BigQuery L3 store: schema-registered tables in one BigQuery dataset, behind the durable-store seams.

:class:`BigQueryL3Backend` holds a table as its
:class:`~threetears.core.collections.schema_backed.TableSchema` declares it and answers the same structured
operations as the Postgres and SQLite stores (``fetch_one`` / ``upsert`` / ``upsert_ordered`` / ``upsert_many`` /
``delete`` / ``scan`` / ``truncate``), plus raw statements written for Postgres, which it rewrites
(:mod:`.statement`). A refusal Postgres has an exception class for is raised as that class (:mod:`.errors`).

What BigQuery does not do, the store does:

* **one row a key, and unique values.** A write that could insert a row runs in a transaction that takes the
  table's lock row first and checks what the table declares unique (:mod:`.writes`). BigQuery ends the later of two
  such transactions on one table; the store runs it again, for up to ``write_wait`` seconds, and then raises
  ``asyncpg.SerializationError``.
* **transactions.** ``transaction()`` and ``acquire()`` hand out a connection; a transaction on it is a BigQuery
  session. Inside one, every statement runs in that session and a concurrent writer's collision is raised to the
  caller as ``asyncpg.SerializationError``, not retried. ``execute_batch(..., transaction=False)`` commits each
  statement as it runs, so there a refused one is ``DataLayerUnavailableError``, never an error that asks for the
  whole batch to be run again. A statement that fails leaves the transaction failed, as
  on Postgres: every later statement is refused and the block's end rolls back. Transactions do not nest.
* **ending what a dead process left open.** While a transaction is open, every table it wrote is closed to every
  other writer, and BigQuery keeps it so long after its process is gone. So a transaction may live at most
  ``transaction_limit`` seconds: its own store refuses its statements past that, and a writer blocked by a
  transaction older than the limit rolls it back.

A table is created, or checked against the one the dataset holds, the first time it is used (:mod:`.ddl`):
``register_schema`` asks BigQuery nothing, since it runs on the event loop.

Every statement is a BigQuery job, and a job takes seconds: this store is for an application whose durable tier is
BigQuery already, not a replacement for a row store.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, TypeVar

import asyncpg
from google.cloud import bigquery

from threetears.core.backends import schema_sql
from threetears.core.backends.bigquery.ddl import BigQueryStoreFormatError, ensure_table, refuse_unstorable
from threetears.core.backends.bigquery.errors import (
    blocking_job,
    is_table_newer_than_transaction,
    transaction_expired,
    transaction_failed,
)
from threetears.core.backends.bigquery.jobs import Answer, outlast, run_job
from threetears.core.backends.bigquery.statement import quoted_name
from threetears.core.backends.bigquery.values import QueryParameter, bound_parameters
from threetears.core.backends.bigquery.writes import (
    Write,
    NEAREST_DISTANCE,
    bulk_writes,
    delete_where_writes,
    delete_write,
    fetch_statement,
    ordered_write,
    scan_statement,
    upsert_write,
    nearest_statement,
    where_statement,
)
from threetears.core.backends.row_filter import RowFilter, checked, nearest_checked, newest_checked, projected
from threetears.core.declared import whole_read
from threetears.core.utils._run_again import committing_in_parts_if_several
from threetears.observe import contained, get_logger

if TYPE_CHECKING:
    from threetears.core.backends.protocol import Distance
    from threetears.core.collections.schema_backed import TableSchema

__all__ = ["BigQueryL3Backend", "BigQueryStoreFormatError"]

log = get_logger(__name__)

_T = TypeVar("_T")

_VERB: Final = re.compile(r"^\s*(\w+)")
#: the rows one statement of a scan reads
_SCAN_PAGE_ROWS: Final = 5000
#: how long a writer waits before its first retry, and the most it waits between two
_FIRST_RETRY_SECONDS: Final = 0.25
_MOST_RETRY_SECONDS: Final = 4.0
#: how much older than ``transaction_limit`` a blocking transaction must be before a blocked writer ends it: longer
#: than a commit takes, and than two machines' clocks differ
_ABANDONED_GRACE_SECONDS: Final = 30.0
_DEFAULT_WRITE_WAIT_SECONDS: Final = 60.0
_DEFAULT_TRANSACTION_LIMIT_SECONDS: Final = 300.0


def _tag(sql: str, rows: int) -> str:
    """the Postgres command tag for ``rows`` rows of ``sql`` (``"UPDATE 1"``, ``"INSERT 0 1"``).

    :param sql: the statement
    :ptype sql: str
    :param rows: the rows it affected
    :ptype rows: int
    :return: the tag
    :rtype: str
    """
    matched = _VERB.match(sql)
    verb = matched.group(1).upper() if matched is not None else "EXECUTE"
    return f"INSERT 0 {rows}" if verb == "INSERT" else f"{verb} {max(rows, 0)}"


async def _to_the_end(work: Awaitable[_T]) -> _T:
    """await ``work`` to its end, even when the task awaiting it is cancelled.

    What ends a transaction must not be cut short: a transaction left open keeps its tables closed to every other
    writer. The cancellation is raised once ``work`` has finished.

    :param work: what to run
    :ptype work: Awaitable[_T]
    :return: what it answers
    :rtype: _T
    :raises asyncio.CancelledError: when the awaiting task was cancelled, after ``work`` has finished
    """
    running = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        await outlast(running)
        raise


class _BigQueryStoreConnection:
    """a connection of the store, as ``transaction()`` or ``acquire()`` hands it out.

    Passed as ``conn=`` to the store's structured operations, it runs them inside its transaction when it holds
    one; it also takes raw statements, as an asyncpg connection does. Its life is the ``async with`` that made it:
    once that block has ended it refuses every statement, as a released asyncpg connection does.

    :param store: the store
    :ptype store: BigQueryL3Backend
    :param raw: the store's run of a statement written for Postgres: the statement, its parameters, the connection
    :ptype raw: Callable[[str, Sequence[Any], Any], Awaitable[Answer]]
    :param transact: the store's transaction on a connection
    :ptype transact: Callable[[_BigQueryStoreConnection], contextlib.AbstractAsyncContextManager[_BigQueryStoreConnection]]
    """

    def __init__(
        self,
        store: BigQueryL3Backend,
        *,
        raw: Callable[[str, Sequence[Any], Any], Awaitable[Answer]],
        transact: Callable[
            [_BigQueryStoreConnection], contextlib.AbstractAsyncContextManager[_BigQueryStoreConnection]
        ],
    ) -> None:
        self._store = store
        self._raw = raw
        self._transact = transact
        self._open = True
        self.session: str | None = None
        self.failed = False
        self.began = 0.0
        #: the tables that were stored when the transaction began: the ones it can read
        self.tables: frozenset[str] = frozenset()

    @property
    def is_open(self) -> bool:
        """whether the block that handed this connection out is still running.

        :return: whether it is
        :rtype: bool
        """
        return self._open

    def release(self) -> None:
        """end this connection's use: the block that handed it out has ended.

        :return: nothing
        :rtype: None
        """
        self._open = False

    @property
    def store(self) -> BigQueryL3Backend:
        """the store this connection belongs to.

        :return: it
        :rtype: BigQueryL3Backend
        """
        return self._store

    async def fetch(self, query: str, *params: Any, **_scope: Any) -> list[dict[str, Any]]:
        """run a SELECT on this connection; every row as a dict."""
        return (await self._raw(query, params, self)).rows

    async def fetchrow(self, query: str, *params: Any, **_scope: Any) -> dict[str, Any] | None:
        """run a SELECT on this connection; its first row, or ``None``."""
        rows = await self.fetch(query, *params)
        return rows[0] if rows else None

    async def fetchval(self, query: str, *params: Any, **_scope: Any) -> Any:
        """run a SELECT on this connection; the first column of its first row, or ``None``."""
        row = await self.fetchrow(query, *params)
        return next(iter(row.values())) if row else None

    async def execute(self, query: str, *params: Any, **_scope: Any) -> str:
        """run a statement on this connection; its Postgres command tag."""
        answer = await self._raw(query, params, self)
        return _tag(query, answer.affected)

    def transaction(self, **_options: Any) -> contextlib.AbstractAsyncContextManager[_BigQueryStoreConnection]:
        """a transaction on this connection, as asyncpg's ``transaction()``.

        asyncpg's options (``isolation=`` ...) are taken and change nothing: BigQuery has one isolation, snapshot.

        :raises RuntimeError: when the connection already holds a transaction (BigQuery has no savepoints)
        """
        return self._transact(self)


class BigQueryL3Backend:
    """a durable store whose tables are BigQuery tables of one dataset (the module docstring).

    Satisfies ``L3Backend``, ``DurableStore``, ``SchemaRegisteringStore``, ``BulkDurableStore``,
    ``TruncatingStore`` and ``OrderedDurableStore``.

    :param client: the BigQuery client every job is sent through; made with the location of the dataset
    :ptype client: bigquery.Client
    :param dataset: the dataset: ``"dataset"`` in the client's project, or ``"project.dataset"``
    :ptype dataset: str
    :param write_wait: how many seconds a write waits for other writers of its table before it raises
        ``asyncpg.SerializationError``
    :ptype write_wait: float
    :param transaction_limit: how many seconds a transaction may live (the module docstring)
    :ptype transaction_limit: float
    :param owns_client: whether :meth:`close` closes ``client``
    :ptype owns_client: bool
    """

    def __init__(
        self,
        client: bigquery.Client,
        dataset: str,
        *,
        write_wait: float = _DEFAULT_WRITE_WAIT_SECONDS,
        transaction_limit: float = _DEFAULT_TRANSACTION_LIMIT_SECONDS,
        owns_client: bool = False,
    ) -> None:
        self._client = client
        self._dataset = bigquery.DatasetReference.from_string(dataset, default_project=client.project)
        self._write_wait = write_wait
        self._transaction_limit = transaction_limit
        self._owns_client = owns_client
        self._open = True
        self._schemas: Mapping[str, TableSchema] = MappingProxyType({})
        # tables created or checked; kept by threads, so a store outlives any one event loop
        self._ensured: frozenset[str] = frozenset()
        # guards _ensured and _table_locks for the length of a swap, never across a BigQuery job
        self._ensure_lock = threading.Lock()
        self._table_locks: Mapping[str, threading.Lock] = MappingProxyType({})
        # the tasks that hold a transaction, so a write outside it is refused rather than left to wait on it
        self._holding: frozenset[asyncio.Task[Any]] = frozenset()
        self._holding_lock = threading.Lock()

    # ── life ───────────────────────────────────────────────────────────────────────────────────────────────────────
    @classmethod
    def connect(cls, project: str, dataset: str, *, location: str | None = None, **options: Any) -> BigQueryL3Backend:
        """a store over ``dataset`` of ``project`` with a client of its own, which :meth:`close` closes.

        The client finds its credentials as Google's libraries do (application default credentials). Finding them
        may read files and ask the network: call this off the event loop.

        :param project: the project that holds the dataset and is billed for the jobs
        :ptype project: str
        :param dataset: the dataset
        :ptype dataset: str
        :param location: the dataset's location (``"US"``, ``"europe-west2"``); the client's default when ``None``
        :ptype location: str | None
        :param options: ``write_wait`` and ``transaction_limit``, as the constructor takes them
        :ptype options: Any
        :return: the store
        :rtype: BigQueryL3Backend
        """
        client = bigquery.Client(project=project, location=location)
        return cls(client, f"{project}.{dataset}", owns_client=True, **options)

    @property
    def dataset(self) -> str:
        """the dataset this store holds its tables in, as ``project.dataset``.

        :return: it
        :rtype: str
        """
        return f"{self._dataset.project}.{self._dataset.dataset_id}"

    @property
    def is_open(self) -> bool:
        """whether the store takes statements.

        :return: whether it does
        :rtype: bool
        """
        return self._open

    def close(self) -> None:
        """stop taking statements, and close the client when the store made it.

        :return: nothing
        :rtype: None
        """
        self._open = False
        if self._owns_client:
            self._client.close()  # type: ignore[no-untyped-call]

    async def __aenter__(self) -> BigQueryL3Backend:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.close()

    async def answers_from_yugabyte(self) -> bool:
        """whether this store's rows are YugabyteDB's.

        :return: ``False``
        :rtype: bool
        """
        return False

    async def health(self) -> None:
        """ask BigQuery to answer a statement.

        :return: nothing
        :rtype: None
        :raises google.api_core.exceptions.GoogleAPICallError: when it does not
        :raises RuntimeError: when the store is closed
        """
        await self._job("SELECT 1", [], None)

    # ── jobs ───────────────────────────────────────────────────────────────────────────────────────────────────────
    def _own(self, conn: Any) -> _BigQueryStoreConnection:
        """refuse ``conn`` unless it is a connection this store handed out and its block is still running.

        :param conn: the connection a caller passed
        :ptype conn: Any
        :return: the connection
        :rtype: _BigQueryStoreConnection
        :raises RuntimeError: when it is another store's, or its block has ended
        """
        if not isinstance(conn, _BigQueryStoreConnection) or conn.store is not self:
            raise RuntimeError(f"a connection of another store was passed to the BigQuery store {self.dataset}")
        if not conn.is_open:
            raise RuntimeError(
                f"a connection of the BigQuery store {self.dataset} was used after the block that handed it out ended"
            )
        return conn

    async def _job(
        self,
        sql: str,
        parameters: Sequence[QueryParameter],
        session: str | None,
        *,
        opens_session: bool = False,
    ) -> Answer:
        """run one job in this store's dataset.

        :param sql: the statement or script, in GoogleSQL
        :ptype sql: str
        :param parameters: its parameters
        :ptype parameters: Sequence[QueryParameter]
        :param session: the session to run it in, or ``None``
        :ptype session: str | None
        :param opens_session: whether the job opens a session
        :ptype opens_session: bool
        :return: what it answered
        :rtype: Answer
        :raises RuntimeError: when the store is closed
        """
        if not self._open:
            raise RuntimeError(f"the BigQuery store {self.dataset} is not open")
        return await run_job(
            self._client, sql, parameters, session=session, opens_session=opens_session, dataset=self._dataset
        )

    async def _in_transaction(
        self, conn: _BigQueryStoreConnection, sql: str, parameters: Sequence[QueryParameter]
    ) -> Answer:
        """run one job in the transaction ``conn`` holds; a job that fails leaves the transaction failed.

        :param conn: the connection, holding a transaction
        :ptype conn: _BigQueryStoreConnection
        :param sql: the statement or script, in GoogleSQL
        :ptype sql: str
        :param parameters: its parameters
        :ptype parameters: Sequence[QueryParameter]
        :return: what it answered
        :rtype: Answer
        :raises asyncpg.InFailedSQLTransactionError: when an earlier statement of the transaction failed
        :raises asyncpg.PostgresError: SQLSTATE 25P04 when the transaction outlived the store's limit
        :raises RuntimeError: when the statement names a table created or changed after the transaction began
        """
        if conn.failed:
            raise transaction_failed()
        if time.monotonic() - conn.began > self._transaction_limit:
            conn.failed = True
            raise transaction_expired(self._transaction_limit)
        try:
            return await self._job(sql, parameters, conn.session)
        except (
            BaseException
        ) as refused:  # prawduct:allow prawduct/broad-except -- marks the transaction failed, then re-raises
            conn.failed = True
            late = [table for table in self._schemas if table not in conn.tables]
            if is_table_newer_than_transaction(refused, late):
                raise self._newer_table() from refused
            raise

    def _newer_table(self) -> RuntimeError:
        """the refusal of a transaction that names a table stored after it began.

        :return: the exception
        :rtype: RuntimeError
        """
        return RuntimeError(
            f"a transaction of the BigQuery store {self.dataset} named a table that was created or changed after "
            "the transaction began, which BigQuery cannot read in it: register every table before the transaction "
            "begins, and run the transaction again",
        )

    def _refuse_beside_own_transaction(self) -> None:
        """refuse a write sent outside the transaction its own task holds.

        :return: nothing
        :rtype: None
        :raises RuntimeError: when the current task holds a transaction of this store
        """
        task = asyncio.current_task()
        if task is not None and task in self._holding:
            raise RuntimeError(
                f"a write to the BigQuery store {self.dataset} outside the transaction this task holds would wait "
                "for that transaction for ever: pass conn= to write inside it",
            )

    async def _alone(self, send: Callable[[], Awaitable[_T]]) -> _T:
        """run a write that is its own transaction, again while another writer's transaction ends it.

        Nothing of a write BigQuery ended is kept, so running it again writes it once.

        :param send: sends the write
        :ptype send: Callable[[], Awaitable[_T]]
        :return: what it answers
        :rtype: _T
        :raises asyncpg.SerializationError: when other writers still held the table after ``write_wait`` seconds
        """
        self._refuse_beside_own_transaction()
        started = time.monotonic()
        pause = _FIRST_RETRY_SECONDS
        while True:
            try:
                return await send()
            except asyncpg.SerializationError as lost:
                waited = time.monotonic() - started
                if waited + pause > self._write_wait:
                    raise
                log.info(
                    "BigQuery L3 store: a write another writer's transaction ended is sent again",
                    extra={
                        "extra_data": {
                            "dataset": self.dataset,
                            "waited_seconds": round(waited, 3),
                            "pause_seconds": round(pause, 3),
                        }
                    },
                )
                await self._end_abandoned(str(lost))
            # two writers that collided must not come back together
            await asyncio.sleep(pause * random.uniform(0.5, 1.0))  # noqa: S311 - a retry's spacing, not a secret
            pause = min(pause * 2, _MOST_RETRY_SECONDS)

    async def _end_abandoned(self, refusal: str) -> None:
        """roll back the transaction that blocked a write, when it is older than any transaction may be.

        :param refusal: the refusal BigQuery ended the write with, which names the blocking job
        :ptype refusal: str
        :return: nothing
        :rtype: None
        """
        named = blocking_job(refusal)
        if named is None:
            return
        # absorbed: the write this is done for is retried either way, and raises its own refusal if still blocked
        with contained("bigquery store: abandoned transaction not ended", log=log, extra={"job_id": named[2]}):
            await asyncio.to_thread(self._end_abandoned_session, *named)

    def _end_abandoned_session(self, project: str, location: str, job_id: str) -> None:
        """roll back the session of the job ``job_id`` when that job is older than the transaction limit allows.

        Its owner, if it still runs, refuses the transaction's statements past the limit itself, so ending it here
        ends nothing a caller could still commit.

        :param project: the blocking job's project
        :ptype project: str
        :param location: its location
        :ptype location: str
        :param job_id: its id
        :ptype job_id: str
        :return: nothing
        :rtype: None
        """
        job = self._client.get_job(job_id, project=project, location=location)
        held = getattr(job, "session_info", None)
        if held is None or job.created is None:
            # a write that is its own transaction ends with its job
            return
        oldest = timedelta(seconds=self._transaction_limit + _ABANDONED_GRACE_SECONDS)
        if datetime.now(UTC) - job.created < oldest:
            return
        log.warning(
            "BigQuery L3 store: ending a transaction older than the limit, which blocked a write",
            extra={"extra_data": {"job_id": job_id, "created": job.created.isoformat()}},
        )
        for statement in ("ROLLBACK TRANSACTION", "CALL BQ.ABORT_SESSION()"):
            config = bigquery.QueryJobConfig(
                connection_properties=[bigquery.ConnectionProperty("session_id", held.session_id)]
            )
            self._client.query(statement, job_config=config, job_retry=None).result()

    async def _write(self, write: Write, conn: Any) -> int:
        """run ``write`` as its own transaction, or in the caller's when ``conn`` holds one.

        :param write: the write
        :ptype write: Write
        :param conn: a connection from :meth:`transaction` or :meth:`acquire`, or ``None``
        :ptype conn: Any
        :return: the rows it affected
        :rtype: int
        :raises RuntimeError: when ``conn`` is another store's, or this task holds a transaction and passed none
        """
        held = self._own(conn) if conn is not None else None
        if held is not None and held.session is not None:
            if not write.locked:
                return (await self._in_transaction(held, write.statements[0], write.parameters)).affected
            counted = await self._in_transaction(held, write.script(transaction=False), write.parameters)
            return int(counted.rows[0]["n"])
        if not write.locked:
            return (await self._alone(lambda: self._job(write.statements[0], write.parameters, None))).affected
        script = write.script(transaction=True)
        counted = await self._alone(lambda: self._job(script, write.parameters, None))
        return int(counted.rows[0]["n"])

    async def _query(self, sql: str, parameters: Sequence[QueryParameter], conn: Any) -> list[dict[str, Any]]:
        """run a read, in the caller's transaction when ``conn`` holds one.

        :param sql: the statement, in GoogleSQL
        :ptype sql: str
        :param parameters: its parameters
        :ptype parameters: Sequence[QueryParameter]
        :param conn: a connection of this store, or ``None``
        :ptype conn: Any
        :return: its rows
        :rtype: list[dict[str, Any]]
        """
        held = self._own(conn) if conn is not None else None
        if held is not None and held.session is not None:
            return (await self._in_transaction(held, sql, parameters)).rows
        return (await self._job(sql, parameters, None)).rows

    async def _raw(self, query: str, params: Sequence[Any], conn: Any) -> Answer:
        """run a statement written for Postgres, in the caller's transaction when ``conn`` holds one.

        :param query: the statement, ``$n`` placeholders
        :ptype query: str
        :param params: its parameters
        :ptype params: Sequence[Any]
        :param conn: a connection of this store, or ``None``
        :ptype conn: Any
        :return: what it answered
        :rtype: Answer
        :raises ValueError: when the statement has no GoogleSQL form, or its placeholders and parameters disagree
        :raises BigQueryStoreFormatError: when a registered table is stored in another shape than declared
        """
        held = self._own(conn) if conn is not None else None
        sql, parameters = bound_parameters(query, params, self._schemas.values())
        # a statement names its tables in its text: every registered table is stored before it runs
        if held is not None and held.session is not None:
            # every table the transaction can read was stored before it began
            return await self._in_transaction(held, sql, parameters)
        await self._all_ready()
        matched = _VERB.match(query)
        if matched is not None and matched.group(1).upper() in ("SELECT", "WITH"):
            return await self._job(sql, parameters, None)
        return await self._alone(lambda: self._job(sql, parameters, None))

    # ── transactions ───────────────────────────────────────────────────────────────────────────────────────────────
    @contextlib.asynccontextmanager
    async def _held(self, *, transaction: bool) -> AsyncIterator[_BigQueryStoreConnection]:
        if not self._open:
            raise RuntimeError(f"the BigQuery store {self.dataset} is not open")
        handle = _BigQueryStoreConnection(self, raw=self._raw, transact=self._transaction_on)
        try:
            if transaction:
                async with self._transaction_on(handle):
                    yield handle
            else:
                yield handle
        finally:
            handle.release()
            if handle.session is not None:
                # a transaction the block opened by hand and never ended
                await _to_the_end(self._end(handle, commit=False))

    def transaction(self, namespace: str | None = None) -> contextlib.AbstractAsyncContextManager[Any]:
        """a transaction over the store: every write given its connection commits together, or none does.

        :param namespace: unused (one dataset); taken for the ``L3Backend`` shape
        :ptype namespace: str | None
        :return: an async context manager yielding a connection
        :rtype: contextlib.AbstractAsyncContextManager[Any]
        """
        return self._held(transaction=True)

    def acquire(self) -> contextlib.AbstractAsyncContextManager[Any]:
        """a connection held for the block, each statement committing on its own unless the block opens
        ``conn.transaction()``, as an asyncpg pool's ``acquire()``.

        :return: an async context manager yielding a connection
        :rtype: contextlib.AbstractAsyncContextManager[Any]
        """
        return self._held(transaction=False)

    @contextlib.asynccontextmanager
    async def _transaction_on(self, handle: _BigQueryStoreConnection) -> AsyncIterator[_BigQueryStoreConnection]:
        """a transaction on ``handle``: a BigQuery session, committed when the block ends cleanly.

        Rolled back on any exit by exception, a cancellation included, and when a statement inside it failed.

        :param handle: the connection
        :ptype handle: _BigQueryStoreConnection
        :return: the same connection
        :rtype: AsyncIterator[_BigQueryStoreConnection]
        :raises RuntimeError: when the connection's block has ended, or it already holds a transaction
        :raises asyncpg.SerializationError: at the block's end, when another writer's transaction ended this one
        """
        self._own(handle)
        if handle.session is not None:
            raise RuntimeError(
                f"the connection of the BigQuery store {self.dataset} already holds a transaction: BigQuery has no "
                "savepoints, so transactions do not nest",
            )
        # a transaction reads no table made after it began: every registered table is stored first
        await self._all_ready()
        await self._begin(handle)
        task = asyncio.current_task()
        if task is not None:
            with self._holding_lock:
                self._holding = self._holding | {task}
        try:
            try:
                yield handle
            except BaseException:  # prawduct:allow prawduct/broad-except -- rolls back, then re-raises unchanged
                await _to_the_end(self._end(handle, commit=False))
                raise
            await _to_the_end(self._end(handle, commit=True))
        finally:
            if task is not None:
                with self._holding_lock:
                    self._holding = self._holding - {task}

    async def _begin(self, handle: _BigQueryStoreConnection) -> None:
        """open a session whose first statement begins a transaction, and give it to ``handle``.

        A caller cancelled while it opens still ends the session it opened.

        :param handle: the connection
        :ptype handle: _BigQueryStoreConnection
        :return: nothing
        :rtype: None
        """
        # read before the transaction begins: a table stored while BEGIN runs may be newer than the transaction
        readable = self._ensured
        opening = asyncio.ensure_future(self._job("BEGIN TRANSACTION", [], None, opens_session=True))
        try:
            opened = await asyncio.shield(opening)
        except asyncio.CancelledError:
            await outlast(opening)
            if not opening.cancelled() and opening.exception() is None:
                handle.session = opening.result().session
                await _to_the_end(self._end(handle, commit=False))
            raise
        handle.session = opened.session
        handle.failed = False
        handle.began = time.monotonic()
        handle.tables = readable

    async def _end(self, handle: _BigQueryStoreConnection, *, commit: bool) -> None:
        """end the transaction ``handle`` holds, and its session.

        A transaction that failed, or outlived the limit, is rolled back whatever ``commit`` says. A commit BigQuery
        refuses is rolled back before its refusal is raised, so the transaction's tables are not left closed.

        :param handle: the connection
        :ptype handle: _BigQueryStoreConnection
        :param commit: whether the block ended cleanly
        :ptype commit: bool
        :return: nothing
        :rtype: None
        :raises asyncpg.SerializationError: when another writer's transaction ended this one before it committed
        :raises asyncpg.PostgresError: SQLSTATE 25P04 when a clean block's transaction outlived the store's limit
        """
        session, handle.session = handle.session, None
        expired = commit and not handle.failed and time.monotonic() - handle.began > self._transaction_limit
        try:
            if commit and not handle.failed and not expired:
                try:
                    await self._job("COMMIT TRANSACTION", [], session)
                except BaseException:  # prawduct:allow prawduct/broad-except -- rolls back, then re-raises unchanged
                    await self._roll_back(session)
                    raise
            else:
                await self._roll_back(session)
        finally:
            with contained("bigquery store: session not ended", log=log):
                await self._job("CALL BQ.ABORT_SESSION()", [], session)
        if expired:
            raise transaction_expired(self._transaction_limit)

    async def _roll_back(self, session: str | None) -> None:
        """roll back the transaction of ``session``; one BigQuery already ended has nothing to roll back.

        :param session: the session
        :ptype session: str | None
        :return: nothing
        :rtype: None
        """
        # absorbed: BigQuery refuses a rollback when it ended the transaction itself (a concurrent writer), and the
        # caller is already leaving with the error that matters
        with contained("bigquery store: transaction not rolled back", log=log):
            await self._job("ROLLBACK TRANSACTION", [], session)

    # ── tables ─────────────────────────────────────────────────────────────────────────────────────────────────────
    def register_schema(self, table: str, schema: TableSchema) -> None:
        """take ``schema`` as ``table``'s; the table is created or checked the first time it is used.

        A collection over this store calls it when it is built, on the event loop, so it asks BigQuery nothing:
        what it can refuse from the declaration alone it refuses here, and a stored table of another shape is
        refused by the first operation on it (:class:`~threetears.core.backends.bigquery.ddl.BigQueryStoreFormatError`).

        :param table: the table's name (``schema.name``)
        :ptype table: str
        :param schema: its schema
        :ptype schema: TableSchema
        :return: nothing
        :rtype: None
        :raises ValueError: when the table's name is schema-qualified or not a plain name
        :raises BigQueryStoreFormatError: when the schema declares what this store cannot hold
        """
        refuse_unstorable(table, schema)
        # one swap under the lock: a check of the older schema that ends now finds either the older schema with the
        # table still to be unmarked, or the newer one, and never marks the table checked for a schema it did not see
        with self._ensure_lock:
            if self._schemas.get(table) != schema:
                self._ensured = self._ensured - {table}
            self._schemas = MappingProxyType({**self._schemas, table: schema})

    def _schema(self, table: str) -> TableSchema:
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"the BigQuery store has no schema registered for {table!r} (register_schema)")
        return schema

    def _ensure(self, table: str, schema: TableSchema) -> None:
        """create or check ``table`` once; runs on a worker thread.

        :param table: the table
        :ptype table: str
        :param schema: its schema
        :ptype schema: TableSchema
        :return: nothing
        :rtype: None
        """
        with self._ensure_lock:
            if table in self._ensured:
                return
            setting_up = self._table_locks.get(table) or threading.Lock()
            if table not in self._table_locks:
                self._table_locks = MappingProxyType({**self._table_locks, table: setting_up})
        # one table's jobs take seconds: another table's setup, and register_schema on the event loop, do not wait
        with setting_up:
            if table in self._ensured:
                return
            ensure_table(self._client, self._dataset, table, schema)
            with self._ensure_lock:
                # a schema registered while this one was checked is checked on the table's next use
                if self._schemas.get(table) == schema:
                    self._ensured = self._ensured | {table}

    async def _ready(self, table: str, schema: TableSchema, conn: Any = None) -> None:
        """see that ``table`` is stored as declared before a statement names it.

        :param table: the table
        :ptype table: str
        :param schema: its schema
        :ptype schema: TableSchema
        :param conn: the connection the statement runs on, or ``None``
        :ptype conn: Any
        :return: nothing
        :rtype: None
        :raises BigQueryStoreFormatError: when the stored table cannot hold the declared columns
        :raises RuntimeError: when the store is closed, ``conn`` is not this store's, or ``conn`` holds a
            transaction that began before the table was stored (the transaction is left failed)
        """
        if not self._open:
            raise RuntimeError(f"the BigQuery store {self.dataset} is not open")
        held = self._own(conn) if conn is not None else None
        if held is not None and held.session is not None and not held.failed and table not in held.tables:
            held.failed = True
            raise self._newer_table()
        if table not in self._ensured:
            await asyncio.to_thread(self._ensure, table, schema)

    async def _all_ready(self) -> None:
        """see that every registered table is stored as declared.

        :return: nothing
        :rtype: None
        :raises BigQueryStoreFormatError: when a stored table cannot hold the declared columns
        :raises RuntimeError: when the store is closed
        """
        for table, schema in self._schemas.items():
            await self._ready(table, schema)

    def _read(self, schema: TableSchema, row: dict[str, Any]) -> dict[str, Any]:
        """a stored row as the Postgres store answers it.

        :param schema: the table's schema
        :ptype schema: TableSchema
        :param row: the row as BigQuery answered it
        :ptype row: dict[str, Any]
        :return: the row, read-coerced
        :rtype: dict[str, Any]
        """
        for column in schema.columns:
            # BigQuery stores no null array: a row with no vector holds the empty one
            if column.column_type == "vector" and row.get(column.name) == []:
                row[column.name] = None
        return schema_sql.coerce_row(schema, row)

    # ── DurableStore ───────────────────────────────────────────────────────────────────────────────────────────────
    async def fetch_one(self, table: str, pk: Mapping[str, Any], *, conn: Any = None) -> dict[str, Any] | None:
        """the row whose primary key equals ``pk``, read-coerced as the Postgres store answers it, or ``None``."""
        schema = self._schema(table)
        statement, parameters = fetch_statement(schema, pk)
        await self._ready(table, schema, conn)
        rows = await self._query(statement, parameters, conn)
        return self._read(schema, rows[0]) if rows else None

    async def upsert(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        pk: Sequence[str] | None = None,
        on_conflict: str = "update",
        cas: datetime | None = None,
        conn: Any = None,
    ) -> int:
        """insert or update ``row`` by the schema's conflict mode and fence; rows affected (0 on a lost CAS).

        ``pk`` and ``on_conflict`` are the registered schema's, as on the Postgres store.

        :raises asyncpg.UniqueViolationError: when the table raises on a held key, or the row would share a value
            the table declares unique
        :raises asyncpg.NotNullViolationError: when the row holds a null in a required column
        :raises asyncpg.SerializationError: when other writers held the table past ``write_wait``, or, inside a
            caller's transaction, another writer's transaction ended it
        """
        schema = self._schema(table)
        write = upsert_write(schema, row, cas)
        await self._ready(table, schema, conn)
        return await self._write(write, conn)

    async def upsert_ordered(self, table: str, row: Mapping[str, Any], *, conn: Any = None) -> int:
        """insert ``row``, or update the stored row only when its compare-and-swap order is older; rows affected."""
        schema = self._schema(table)
        write = ordered_write(schema, row)
        await self._ready(table, schema, conn)
        return await self._write(write, conn)

    async def upsert_many(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        max_rows: int,
        max_bytes: int,
        conn: Any = None,
    ) -> int:
        """insert or update every row in one transaction (the caller's when ``conn`` holds one); rows written.

        Two rows of one key are written as writing them one after another would leave them. Rows that fill more
        than one job are written in a transaction of this call's own when the caller gave none.

        :raises ValueError: when the rows disagree on which columns they supply
        """
        schema = self._schema(table)
        # the rows are sized and bound a value at a time: off the loop
        writes = await asyncio.to_thread(bulk_writes, schema, rows, max_rows=max_rows, max_bytes=max_bytes)
        if not writes:
            return 0
        await self._ready(table, schema, conn)
        if conn is not None or len(writes) == 1:
            for write in writes:
                await self._write(write, conn)
        else:
            async with self.transaction() as own:
                for write in writes:
                    await self._write(write, own)
        return len(rows)

    async def delete(self, table: str, pk: Mapping[str, Any], *, conn: Any = None) -> None:
        """delete the row whose primary key equals ``pk``; a missing row is not an error."""
        schema = self._schema(table)
        write = delete_write(schema, pk)
        await self._ready(table, schema, conn)
        await self._write(write, conn)

    async def scan(self, table: str, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """every row matching the equality ``filters`` (all rows when empty), read-coerced, in key order.

        Read a page of the key at a time, so a scan of a large table is many bounded statements, never one.

        :raises ValueError: when ``table``'s schema is not registered, or a filter names a column it does not hold
        """
        schema = self._schema(table)
        wanted = dict(filters or {})
        statement, parameters = scan_statement(schema, wanted, None, _SCAN_PAGE_ROWS)
        await self._ready(table, schema)
        found: list[dict[str, Any]] = []
        while True:
            page = [self._read(schema, row) for row in await self._query(statement, parameters, None)]
            found.extend(page)
            if len(page) < _SCAN_PAGE_ROWS:
                return found
            last = {name: page[-1][name] for name in schema.pk_columns}
            statement, parameters = scan_statement(schema, wanted, last, _SCAN_PAGE_ROWS)

    async def fetch_where(
        self,
        table: str,
        where: RowFilter,
        *,
        columns: Sequence[str] | None = None,
        newest_by: str | None = None,
        limit: int | None = None,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        """the rows of ``table`` that ``where`` names, read-coerced
        (:class:`~threetears.core.backends.protocol.FilteredReadingStore`).

        In key order the read is a page of the key a statement, as :meth:`scan` is. With ``newest_by`` it is one
        statement, newest first, a row holding no value last.

        :param table: the table
        :ptype table: str
        :param where: the rows to read
        :ptype where: RowFilter
        :param columns: the columns each row answers; every declared column when None
        :ptype columns: Sequence[str] | None
        :param newest_by: the column to order by, newest first; key order when None
        :ptype newest_by: str | None
        :param limit: the most rows to answer; required with ``newest_by``
        :ptype limit: int | None
        :param conn: a connection of this store whose transaction the read runs in, or ``None``
        :ptype conn: Any
        :return: the rows, in the order read
        :rtype: list[dict[str, Any]]
        :raises ValueError: when the table is not registered, the filter or ``columns`` names what the store does
            not hold, ``limit`` is under one, or ``newest_by`` is given without a limit or with one past a page
        """
        schema = self._schema(table)
        checked(where, schema, self._schemas.get)
        names = projected(schema, columns)
        if limit is not None and limit < 1:
            raise ValueError(f"a read of {table!r} with a limit asks for at least one row, not {limit}")
        if newest_by is not None:
            newest_checked(schema, newest_by, limit, _SCAN_PAGE_ROWS)
        await self._ready(table, schema, conn)
        for membership in where.within:
            await self._ready(membership.table, self._schema(membership.table), conn)
        found: list[dict[str, Any]] = []
        after: dict[str, Any] | None = None
        while True:
            size = _SCAN_PAGE_ROWS if limit is None else min(_SCAN_PAGE_ROWS, limit - len(found))
            statement, parameters = where_statement(
                schema, self._schemas.get, where, names, after=after, limit=size, newest_by=newest_by
            )
            page = await self._query(statement, parameters, conn)
            found.extend(page)
            if newest_by is not None or len(page) < size or (limit is not None and len(found) >= limit):
                break
            after = {name: page[-1][name] for name in schema.pk_columns}
        return [self._read(schema, {name: row[name] for name in names}) for row in found]

    async def fetch_nearest(
        self,
        table: str,
        column: str,
        vector: Sequence[float],
        where: RowFilter,
        *,
        limit: int,
        distance: Distance = "cosine",
        columns: Sequence[str] | None = None,
        conn: Any = None,
    ) -> list[tuple[dict[str, Any], float]]:
        """the ``limit`` rows ``where`` names whose ``column`` is nearest ``vector``, each with its distance, nearest
        first (:class:`~threetears.core.backends.protocol.NearestReadingStore`).

        One ``VECTOR_SEARCH`` job over the rows the filter names. The vector index the schema declares is the
        Postgres store's: this store creates none. BigQuery answers through a vector index of the column when the
        table was given one that serves the filter, and compares every named row when it has none; the choice is
        BigQuery's, and nothing here asks whether an index is ready.

        :param table: the table
        :ptype table: str
        :param column: the vector column the rows are ranked by
        :ptype column: str
        :param vector: the vector the rows are nearest to, as wide as the column
        :ptype vector: Sequence[float]
        :param where: the rows to rank; it pins at least one column by a value in ``equals``
        :ptype where: RowFilter
        :param limit: the most rows to answer, at least one and at most a page
        :ptype limit: int
        :param distance: ``cosine`` or ``euclidean``
        :ptype distance: Distance
        :param columns: the columns each row answers; every declared column when None
        :ptype columns: Sequence[str] | None
        :param conn: a connection of this store whose transaction the read runs in, or ``None``
        :ptype conn: Any
        :return: each row, read-coerced, and its distance from ``vector``
        :rtype: list[tuple[dict[str, Any], float]]
        :raises ValueError: when the table is not registered or the read is refused
            (:func:`~threetears.core.backends.row_filter.nearest_checked`)
        """
        schema = self._schema(table)
        query = nearest_checked(
            schema, self._schemas.get, column, vector, where, limit=limit, distance=distance, most=_SCAN_PAGE_ROWS
        )
        names = projected(schema, columns)
        await self._ready(table, schema, conn)
        for membership in where.within:
            await self._ready(membership.table, self._schema(membership.table), conn)
        statement, parameters = nearest_statement(
            schema, self._schemas.get, where, names, column=column, vector=query, limit=limit, distance=distance
        )
        found = await self._query(statement, parameters, conn)
        return [
            (self._read(schema, {name: row[name] for name in names}), float(row[NEAREST_DISTANCE])) for row in found
        ]

    async def delete_where(self, table: str, where: RowFilter | Sequence[RowFilter], *, conn: Any = None) -> int:
        """delete every row of ``table`` that ``where`` names; the rows deleted
        (:class:`~threetears.core.backends.protocol.FilterDeletingStore`).

        BigQuery holds no index to delete by and a job reads the columns its filter names however the rows are
        named, so the delete is one statement for as many filters as a job's parameters hold, not a page of keys
        at a time. More than one job runs in one transaction: the caller's, or one opened here.

        :param table: the table; its schema must be registered
        :ptype table: str
        :param where: the rows to delete: one filter, or several whose rows all go
        :ptype where: RowFilter | Sequence[RowFilter]
        :param conn: the caller's connection whose transaction the delete binds to; ``None`` uses one of the store's
        :ptype conn: Any
        :return: the rows deleted
        :rtype: int
        :raises ValueError: when the table is not registered, a filter is refused, or a filter holds no condition
        """
        schema = self._schema(table)
        writes = delete_where_writes(schema, self._schemas.get, where)
        filters = [where] if isinstance(where, RowFilter) else list(where)
        await self._ready(table, schema, conn)
        for one in filters:
            for membership in one.within:
                await self._ready(membership.table, self._schema(membership.table), conn)
        if conn is not None or len(writes) < 2:
            return sum([await self._write(write, conn) for write in writes])
        async with self.transaction() as own:
            return sum([await self._write(write, own) for write in writes])

    async def truncate(self, table: str, *, reason: str | None = None) -> None:
        """remove every row of ``table``; an empty table is not an error.

        :param table: the table
        :ptype table: str
        :param reason: what the Postgres store records with an operator's reset; nothing here records epochs
        :ptype reason: str | None
        :return: nothing
        :rtype: None
        """
        schema = self._schema(table)
        await self._ready(table, schema)
        statement = f"TRUNCATE TABLE {quoted_name(table)}"
        await whole_read(
            self._alone(lambda: self._job(statement, [], None)),
            kind="operator_reset",
            reason="an operator's reset empties the table; SchemaBackedCollection.reset is its one caller",
            ruling="Pace 2026-11-12: operator_reset declared in code; coordinator 2026-11-12: plain truncate() retired, reset() the one caller",
            proof="packages/core/tests/unit/collections/test_truncate.py::test_the_store_s_truncate_is_reached_only_from_an_operator_s_reset",
        )

    # ── L3Backend: raw SQL ─────────────────────────────────────────────────────────────────────────────────────────
    async def fetch(
        self, query: str, *params: Any, namespace: str | None = None, **_scope: Any
    ) -> list[dict[str, Any]]:
        """run a SELECT written for Postgres; every row as a dict."""
        return (await self._raw(query, params, None)).rows

    async def fetchrow(
        self, query: str, *params: Any, namespace: str | None = None, **_scope: Any
    ) -> dict[str, Any] | None:
        """run a SELECT; its first row, or ``None``."""
        rows = await self.fetch(query, *params)
        return rows[0] if rows else None

    async def fetchval(self, query: str, *params: Any, namespace: str | None = None, **_scope: Any) -> Any:
        """run a SELECT; the first column of its first row, or ``None``."""
        row = await self.fetchrow(query, *params)
        return next(iter(row.values())) if row else None

    async def execute(self, query: str, *params: Any, namespace: str | None = None, **_scope: Any) -> str:
        """run a statement written for Postgres, on its own; its Postgres command tag (``"UPDATE 1"``).

        A raw ``INSERT`` is BigQuery's own: it checks no key and nothing the table declares unique. Insert through
        :meth:`upsert`.
        """
        answer = await self._raw(query, params, None)
        return _tag(query, answer.affected)

    async def execute_batch(
        self, queries: list[dict[str, Any]], *, namespace: str | None = None, transaction: bool = True
    ) -> list[Any]:
        """run ``{query, params}`` dicts, in one transaction when ``transaction``; their command tags. Without one each
        commits as it runs, and a batch of more than one statement never raises an error that asks for it to be run
        again (:func:`committing_in_parts`); a batch of one keeps BigQuery's own error, since nothing of it landed"""
        if not transaction:
            with committing_in_parts_if_several("a batch run statement by statement", len(queries)):
                return [await self.execute(q["query"], *q.get("params", [])) for q in queries]
        async with self.transaction() as conn:
            return [await conn.execute(q["query"], *q.get("params", [])) for q in queries]
