"""a scope epochs table in an in-process DuckDB, for :class:`~threetears.core.collections.scope_epochs.ScopeEpochs`
unit tests: real statements, real transactions, and the row locks PostgreSQL would take, judged here.

The statements ``ScopeEpochs`` sends run in DuckDB (the keyed helpers' SQL is one spelling there and on PostgreSQL),
each connection a transaction of its own (``BEGIN`` / ``COMMIT`` / ``ROLLBACK`` on its own cursor). DuckDB takes no row
locks, so the ones PostgreSQL takes are judged here, by key:

- a locked read (``FOR UPDATE OF t NOWAIT``, ``FOR SHARE OF t``) locks the row its first parameter names;
- a write locks every ``*``-led key it names (the writer's record and the lanes' rows, whose locks are the fences);
- a ``NOWAIT`` read of a row another open transaction locks is refused as PostgreSQL refuses it
  (``LockNotAvailableError``);
- any other statement that would wait on another open transaction's lock raises :class:`WouldWaitError`, and so does a
  write DuckDB finds conflicting with another open transaction's: a test that two writers never wait on each other
  fails on it.

Every statement is recorded with its arguments and the connection that sent it, for a test's count of reads.

A statement naming :data:`_MANY_KEYS` keys or more, and every one after it (a commit reads and writes the rows it left
and names none of them), runs on a thread, as a server runs it away from the caller's loop: 4,000 scopes' statements
took 0.1-0.2 s of CPU in DuckDB each, a turn of the test's loop that a busy pool runner stretched past the loop-stall
guard's limit (#1602). A small table's run where they are sent.
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import count
from typing import Any, Final

import asyncpg
import duckdb

#: the table's name
TABLE: Final = "scope_epochs"

#: a locked keyed read's clause, as ``Lock.of`` writes it
_LOCKED: Final = re.compile(r" FOR (UPDATE|SHARE) OF t( NOWAIT)?$")

#: the lock a touch takes first on its scopes' rows, inside its one statement (``row_epoch.touch_last_epoch_sql``,
#: the lane touch): DuckDB refuses a locking clause inside a statement, so the clause is cut before the statement
#: runs. The lock itself is judged as PostgreSQL would: the statement is a write, and a write here takes an update
#: lock on every ``*``-led key it names (below), which is every row that subquery locks. The real engines' locking
#: is held by ``tests/integration/test_touch_last_epoch_concurrency_live.py``.
_LOCKS_FIRST: Final = " FOR UPDATE) AS locked)"

#: the columns of the table as :func:`~threetears.core.collections.scope_epochs.scope_epochs_schema` declares it.
#: ``scope`` is in a linguistic collation (ICU ``en_us``), as PostgreSQL's default database collation (``en_US.utf8``)
#: is: there ``'*lane:ap|state:TX' < '*lane:ap}'`` is false, so a range by bare bounds that holds in code-point order
#: (YugabyteDB's ``C``) misses rows (2026-11-28: a lane's commit found none of its marks on PostgreSQL). A range must
#: state ``COLLATE "C"`` (``prefix_conditions``), here as there
_COLUMNS: Final = (
    "scope TEXT COLLATE en_us PRIMARY KEY, epoch BIGINT NOT NULL, previous_epoch BIGINT, writing BIGINT, pending BIGINT, "
    "last_epoch BIGINT, date_created TIMESTAMPTZ NOT NULL, date_updated TIMESTAMPTZ NOT NULL"
)


#: the keys a statement names from which the table's statements run on a thread
_MANY_KEYS: Final = 64


class WouldWaitError(AssertionError):
    """a statement would wait, on PostgreSQL, for another open transaction's lock."""


class EpochsDb:
    """the table, its locks and every statement sent.

    :param issued: whether the table has the ``issued`` column (the lanes' expand step); False is the table as it was
    :ivar sent: every statement sent: (connection id, statement, arguments); 0 is the pool's own (no transaction)
    :ivar answered: the rows each statement of ``sent`` answered, by its place there
    """

    def __init__(self, *, issued: bool = True) -> None:
        self._duck = duckdb.connect()
        extra = ", issued BIGINT" if issued else ""
        self._duck.execute(f'CREATE TABLE "{TABLE}" ({_COLUMNS}{extra})')
        self.sent: list[tuple[int, str, tuple[Any, ...]]] = []
        #: the rows each statement of :attr:`sent` answered, in the same order (a test's count of rows read)
        self.answered: list[int] = []
        # key -> {connection id: "share" | "update"}: the row locks open transactions hold
        self._locks: dict[str, dict[int, str]] = {}
        self._ids = count(1)
        # whether a statement named :data:`_MANY_KEYS` keys: from then on each runs on a thread
        self._large = False
        # one statement recorded, and its locks judged, at a time, whichever thread it runs on
        self._judging = threading.Lock()

    # -- what a test reads -----------------------------------------------------------------------------------------

    def rows(self) -> dict[str, dict[str, Any]]:
        """every row, by scope, as committed."""
        cursor = self._duck.cursor()
        found = cursor.execute(f'SELECT * FROM "{TABLE}"')
        names = [column[0] for column in found.description or ()]
        return {str(row[0]): dict(zip(names, row, strict=True)) for row in found.fetchall()}

    def cursor(self) -> Any:
        """a cursor of the database: a connection with a transaction of its own."""
        return self._duck.cursor()

    def drop_issued(self) -> None:
        """the lanes' column dropped (the migration's down step)."""
        self._duck.execute(f'ALTER TABLE "{TABLE}" DROP COLUMN issued')

    def add_issued(self) -> None:
        """the lanes' column added, nullable (the migration's up step)."""
        self._duck.execute(f'ALTER TABLE "{TABLE}" ADD COLUMN IF NOT EXISTS issued BIGINT')

    def statements(self, since: int = 0) -> list[tuple[int, str, tuple[Any, ...]]]:
        """the statements sent from ``since`` on."""
        return self.sent[since:]

    # -- connections ---------------------------------------------------------------------------------------------

    @property
    def pool(self) -> _Pool:
        """the L3 pool: ``fetch`` outside any transaction, ``acquire`` a connection."""
        return _Pool(self)

    def connection(self) -> Conn:
        """a connection, its transaction not yet open."""
        return Conn(self, next(self._ids))

    async def answered_to(self, conn_id: int, cursor: Any, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        """:meth:`run`, on a thread once a statement has named :data:`_MANY_KEYS` keys or more.

        :return: the rows it answers
        """
        named = sum(len(param) if isinstance(param, list | tuple) else 1 for param in params)
        self._large = self._large or named >= _MANY_KEYS
        if self._large:
            return await asyncio.to_thread(self.run, conn_id, cursor, sql, params)
        return self.run(conn_id, cursor, sql, params)

    def run(self, conn_id: int, cursor: Any, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        """run one statement as connection ``conn_id`` on ``cursor``, its locks judged first.

        :return: the rows it answers
        """
        with self._judging:
            self.sent.append((conn_id, sql, params))
            # a statement refused answers no row; its place in ``answered`` is kept so the two lists stay aligned
            place = len(self.answered)
            self.answered.append(0)
            locked = _LOCKED.search(sql)
            if locked is not None:
                mode = "update" if locked.group(1) == "UPDATE" else "share"
                self._lock(conn_id, str(params[0]), mode, nowait=locked.group(2) is not None)
                sql = sql[: locked.start()]
            elif not sql.lstrip().upper().startswith(("SELECT", "(SELECT", "WITH")):
                for key in _named_keys(params):
                    self._lock(conn_id, key, "update", nowait=False)
                sql = sql.replace(_LOCKS_FIRST, ") AS locked)")
        try:
            found = cursor.execute(sql, list(params))
        except duckdb.TransactionException as exc:
            raise WouldWaitError(f"connection {conn_id} would wait on another transaction's row: {sql}") from exc
        except duckdb.BinderException as exc:
            missing = re.search(r'column "?(\w+)"?', str(exc))
            if missing is not None and "not" in str(exc).lower():
                raise asyncpg.PostgresError.new(
                    {"C": "42703", "M": f'column "{missing.group(1)}" does not exist'}
                ) from exc
            raise
        if found.description is None:
            return []
        names = [column[0] for column in found.description]
        rows = [dict(zip(names, row, strict=True)) for row in found.fetchall()]
        self.answered[place] = len(rows)
        return rows

    def release(self, conn_id: int) -> None:
        """every lock connection ``conn_id`` holds, released at its transaction's end."""
        with self._judging:
            for holders in self._locks.values():
                holders.pop(conn_id, None)

    def _lock(self, conn_id: int, key: str, mode: str, *, nowait: bool) -> None:
        holders = self._locks.setdefault(key, {})
        others = {held for other, held in holders.items() if other != conn_id}
        conflicts = "update" in others or (mode == "update" and "share" in others)
        if conflicts and nowait:
            raise asyncpg.PostgresError.new(
                {"C": "55P03", "M": f'could not obtain lock on row in relation "{TABLE}" ({key})'}
            )
        if conflicts:
            raise WouldWaitError(f"connection {conn_id} would wait on another transaction's lock of {key!r}")
        if conn_id and holders.get(conn_id) != "update":
            holders[conn_id] = mode


def _named_keys(params: tuple[Any, ...]) -> list[str]:
    """the ``*``-led keys a write names: the writer's record and the lanes' rows."""
    keys: list[str] = []
    for param in params:
        values = param if isinstance(param, list | tuple) else [param]
        keys.extend(value for value in values if isinstance(value, str) and value.startswith("*"))
    return keys


class Conn:
    """one connection: its transaction on a cursor of its own, as ``CallerTransaction`` opens it."""

    def __init__(self, db: EpochsDb, conn_id: int) -> None:
        self._db = db
        self.id = conn_id
        self._cursor = db.cursor()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[Conn]:
        self._cursor.execute("BEGIN")
        try:
            yield self
        except BaseException:
            self._cursor.execute("ROLLBACK")
            self._db.release(self.id)
            raise
        self._cursor.execute("COMMIT")
        self._db.release(self.id)

    def transaction(self, **_: Any) -> Any:
        return self._transaction()

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return await self._db.answered_to(self.id, self._cursor, sql, params)

    async def fetchrow(self, sql: str, *params: Any) -> dict[str, Any] | None:
        rows = await self._db.answered_to(self.id, self._cursor, sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, *params: Any) -> str:
        await self._db.answered_to(self.id, self._cursor, sql, params)
        return "OK"


class _Pool:
    """the L3 pool: reads outside any transaction, and connections."""

    def __init__(self, db: EpochsDb) -> None:
        self._db = db

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return await self._db.answered_to(0, self._db.cursor(), sql, params)

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Conn]:
        yield self._db.connection()


class EpochsCollection:
    """the epochs table's collection, as ``ScopeEpochs`` and a transaction's settle reach it."""

    table_name = TABLE
    invalidation_columns = ()
    writes_delta_files = False
    advances_write_generation = False

    def __init__(self, db: EpochsDb) -> None:
        self.required_l3_pool = db.pool

    async def invalidate_cache_many(self, keys: Any, **_: Any) -> None:
        return None

    def add_l1_change_listener(self, listener: Any) -> Any:
        return lambda: None
