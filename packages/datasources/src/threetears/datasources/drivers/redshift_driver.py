"""``redshift_connector``-backed concrete :class:`Driver` for Amazon Redshift.

datasource-task-11: implements the :class:`Driver` ABC against AWS's
official ``redshift_connector`` (Apache-2.0) lib. THIS DRIVER IS THE
WHOLE REASON the datasource migration exists -- ``asyncpg`` against
``information_schema.columns`` on Redshift never completes (timed out
at 60s / 120s / 300s in production); ``redshift_connector`` handles
the Redshift pg-protocol quirks correctly.

architecture (DS-11-01..15):

- **AsyncSyncBridge for sync->async**. ``redshift_connector`` is a
  DB-API sync library; every blocking call runs through the shared
  :class:`AsyncSyncBridge` from
  :mod:`threetears.datasources.drivers.sync_bridge`. driver does NOT
  instantiate :class:`concurrent.futures.ThreadPoolExecutor` directly
  (enforcement test catches drift).
- **connection cache** (a tuple replaced whole) of size
  :attr:`RedshiftConnectionConfig.connection_cache_size`. Redshift
  TLS+auth costs 1-3s per fresh connection, so the cache amortizes
  the handshake across queries. mutations guarded by
  :class:`asyncio.Lock` (single-event-loop assumption documented per
  DS-11-15).
- **open-connection semaphore** (:class:`asyncio.Semaphore`) sized to
  ``connection_cache_size``. every connection-holding call acquires it
  BEFORE opening, so simultaneously-open connections never exceed the
  cache size: the (cache_size + 1)th concurrent caller waits instead of
  opening a connection past the warehouse user's CONNECTION LIMIT. the
  executor (``executor_max_workers``) bounds concurrent WORK; this
  bounds concurrent open CONNECTIONS -- a burst of N concurrent
  ``fetch()`` can no longer open N connections. NB across the fleet the
  hard cap is per-driver-instance: total open for a warehouse user is
  ``hub_replicas x connection_cache_size``, so the user's CONNECTION
  LIMIT must be sized to the replica count.
- **DB-API ``$1`` -> ``%s`` placeholder translation** via the shared
  :func:`threetears.datasources.drivers.sql_fragments.translate_placeholders`
  helper with ``target_style="pyformat"``.
- **server-side streaming** via cursor ``arraysize`` +
  ``fetchmany()`` in :meth:`fetch_iter`, wrapped per-chunk through
  the bridge so the asyncio caller stays responsive while the worker
  thread pulls rows.
- **cancellation via best-effort connection-close** (DS-11-08 with the
  ambiguity called out in the implementation notes below).
  ``redshift_connector.Connection`` does NOT expose a public
  ``cancel()`` method (verified against the v2.1.x source); the only
  cancellation primitive is :meth:`Connection.close`, which sends the
  pgwire ``TERMINATE`` message + drops the socket. on
  :class:`asyncio.CancelledError` the driver first ends the session on
  the warehouse (``pg_terminate_backend`` from a fresh login, by the
  pid read at open), then runs ``conn.close()`` in a separate thread,
  each guarded by ``asyncio.wait_for(..., 5.0)``, and evicts the
  connection from the cache (a closed connection cannot be reused);
  every such statement is a ``datasource.driver.statement.cancelled_on_leave``
  count by outcome. on the rare timeout/failure path the
  ``datasource.driver.cancellation.failed`` counter is incremented,
  matching the shared observability contract.
- **secret handling** via :meth:`RedshiftConnectionConfig.resolve_password`
  returning :class:`pydantic.SecretStr`; ``.get_secret_value()`` is
  unwrapped at the LAST moment inside
  :func:`redshift_connector.connect`. backend exceptions wrapped with
  ``raise X from None`` so the cause chain cannot smuggle the
  password value into logs.
- **lazy fill** -- ``__init__`` does NO I/O; connections open on
  first query.
- **pod-crash mitigation** via :func:`weakref.finalize` (DS-11-11):
  best-effort cache drain at GC time. NOT a guarantee against SIGKILL
  pod crashes; document accordingly.

deviation from shard 11 spec (DS-11-08):

the shard text presumes ``redshift_connector.Connection.cancel()``
exists. it does NOT. ``cancel()`` is also absent from
:class:`redshift_connector.Cursor`. the AWS lib v2.1.14 has no
in-flight-query cancel primitive; only socket close. this driver
uses ``conn.close()`` as the cancellation mechanism -- closes the
pgwire socket, which causes Redshift's backend to detect the
disconnect and abort the running query on its WLM slot.
trade-off: the connection becomes unusable after cancel (eviction is
automatic, not an error path); the WLM slot frees within a few
seconds of the FIN; the driver pays the TLS+auth cost on the next
fresh connection.

close concurrency (DS-09-12 / DS-11-10):

- :meth:`close` sets :attr:`_closed` first; subsequent calls early-
  return; subsequent in-flight method calls raise :class:`RuntimeError`.
- every cached connection is closed in a worker thread (NOT on the
  asyncio event loop) via the bridge.
- every close, on whatever thread, goes through
  :func:`_close_connection_sync`, which empties the thread's OpenSSL
  error queue afterwards. closing a connection that is already dead
  is a failed TLS write, and the record it leaves in that per-thread
  queue is read as a broken pipe by every other TLS connection the
  thread serves -- on the event loop, the whole process's.
- :meth:`AsyncSyncBridge.close` uses ``shutdown(wait=False)``;
  ``wait=True`` would deadlock the event loop.

transactions, per-statement timeouts, and the read path (dsd-task-01):

the three changes below share one root cause and therefore one code
path -- ``redshift_connector`` runs without autocommit and its
``Cursor.execute`` issues ``begin transaction`` whenever the session is
idle (``redshift_connector/cursor.py`` lines 251-254, verified against
v2.1.7). every statement therefore runs inside a real transaction
block, which is what makes all three of these true at once:

- **a transaction is expressible, and needs no explicit BEGIN.**
  :meth:`RedshiftDriver.begin` pins the CONNECTION -- not merely the
  result -- for the unit of work's whole life; the block opens with the
  first statement. an explicit ``BEGIN`` would nest and warn.
  ``CREATE TABLE AS`` / ``DROP`` / ``ALTER`` / ``GRANT`` are all
  transactional on Redshift, so a correct promote is expressible once
  the statements share a session.
- **the per-statement timeout override is ``SET LOCAL``.** Redshift
  documents ``SET [ SESSION | LOCAL ] parameter { TO | = } value``, and
  ``SET LOCAL`` scopes to the transaction block already open, unwinding
  on the commit or rollback that ends it. that makes the leak
  structurally impossible rather than merely unlikely. because the
  ``SET LOCAL`` semantics cannot be proven from a unit test, the
  release path ALSO re-asserts the datasource ceiling whenever a
  checkout lowered it (see :meth:`RedshiftDriver._reset_session_sync`)
  -- belt and braces, and the requirement admits either.
  ``query_timeout_seconds`` is the connection-level CEILING; the
  per-statement value is the caller's.
- **the read path closes its transaction on release.** a completed
  ``SELECT`` used to return a connection to the cache holding an open
  snapshot and its locks, which is what made a ``DROP`` or an ownership
  change block behind a *finished* query. every acquire site now
  routes its release through :meth:`RedshiftDriver._finish_checkout`,
  from a ``finally``.

one consequence worth knowing: the ``SET`` statements issued at
connection open (``statement_timeout``, ``search_path``) are COMMITTED
there, because a session-level ``SET`` made inside a block that later
rolls back is discarded with it -- and the release path now rolls back
on every checkout.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import math
import socket
import ssl
import threading
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

try:
    import redshift_connector
except ImportError as exc:  # pragma: no cover -- environments without the extra
    # the factory imports this module under try/except ImportError, so without the extra the
    # package still imports and a REDSHIFT-typed config raises this, whose install hint is more
    # actionable than the bare ImportError ``import redshift_connector`` would otherwise raise.
    raise ImportError(
        "redshift-connector not installed; install via 'pip install 3tears-datasources[redshift]'"
    ) from exc

if TYPE_CHECKING:
    # type-only aliases so the ``: "RedshiftConnection"`` annotations
    # below don't trip mypy's attribute-resolution on the dynamically-
    # typed redshift_connector module (it ships no stubs). runtime
    # references go through ``redshift_connector.connect`` /
    # ``conn.cursor`` and friends; mypy only sees this block.
    RedshiftConnection = Any
    RedshiftCursor = Any

from threetears.core.frozen_state import EMPTY, with_entry, without_entry
from threetears.core.sql_fragments import FilterValue
from threetears.core.declared import whole_read
from threetears.core.fingerprint import fingerprint_sql, relation_key_expression
from threetears.datasources.config import RedshiftConnectionConfig
from threetears.datasources.drivers._redshift_connector_internals import connection_socket, result_type_modifiers
from threetears.datasources.bounded_rows import DEFAULT_PAGE_ROWS, BoundedRows, RowBudget, start_budget
from threetears.datasources.reply_arrow import ArrowBudget, BoundedArrow, rows_table, start_arrow_budget
from threetears.datasources.drivers.sync_bridge import AsyncSyncBridge, to_thread
from threetears.datasources.drivers.statement_rows import LAST_QUERY_INSERTED_SQL
from threetears.datasources.drivers.statement_rows import writes_rows
from threetears.datasources.drivers.statement_columns import StatementColumn, redshift_statement_columns
from threetears.datasources.drivers.sql_fragments import (
    translate_placeholders,
    build_filter,
    build_set_local_statement_timeout_sql,
    build_set_search_path_sql,
    build_set_statement_timeout_sql,
)

from threetears.datasources.drivers.base import (
    CallbackTransaction,
    ColumnRow,
    Driver,
    RelationFingerprint,
    TableRow,
    Transaction,
    _OTEL_METRICS,
    _drivers_meter,
    _instrument_cache,
    check_max_rows,
    log_unselectable_relations,
    observed,
)
from threetears.datasources.drivers.connect_guard import ConnectGuard, guarded_connect
from threetears.datasources.export import (
    DriverExportUnsupportedError,
    ExportConfig,
    ExportResult,
    redshift_unload_statement,
)
from threetears.datasources.drivers.errors import (
    DriverConnectError,
    DriverConnectionWaitError,
    DriverCredentialPausedError,
    connect_error_from,
    required_password,
)
from threetears.observe import FrozenWeakKeys, FrozenWeakSet, contain, get_logger, spawn_background, traced

__all__ = [
    "DriverCancellationError",
    "DriverQueryError",
    "RedshiftDriver",
]

log = get_logger(__name__)


# ---------------------------------------------------------------------------
# SQL constants (DS-11-07)
# ---------------------------------------------------------------------------


#: the privilege test every catalog query applies: the datasource's own user can SELECT the
#: relation. a least-privilege warehouse user is granted a few tables of a schema it can see
#: whole, and ``SVV_TABLES`` / ``SVV_COLUMNS`` list them all; without this the catalog carried
#: tables every later read of which -- the coverage probe, the schema tool -- raised 42501
#: permission denied. the name is schema-qualified and quoted so a keyword or case-sensitive
#: name resolves to itself. the catalog therefore follows the grants by construction: a revoked
#: table drops out at the next introspection, a new grant comes in.
#:
#: ``has_table_privilege`` RAISES on a relation outside ``pg_class`` -- a Spectrum external table,
#: whose access is the external schema's USAGE, not a per-table grant -- and one such row would fail
#: the query for every table in scope. so each use sits behind a ``CASE`` on ``table_type``: SQL
#: takes a ``CASE`` branch only when it applies, where the operands of an ``AND`` have no order.
#:
#: ``has_table_privilege`` also RAISES (``42501 permission denied for schema``) on a table in a
#: schema the user has no USAGE on, and ``SVV_TABLES`` lists such tables all the same, so one such
#: schema in the allow-list failed the read for every schema in it. the table check therefore runs
#: only inside a ``CASE`` on ``has_schema_privilege(..., 'USAGE')``, which never raises for a schema
#: that exists: a table in a schema the user cannot use is not selectable, and is logged as left out.
#:
#: the name is resolved against the CURRENT catalog, not the statement's snapshot, so a relation
#: dropped or renamed mid-read raises ``42P01``; :func:`_privilege_rows` runs the statement again.
#: the answer is a column (``selectable``), not a WHERE filter, so the driver can say what it left
#: out for want of a grant (:func:`~threetears.datasources.drivers.base.log_unselectable_relations`).
_SELECTABLE = (
    "CASE WHEN has_schema_privilege(current_user, table_schema, 'USAGE') "
    "THEN has_table_privilege(current_user, quote_ident(table_schema) || '.' || quote_ident(table_name), 'SELECT') "
    "ELSE FALSE END"
)


#: list tables visible inside the schema allow-list.
#:
#: NOTE 1 (placeholder shape): Redshift's ``redshift_connector`` lib
#: does NOT support passing a python ``list[str]`` as a parameter for
#: ``ANY(%s)`` (verified empirically: it raises
#: ``ArrayContentNotSupportedError: oid 25 not supported as array
#: contents`` -- text arrays as bind params are explicitly rejected
#: by the lib's ``make_params`` implementation). the driver builds
#: an ``IN (%s, %s, ...)`` clause with one placeholder per schema at
#: call time. the ``{placeholders}`` token is the only piece the
#: driver substitutes -- schema values are still bound via ``%s`` so
#: the contract stays parameterized (NOT SQL-injection-vulnerable).
#:
#: NOTE 2 (source view): we query ``SVV_TABLES`` rather than
#: ``information_schema.tables`` because ``information_schema.*`` on
#: Redshift is a leader-node-only view, slow under WLM contention
#: (observed up to ~7min for ``information_schema.columns`` against
#: ``reporting_prod``). ``SVV_TABLES`` / ``SVV_COLUMNS`` are
#: Redshift-native system views that surface the same rows but
#: execute in seconds and support arbitrary aggregates (which
#: ``information_schema.columns`` does NOT -- LISTAGG over it raises
#: ``Specified types or functions not supported on Redshift tables``).
_REDSHIFT_TABLES_SQL_TEMPLATE = (
    """
SELECT table_schema, table_name,
       CASE WHEN table_type = 'BASE TABLE' THEN """
    + _SELECTABLE
    + """ ELSE FALSE END AS selectable
FROM SVV_TABLES
WHERE table_schema IN ({placeholders})
AND table_type = 'BASE TABLE'
ORDER BY table_schema, table_name
"""
).strip()


#: the relations in the allow-list the user can read, as their OWN statement.
#:
#: ``has_table_privilege`` is a leader-node-only function and the column-hash query's ``LISTAGG``
#: runs on the compute nodes; Redshift refuses one statement mixing the two (``0A000 Specified
#: types or functions (one per INFO message) not supported on Redshift tables`` -- seen on the
#: warehouse when the check was joined into the hash query, 2026-10-07). so the check runs
#: here, over ``SVV_TABLES`` alone (the shape :data:`_REDSHIFT_TABLES_SQL_TEMPLATE` proves
#: runs), and ``list_columns`` / ``table_hashes`` keep their unchanged queries and drop, in
#: python, every row outside the set this returns -- on the same connection, one statement
#: after the other. ``SVV_COLUMNS`` carries no ``table_type`` to guard the check with, which
#: is the other reason it cannot ride the column queries. a local table or view is kept only
#: with its SELECT grant and its schema's USAGE; an external table passes, its access being the external schema's
#: USAGE (see :data:`_SELECTABLE`).
_REDSHIFT_SELECTABLE_RELATIONS_SQL_TEMPLATE = (
    """
SELECT table_schema, table_name,
       CASE WHEN table_type IN ('BASE TABLE', 'VIEW') THEN """
    + _SELECTABLE
    + """ ELSE TRUE END AS selectable
FROM SVV_TABLES
WHERE table_schema IN ({placeholders})
"""
).strip()

#: how many times a privilege statement is run when a relation vanished under it (see
#: :func:`_privilege_rows`); past this the warehouse is mid-churn and the sweep fails loudly
NAME_RACE_ATTEMPTS = 3

#: SQLSTATE ``undefined_table``: what ``has_table_privilege`` raises for a name that no longer resolves
_UNDEFINED_TABLE = "42P01"


#: the boolean columns of one relation, for the fingerprint: Redshift refuses to cast a boolean to
#: text, so those columns render through a ``CASE`` instead (``relation_key_expression``). bound
#: lower-cased: SVV_COLUMNS holds an unquoted name as Redshift folds it (checked on the warehouse,
#: 2026-10-07: ``Reporting_Prod`` matches nothing, ``reporting_prod`` matches)
_REDSHIFT_BOOLEAN_COLUMNS_SQL = (
    "SELECT column_name FROM SVV_COLUMNS WHERE table_schema = %s AND table_name = %s AND data_type = 'boolean'"
)

#: the same, for a relation named without its schema: the search path decides which table it is
_REDSHIFT_UNQUALIFIED_BOOLEAN_COLUMNS_SQL = (
    "SELECT column_name FROM SVV_COLUMNS WHERE table_schema = ANY(current_schemas(false)) "
    "AND table_name = %s AND data_type = 'boolean'"
)

#: Redshift's per-row fingerprint number (:func:`~threetears.core.fingerprint.fingerprint_sql`): it
#: has ``STRTOL`` where Postgres casts through ``bit(32)``, and the cast to ``DECIMAL(38,0)`` keeps
#: the sum from wrapping (``SUM`` over ``BIGINT`` stays ``BIGINT`` here)
_REDSHIFT_ROW_NUMBER = "CAST(STRTOL(SUBSTRING(MD5(k), 1, 8), 16) AS DECIMAL(38,0))"


#: list columns for every table in the schema allow-list. ``is_nullable``
#: surfaces as the raw warehouse string -- the Tier-2 hash depends on
#: byte-equality with the warehouse-side MD5 (see
#: :data:`_REDSHIFT_TABLE_HASHES_SQL_TEMPLATE`). ``SVV_COLUMNS`` over
#: ``information_schema.columns`` -- see notes on the tables template.
#:
#: NOTE: SVV_COLUMNS' ``data_type`` strings differ from
#: ``information_schema.columns`` (e.g. ``character varying`` vs
#: ``VARCHAR``). the python-side ``compute_column_hash`` MUST be
#: applied over the same rows that the warehouse-side MD5 sees, so
#: as long as both sides observe SVV_COLUMNS, byte-equivalence holds.
#: cross-driver hash equivalence (asyncpg vs redshift) is NOT
#: guaranteed; same-driver python-vs-SQL IS guaranteed.
_REDSHIFT_COLUMNS_SQL_TEMPLATE = """
SELECT table_schema, table_name, column_name, data_type, is_nullable, ordinal_position
FROM SVV_COLUMNS
WHERE table_schema IN ({placeholders})
ORDER BY table_schema, table_name, ordinal_position
""".strip()


#: per-table MD5 over the column shape (Tier-2 change-probe). same
#: payload formula as the asyncpg driver. byte-equivalent to the
#: python-side ``column_hash_payload`` helper ON THE SAME ROWS -- i.e.
#: both sides MUST read from SVV_COLUMNS for the equivalence to hold.
#:
#: EACH COLUMN IS HASHED BEFORE THE LISTAGG, AND THAT IS LOAD-BEARING.
#: Redshift refuses a LISTAGG result over 65535 bytes, and the previous
#: formula aggregated the raw ``name:type:nullable`` strings, so the
#: payload grew with name lengths. Introspecting ripple's nine source
#: schemas failed outright -- ``influencers.test_targetsmart`` has 1462
#: columns whose raw payload is 69,210 bytes, and ONE table over the
#: limit failed the query for all 5,615 tables in scope, leaving the
#: datasource with no catalog at all.
#:
#: Pre-hashing makes the payload 33 bytes per column regardless of name
#: length: a ceiling of ~1985 columns against Redshift's own 1600-column
#: table limit, so it can no longer overflow here.
#:
#: CHANGING THIS FORMULA CHANGES EVERY STORED HASH, and the python side
#: in ``threetears.datasources.introspection.column_hash_payload`` must
#: change identically in the same commit or the two stop agreeing and
#: every sweep reports spurious changes forever.
_REDSHIFT_TABLE_HASHES_SQL_TEMPLATE = """
SELECT table_schema, table_name,
       MD5(LISTAGG(MD5(column_name || ':' || data_type || ':' || COALESCE(is_nullable, '')), ',') WITHIN GROUP (ORDER BY ordinal_position)) AS column_hash
FROM SVV_COLUMNS
WHERE table_schema IN ({placeholders})
GROUP BY table_schema, table_name
ORDER BY table_schema, table_name
""".strip()


def _is_undefined_table(exc: BaseException) -> bool:
    """report whether ``exc`` is Redshift saying a relation named in the statement does not exist.

    :param exc: the error a statement raised
    :ptype exc: BaseException
    :return: True for SQLSTATE 42P01
    :rtype: bool
    """
    detail = exc.args[0] if exc.args else None
    return isinstance(detail, dict) and detail.get("C") == _UNDEFINED_TABLE


def _privilege_rows(conn: RedshiftConnection, cursor: Any, sql: str, params: tuple[str, ...]) -> list[tuple[Any, ...]]:
    """run a statement that answers ``has_table_privilege``, outlasting a relation dropped under it.

    the check takes a NAME, and Redshift resolves it against the CURRENT catalog rather than the
    statement's: a relation a promote drops or renames between ``SVV_TABLES``' listing and the
    check raises ``42P01`` and fails the statement for every relation in scope. ``SVV_TABLES``
    exposes no OID to ask by instead (as the Postgres driver does), so the statement is run again
    -- after a rollback, in a fresh transaction whose snapshot no longer lists the relation -- at
    most :data:`NAME_RACE_ATTEMPTS` times. any other error is raised at once.

    :param conn: the connection ``cursor`` belongs to (rolled back between attempts)
    :ptype conn: RedshiftConnection
    :param cursor: open cursor
    :ptype cursor: Any
    :param sql: the rendered privilege statement
    :ptype sql: str
    :param params: the schema allow-list, bound once per placeholder
    :ptype params: tuple[str, ...]
    :return: the statement's rows
    :rtype: list[tuple[Any, ...]]
    :raises Exception: the statement's error, when it is not 42P01 or the attempts are spent
    """
    attempt = 1
    while True:
        try:
            cursor.execute(sql, params)
            rows: list[tuple[Any, ...]] = cursor.fetchall()
            return rows
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- classified, then re-raised unless it is the one retryable race
            if attempt >= NAME_RACE_ATTEMPTS or not _is_undefined_table(exc):
                raise
            log.info(
                "a relation vanished under the catalog's privilege check; reading again (attempt %d of %d): %s",
                attempt + 1,
                NAME_RACE_ATTEMPTS,
                exc,
            )
            conn.rollback()
            attempt += 1


def _selectable_relations(
    conn: RedshiftConnection, cursor: Any, selectable_sql: str, params: tuple[str, ...]
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """the ``(schema, table)`` pairs in the allow-list the connected user can and cannot read.

    run as a statement of its own: see :data:`_REDSHIFT_SELECTABLE_RELATIONS_SQL_TEMPLATE`.

    :param conn: the connection ``cursor`` belongs to
    :ptype conn: RedshiftConnection
    :param cursor: open cursor on the connection the column query will use next
    :ptype cursor: Any
    :param selectable_sql: the rendered selectable-relations statement
    :ptype selectable_sql: str
    :param params: the schema allow-list, bound once per placeholder
    :ptype params: tuple[str, ...]
    :return: ``(readable, unreadable)``
    :rtype: tuple[set[tuple[str, str]], set[tuple[str, str]]]
    """
    readable: set[tuple[str, str]] = set()
    unreadable: set[tuple[str, str]] = set()
    for row in _privilege_rows(conn, cursor, selectable_sql, params):
        (readable if row[2] else unreadable).add((row[0], row[1]))
    return readable, unreadable


def _build_in_clause(n: int) -> str:
    """build a ``%s, %s, ...`` placeholder string for n positional bind params.

    used by the introspection SQL methods to construct
    ``WHERE table_schema IN (...)`` with one parameterized placeholder
    per schema. fully parameterized (NOT a SQL-injection vector --
    only the placeholder *count* depends on the schema-list length;
    schema values are still bound via the cursor's parameter machinery).

    :param n: number of placeholders (= number of schemas)
    :ptype n: int
    :return: a comma-separated ``%s`` sequence, e.g. ``"%s, %s, %s"``
    :rtype: str
    """
    return ", ".join(["%s"] * n)


#: cheapest possible round-trip for :meth:`RedshiftDriver.test_connection`.
_PING_SQL = "SELECT 1"


@dataclasses.dataclass
class _Checkout:
    """one connection checked out of the cache, and what release owes it.

    the driver hands a connection out in three places (single-statement
    query, streaming ``fetch_iter``, and a pinned transaction) and every
    one of them owes the same two things on release: close the open
    transaction, and restore the datasource timeout ceiling if a
    per-statement override was applied. carrying that state on one
    object is what keeps the release path from drifting into three
    partial copies -- the two fixes share a code path deliberately.

    :param conn: the checked-out redshift connection
    :ptype conn: RedshiftConnection
    :param timeout_overridden: True once a ``SET LOCAL
        statement_timeout`` has run on this checkout, so the release
        path re-asserts the ceiling
    :ptype timeout_overridden: bool
    :param poisoned: True when the connection must NOT go back in the
        cache (cancelled mid-statement, or its release-path reset
        failed)
    :ptype poisoned: bool
    """

    conn: "RedshiftConnection"
    timeout_overridden: bool = False
    poisoned: bool = False


@dataclasses.dataclass(frozen=True)
class _StatementDeadline:
    """when a statement's caller stops waiting, on :func:`time.monotonic`'s clock.

    The ``SET LOCAL statement_timeout`` a statement runs under is read from this at the moment it is sent, not
    when the statement was asked: the wait for a connection, a login (up to ``connect_timeout_seconds`` behind the
    credential's other logins), the session setup and the bridge's queue all come before it, and every second of
    them spent would otherwise be a second the statement could run on in the warehouse after its caller left.
    Redshift's ``statement_timeout`` "includes planning, queueing in workload management (WLM), and
    execution time", so a statement sent under what is left ends within about a second of the caller's deadline,
    queued or running.

    :param at: the monotonic time the caller's deadline ends
    :ptype at: float
    """

    at: float

    def seconds_left(self) -> int:
        """the whole seconds left, never less than one (Redshift takes no zero; zero would turn the limit off).

        :return: the seconds the statement may still take
        :rtype: int
        """
        return max(1, math.ceil(self.at - time.monotonic()))


def _report_late_terminate(unit: asyncio.Future[None]) -> None:
    """say how a terminate finished after nobody was waiting for it.

    :param unit: the finished terminate
    :ptype unit: asyncio.Future[None]
    :return: nothing
    :rtype: None
    """
    if unit.cancelled():
        return
    error = unit.exception()
    if error is None:
        log.info("redshift server-side terminate finished after its wait ended")
    else:
        log.warning(
            "redshift server-side terminate failed after its wait ended: %s",
            type(error).__name__,
        )


#: Linux's ceiling on ``TCP_KEEPCNT`` (``MAX_TCP_KEEPCNT``); a larger value is refused.
_MAX_KEEPALIVE_PROBES = 127


def _keepalive_probe_plan(cfg: RedshiftConnectionConfig) -> tuple[int, int, int]:
    """the keepalive (idle, interval, count) to set: the configured one, widened to the ceiling.

    keepalive cannot tell a dead socket from a path that swallows its probes, and such
    paths exist: Docker Desktop's VM network (the whole local devx stack on macOS)
    answers none, so a socket from a container dies with ``ETIMEDOUT`` exactly
    idle + count x interval after the warehouse last spoke, however alive the
    warehouse is. on such a path the window IS a statement timeout, and the 60s
    default silently undercut the 300s ``query_timeout_seconds`` ceiling: the hub's
    table-hash probe died there on every sweep with ``[Errno 110]``. the warehouse
    ends any statement by the ceiling itself (Redshift's ``statement_timeout``
    counts WLM queue time too), so a window that reaches the ceiling never kills a
    statement the warehouse may still answer, and a really dead socket still frees
    its worker, by the ceiling instead of "forever" -- the hang keepalive exists to
    end. widening raises the probe COUNT, keeping idle and interval, so the probe
    cadence that holds NAT state warm does not change; past Linux's 127-probe
    limit the interval widens instead. a configured window already past the
    ceiling is kept exactly.

    :param cfg: datasource config carrying the keepalive knobs and the statement ceiling
    :ptype cfg: RedshiftConnectionConfig
    :return: ``(idle_seconds, interval_seconds, probe_count)``
    :rtype: tuple[int, int, int]
    """
    idle = cfg.tcp_keepalive_idle_seconds
    interval = cfg.tcp_keepalive_interval_seconds
    count = cfg.tcp_keepalive_count
    probing = cfg.query_timeout_seconds - idle
    if idle + count * interval < cfg.query_timeout_seconds:
        count = -(-probing // interval)
        if count > _MAX_KEEPALIVE_PROBES:
            count = _MAX_KEEPALIVE_PROBES
            interval = -(-probing // count)
    return idle, interval, count


def _apply_socket_keepalive(conn: RedshiftConnection, cfg: RedshiftConnectionConfig) -> None:
    """apply aggressive OS-level TCP keepalive on a redshift_connector connection.

    redshift_connector's ``connect()`` accepts only the ``tcp_keepalive`` bool, so
    the granular idle / interval / count from :class:`RedshiftConnectionConfig` are
    set here via ``setsockopt`` on the ``SSLSocket`` it opened. best-effort +
    platform-guarded: ``TCP_KEEPIDLE`` / ``TCP_KEEPINTVL`` / ``TCP_KEEPCNT`` are
    Linux socket options (the hub + tool pods run Linux); one absent on the host
    platform is skipped, and a ``setsockopt`` failure is logged, not raised -- the
    connection is usable, only half-dead-socket detection falls back to the system
    default. detection window ~= idle + count * interval, never shorter than the
    statement ceiling (see :func:`_keepalive_probe_plan`).

    :param conn: live redshift_connector connection to tune
    :ptype conn: RedshiftConnection
    :param cfg: datasource config carrying the keepalive knobs
    :ptype cfg: RedshiftConnectionConfig
    :return: nothing
    :rtype: None
    """
    if not cfg.tcp_keepalive:
        return
    sock = connection_socket(conn)
    if sock is None:
        log.warning("redshift keepalive: connection exposes no socket; leaving keepalive at the system default")
        return
    idle, interval, count = _keepalive_probe_plan(cfg)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for opt_name, value in (
            ("TCP_KEEPIDLE", idle),
            ("TCP_KEEPINTVL", interval),
            ("TCP_KEEPCNT", count),
        ):
            opt = getattr(socket, opt_name, None)
            if opt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)
    except OSError as exc:
        log.warning(
            "redshift keepalive: setsockopt failed (%s); connection usable, keepalive at system default",
            exc,
        )


#: server-side fetchmany batch size for :meth:`fetch_iter`. tunable in
#: the future via a new :class:`RedshiftConnectionConfig` field; for
#: today the value is local because it's a streaming-chunk constant,
#: NOT a pool/executor/timeout knob (the enforcement test's banned
#: kwarg set excludes ``arraysize``).
_FETCH_ITER_ARRAYSIZE = 1000


#: cancel-callback timeout for the cancellation path (DS-11-08).
#: ``redshift_connector.Connection.close()`` (used as our cancel
#: primitive since the lib has no ``cancel()`` API) opens no
#: secondary socket but can still block on the TERMINATE write if
#: the TCP send buffer is wedged. the wait_for guard makes the
#: failure observable rather than silent. the production default of
#: ``RedshiftDriver(cancel_timeout_seconds=)``; module-level so the
#: enforcement test's ``timeout=Constant`` walker doesn't flag the
#: call site (Name reference, not Constant literal).
_CANCEL_TIMEOUT_SECONDS = 5.0

#: a statement that has waited this long for one of the driver's own connections (the connection semaphore) is
#: logged while it still waits, and again when it gets one. WHY: the semaphore had no bound and no log line, so an
#: export queued behind this worker's other reads waited minutes unseen (2026-12-02: 1,000-row exports took
#: 205-246 s); a few seconds is already far past a free connection's wait (none), and short of every statement deadline
_CONNECTION_WAIT_NOTICE_SECONDS = 5.0

#: the warehouse label (``query_group``) of each kind of statement this driver sends, so one query of the warehouse's
#: history (``sys_query_history.query_label``, ``stl_query.label``, ``stv_inflight``) shows what we ran and of what
#: kind, without request data. WHY: exports failed waiting in a warehouse queue our own abandoned
#: statements may have filled, and nothing on the warehouse side said which statements were ours. Fixed labels only,
#: never request data; each at most 15 characters, the width ``stv_inflight`` keeps (stl_query keeps 30). A label
#: also routes a statement to a WLM queue that lists it as a query group; none of these names one unless the
#: warehouse's owner lists it.
QUERY_GROUP_READ = "3tears_read"
QUERY_GROUP_EXPORT = "3tears_export"
QUERY_GROUP_FINGERPRINT = "3tears_fprint"
QUERY_GROUP_HOUSEKEEPING = "3tears_house"

#: every label :data:`QUERY_GROUP_READ` and its siblings name: the only text a ``SET LOCAL query_group`` may carry
_QUERY_GROUPS = frozenset({QUERY_GROUP_READ, QUERY_GROUP_EXPORT, QUERY_GROUP_FINGERPRINT, QUERY_GROUP_HOUSEKEEPING})


# ---------------------------------------------------------------------------
# Exception types (DS-11-12)
# ---------------------------------------------------------------------------


class DriverQueryError(Exception):
    """raised when a query fails for non-cancellation reasons.

    cancellation propagates via :class:`asyncio.CancelledError`
    (subclassed by :class:`DriverCancellationError`); all other
    backend failures wrap in this type. messages MUST NOT carry
    credentials -- if a future contributor wants to embed SQL in the
    message, scrub bind-parameter values first.
    """


class DriverCancellationError(asyncio.CancelledError):
    """redshift-specific cancellation marker.

    subclass of :class:`asyncio.CancelledError` so existing
    ``except asyncio.CancelledError`` handlers still catch it. lets
    callers that want to distinguish driver-initiated cancellation
    from generic asyncio cancellation do so via
    ``isinstance(exc, DriverCancellationError)`` without breaking the
    propagation contract.
    """


# ---------------------------------------------------------------------------
# Per-driver-type metric helpers (DS-11-13)
# ---------------------------------------------------------------------------


def _get_cancellation_fired_counter() -> Any:
    """fetch-or-create the ``datasource.driver.cancellation.fired`` counter.

    bumped from the cancel callback after a successful (in-time)
    ``conn.close()``. matches the asyncpg-driver pattern so the metric
    surface is uniform across drivers.

    :return: OTel Counter (or None if OTel isn't installed)
    :rtype: Any
    """
    result: Any = None
    if _OTEL_METRICS:
        key = ("redshift", "datasource.driver.cancellation.fired")

        def _build() -> Any:
            """
            creates this instrument on the drivers' meter.

            :return: the new OTel instrument
            :rtype: Any
            """
            meter = _drivers_meter()
            instrument = meter.create_counter(
                name="datasource.driver.cancellation.fired",
                description="datasource driver cancellation fired count",
            )
            return instrument

        result = _instrument_cache.get(key, _build)
    return result


def _get_cancellation_failed_counter() -> Any:
    """fetch-or-create the ``datasource.driver.cancellation.failed`` counter.

    bumped when the wrapped ``wait_for(conn.close(), 5.0)`` times out
    or otherwise raises. matches DS-11-08's observable-failure
    requirement -- the cancel path is NEVER silent.

    :return: OTel Counter (or None if OTel isn't installed)
    :rtype: Any
    """
    result: Any = None
    if _OTEL_METRICS:
        key = ("redshift", "datasource.driver.cancellation.failed")

        def _build() -> Any:
            """
            creates this instrument on the drivers' meter.

            :return: the new OTel instrument
            :rtype: Any
            """
            meter = _drivers_meter()
            instrument = meter.create_counter(
                name="datasource.driver.cancellation.failed",
                description="datasource driver cancellation failed count",
            )
            return instrument

        result = _instrument_cache.get(key, _build)
    return result


def _get_cancelled_on_leave_counter(meter: Any = None) -> Any:
    """fetch-or-create the ``datasource.driver.statement.cancelled_on_leave`` counter.

    one count per statement its caller left while it was sent (the caller's task was cancelled: its wait expired,
    it was stopped, its host gave up on it), with ``outcome``: ``terminated`` (``pg_terminate_backend`` ended its
    session on the warehouse), ``terminate_failed`` (the terminate did not finish or failed: the statement may run
    on until its ``statement_timeout``), or ``no_pid`` (its session's backend pid was never read, so nothing could
    reach it on the warehouse). WHY: a statement left running fills the warehouse's queue for every caller after it,
    so how many we leave, and how many we could not stop, is measured, not assumed.

    :param meter: the meter a driver was handed (``RedshiftDriver(meter=)``), the counter made on it; None for the
        drivers' shared meter, the counter made once
    :ptype meter: Any
    :return: OTel Counter (or None if OTel isn't installed)
    :rtype: Any
    """

    def _build(on: Any) -> Any:
        """
        creates this instrument on ``on``.

        :param on: the meter
        :ptype on: Any
        :return: the new OTel instrument
        :rtype: Any
        """
        return on.create_counter(
            name="datasource.driver.statement.cancelled_on_leave",
            description="statements cancelled on the warehouse because their caller left, by outcome",
        )

    if meter is not None:
        return _build(meter)
    result: Any = None
    if _OTEL_METRICS:
        key = ("redshift", "datasource.driver.statement.cancelled_on_leave")
        result = _instrument_cache.get(key, lambda: _build(_drivers_meter()))
    return result


def _get_cache_hit_counter() -> Any:
    """fetch-or-create the ``datasource.driver.cache.hit`` counter.

    bumped on every :meth:`RedshiftDriver._acquire_connection` that
    pops an existing connection from the cache.

    :return: OTel Counter (or None if OTel isn't installed)
    :rtype: Any
    """
    result: Any = None
    if _OTEL_METRICS:
        key = ("redshift", "datasource.driver.cache.hit")

        def _build() -> Any:
            """
            creates this instrument on the drivers' meter.

            :return: the new OTel instrument
            :rtype: Any
            """
            meter = _drivers_meter()
            instrument = meter.create_counter(
                name="datasource.driver.cache.hit",
                description="datasource driver connection-cache hit count",
            )
            return instrument

        result = _instrument_cache.get(key, _build)
    return result


def _get_cache_miss_counter() -> Any:
    """fetch-or-create the ``datasource.driver.cache.miss`` counter.

    bumped on every :meth:`RedshiftDriver._acquire_connection` that
    opens a fresh connection (cache empty).

    :return: OTel Counter (or None if OTel isn't installed)
    :rtype: Any
    """
    result: Any = None
    if _OTEL_METRICS:
        key = ("redshift", "datasource.driver.cache.miss")

        def _build() -> Any:
            """
            creates this instrument on the drivers' meter.

            :return: the new OTel instrument
            :rtype: Any
            """
            meter = _drivers_meter()
            instrument = meter.create_counter(
                name="datasource.driver.cache.miss",
                description="datasource driver connection-cache miss count",
            )
            return instrument

        result = _instrument_cache.get(key, _build)
    return result


def _get_executor_saturation_gauge() -> Any:
    """fetch-or-create the ``datasource.driver.executor.saturation`` gauge.

    emitted on each :meth:`RedshiftDriver._acquire_and_run` invocation
    as a running snapshot of bridge-executor worker pressure. when
    OTel isn't installed the gauge is None and the driver skips the
    emission with a single bool check.

    :return: OTel UpDownCounter / Gauge instrument, or None
    :rtype: Any
    """
    result: Any = None
    if _OTEL_METRICS:
        key = ("redshift", "datasource.driver.executor.saturation")

        def _build() -> Any:
            """
            creates this instrument on the drivers' meter.

            :return: the new OTel instrument
            :rtype: Any
            """
            meter = _drivers_meter()
            # use UpDownCounter rather than Gauge for portability --
            # OTel's sync Gauge API is comparatively new and the
            # UpDownCounter accepts an arbitrary delta which we
            # compute against the previously-reported value via a
            # running ``set``-style emission pattern (saturate
            # increases/decreases each emit).
            instrument = meter.create_up_down_counter(
                name="datasource.driver.executor.saturation",
                description="bridge-executor active-worker pressure snapshot",
            )
            return instrument

        result = _instrument_cache.get(key, _build)
    return result


def _get_connection_wait_histogram(meter: Any = None) -> Any:
    """fetch-or-create the ``datasource.driver.connection.wait`` histogram.

    one sample per statement that asked for one of the driver's own connections: the seconds it waited on the
    connection semaphore, with ``outcome`` ``acquired`` or ``expired`` (its deadline ran out first, nothing ran).

    :param meter: the meter a driver was handed (``RedshiftDriver(meter=)``), the histogram made on it; None for the
        drivers' shared meter, the histogram made once
    :ptype meter: Any
    :return: OTel Histogram (or None if OTel isn't installed)
    :rtype: Any
    """

    def _build(on: Any) -> Any:
        """
        creates this instrument on ``on``.

        :param on: the meter
        :ptype on: Any
        :return: the new OTel instrument
        :rtype: Any
        """
        return on.create_histogram(
            name="datasource.driver.connection.wait",
            description="seconds a statement waited for one of the driver's open connections",
            unit="s",
        )

    if meter is not None:
        return _build(meter)
    result: Any = None
    if _OTEL_METRICS:
        key = ("redshift", "datasource.driver.connection.wait")
        result = _instrument_cache.get(key, lambda: _build(_drivers_meter()))
    return result


# ---------------------------------------------------------------------------
# Pod-crash mitigation (DS-11-11)
# ---------------------------------------------------------------------------


#: a cipher name no OpenSSL build has, so selecting it always fails.
_NO_SUCH_CIPHER = "threetears-no-such-cipher"


def _clear_thread_tls_errors() -> None:
    """empty the calling thread's OpenSSL error queue.

    OpenSSL keeps one error queue per thread, shared by every TLS connection the thread
    touches, and reads it to classify the next TLS call that returns no data. a write to a
    dead TLS socket records its system error (``EPIPE`` / ``ECONNRESET``) there, and CPython
    (seen on 3.14 with OpenSSL 3.5) raises the ``OSError`` and leaves the record behind. from
    then on every TLS connection the thread serves reports that broken pipe in place of
    "nothing to read yet" -- on an event loop thread, every asyncpg / NATS / HTTPS connection
    in the process -- until something empties the queue.

    ``ssl`` exposes no call that empties it, so this makes one whose failure path does:
    selecting a cipher that does not exist, on a context made for the purpose and dropped.
    it touches no connection. that the refusal empties the queue is CPython's behaviour, not
    its promise; ``tests/unit/test_redshift_driver_tls_thread_state.py`` fails on an
    interpreter where a dead connection's close still poisons the thread.

    :return: nothing
    :rtype: None
    """
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).set_ciphers(_NO_SUCH_CIPHER)
    except ssl.SSLError:
        # NOSILENT: the refusal is the point -- raising it is what empties the queue.
        pass


def _close_connection_sync(conn: "RedshiftConnection") -> None:
    """close ``conn``, leaving the calling thread's TLS state as it found it (sync).

    THE one way this module closes a connection. ``redshift_connector.Connection.close``
    writes a Terminate message and swallows the socket error when the connection is already
    dead -- exactly the write that leaves the thread's OpenSSL error queue poisoned (see
    :func:`_clear_thread_tls_errors`). whichever thread ends up here -- a bridge worker, the
    default executor, the event loop running a cancel callback, the thread a finalizer
    happens to fire on -- is clean again before it runs anything else.

    :param conn: the connection to close
    :ptype conn: RedshiftConnection
    :return: nothing
    :rtype: None
    :raises Exception: whatever ``conn.close()`` raises (a second close raises
        ``InterfaceError``); the thread is cleaned first
    """
    try:
        conn.close()
    finally:
        _clear_thread_tls_errors()


#: the server-side cursor :meth:`RedshiftDriver.fetch_within` pages through; one per checkout's transaction, which
#: the release path's rollback closes
_WITHIN_CURSOR = "threetears_fetch_within"


def _leave_running() -> None:
    """the cancel callback of one page of :meth:`RedshiftDriver.fetch_within`: nothing, the page finishes.

    :return: nothing
    :rtype: None
    """


def set_query_group_sql(label: str) -> str:
    """the ``SET LOCAL query_group`` that labels one statement's transaction with one of the fixed labels.

    ``SET LOCAL`` ("valid for the current transaction", Redshift's SET) unwinds with the block
    ``redshift_connector`` opens for the statement, as the per-statement ``statement_timeout`` does, so a cached
    connection never carries one statement's label to the next. The label is inlined: Redshift takes no bind
    parameter in ``SET``, and only the fixed labels are admitted.

    :param label: one of the fixed labels (:data:`QUERY_GROUP_READ` and its siblings)
    :ptype label: str
    :return: the statement
    :rtype: str
    :raises ValueError: when ``label`` is not one of the fixed labels
    """
    if label not in _QUERY_GROUPS:
        raise ValueError(f"not one of the driver's fixed query_group labels: {sorted(_QUERY_GROUPS)}")
    return f"SET LOCAL query_group TO '{label}'"


def _label_sync(cursor: "RedshiftCursor", label: str) -> None:
    """label the statement about to run on ``cursor`` (sync): one ``SET LOCAL query_group`` on its transaction.

    :param cursor: the cursor the statement runs on
    :ptype cursor: RedshiftCursor
    :param label: one of the fixed labels
    :ptype label: str
    :return: nothing
    :rtype: None
    """
    cursor.execute(set_query_group_sql(label))


def _left_to_the_checkout() -> None:
    """the bridge's cancel callback for a statement run on a checkout: nothing; the checkout's cancel path acts.

    WHY not close the socket here: this callback runs first, and a socket closed before the server-side terminate
    leaves the terminate to find a session the warehouse may already be tearing down, so its failure could not be
    told from a real one (and the cancel path's own close then failed on the closed socket, counting every cancel
    as failed). The checkout's cancel path (:meth:`RedshiftDriver._abort_checkout`) terminates the session on the
    warehouse first and closes the socket after, each bounded; the worker thread blocked on the statement is freed
    by whichever ends it first.

    :return: nothing
    :rtype: None
    """


def _closer(conn: "RedshiftConnection") -> Callable[[], None]:
    """:func:`_close_connection_sync` bound to ``conn``, for a bridge call or a cancel callback.

    :param conn: the connection to close when called
    :ptype conn: RedshiftConnection
    :return: a zero-argument callable that closes ``conn``
    :rtype: Callable[[], None]
    """
    return functools.partial(_close_connection_sync, conn)


class _CachedConnections:
    """a driver's idle connections, oldest first: a small bounded tuple (``connection_cache_size``) replaced whole under
    the driver's cache lock, never changed in place (Pace, decision 45).

    A holder rather than the tuple itself so the GC-time finalize, which must not reference the driver, still sees
    whatever is cached when it runs.
    """

    __slots__ = ("held",)

    def __init__(self) -> None:
        self.held: tuple[RedshiftConnection, ...] = ()

    def __iter__(self) -> Iterator["RedshiftConnection"]:
        """the connections cached at the moment iteration starts.

        :return: an iterator over them
        :rtype: Iterator[RedshiftConnection]
        """
        return iter(self.held)


def _drain_cache_static(
    connections: Iterable["RedshiftConnection"],
) -> None:
    """module-level finalize callback; close any connections still alive at GC.

    invoked by :func:`weakref.finalize` registered in
    :class:`RedshiftDriver.__init__`. best-effort -- pod crashes
    bypass GC entirely (SIGKILL doesn't run finalizers), so this is
    NOT a guarantee against orphaned Redshift sessions; the cluster
    cleans them up on session timeout (~4h default).

    NOTE: this runs at GC time, possibly on the asyncio loop thread
    or a thread without an event loop; it MUST be sync and MUST NOT
    raise. each ``conn.close()`` is wrapped in a try/except for that
    reason.

    :param connections: the live cache iterable (the deque held by
        the driver instance, NOT a snapshot). passing the deque
        itself -- rather than ``list(self._cache)`` at init time --
        ensures the finalize sees whatever connections are cached at
        GC time. lazy-fill means the cache is empty at construction;
        capturing a snapshot then would drain nothing
    :ptype connections: Iterable[redshift_connector.Connection]
    """
    # snapshot iteration here is intentional: callers may mutate the
    # underlying deque while we iterate (e.g. a concurrent close()
    # racing with the finalize), and ``list(...)`` gives us a stable
    # view of "what was in the cache at the moment we started".
    for conn in list(connections):
        try:
            _close_connection_sync(conn)
        except Exception as exc:  # noqa: BLE001 -- defensive at finalize
            # finalize must not raise; log + continue so other cached
            # connections still get the close attempt.
            contain(exc, log=log, what=f"redshift finalize close failed: {exc}")


# ---------------------------------------------------------------------------
# RedshiftDriver
# ---------------------------------------------------------------------------


def _read_boolean_columns(cursor: Any, relation: str) -> frozenset[str]:
    """the boolean columns of ``relation``, read from ``SVV_COLUMNS`` on an open cursor.

    :param cursor: a cursor on a live connection
    :ptype cursor: Any
    :param relation: ``schema.table`` or ``table``, a TRUSTED identifier (bound here, not inlined)
    :ptype relation: str
    :return: the names of its boolean columns
    :rtype: frozenset[str]
    """
    # only unquoted identifiers reach here (the request's grammar), and Redshift folds those to
    # lower case: SVV_COLUMNS holds ``Reporting_Prod`` as ``reporting_prod``
    schema, _, table = relation.lower().rpartition(".")
    if schema:
        cursor.execute(_REDSHIFT_BOOLEAN_COLUMNS_SQL, (schema, table))
    else:
        cursor.execute(_REDSHIFT_UNQUALIFIED_BOOLEAN_COLUMNS_SQL, (table,))
    return frozenset(str(row[0]) for row in cursor.fetchall())


class RedshiftDriver(Driver):
    """concrete :class:`Driver` for Amazon Redshift via ``redshift_connector``.

    construct via :func:`threetears.datasources.drivers.create_driver`
    rather than directly -- the factory is the one dispatch on the
    config's type.

    threading model:

    every backend call routes through :attr:`_bridge` (a per-instance
    :class:`AsyncSyncBridge`). the driver does NOT touch
    :class:`concurrent.futures.ThreadPoolExecutor` directly. cache
    mutations are guarded by :attr:`_cache_lock` (an
    :class:`asyncio.Lock`); the cache assumes a single driver
    instance is consumed from a single asyncio event loop (drivers
    are not shared across loops in our deployment -- documented
    assumption per DS-11-15).

    cancellation:

    ``redshift_connector`` exposes NO cancel API. the driver uses
    :meth:`redshift_connector.Connection.close` (the pgwire
    ``TERMINATE`` message) as the cancellation primitive: closes the
    socket from a worker thread, lets the Redshift backend detect
    the disconnect and abort the WLM slot. the connection is
    automatically evicted from the cache because a closed connection
    is unusable.

    the wrapped close runs inside ``asyncio.wait_for(..., 5.0)`` so a
    hung close doesn't pin the cancellation path. failure increments
    :data:`datasource.driver.cancellation.failed` (the failure path
    is observable, never silent).

    :param config: per-driver connection config carrying host/port/
        database/username/password_ref + executor/cache/timeout sizing
    :ptype config: RedshiftConnectionConfig
    :param datasource_name: human-readable name of the datasource this
        driver serves. surfaces as the ``datasource_name`` attribute
        on every OTel metric emitted by :func:`observed`. defaults
        to ``"unknown"`` so callers without the name in scope can
        omit; Hub broker / tool-pod (shards 13/14) thread the name
        from :attr:`DatasourceConfig.name`
    :ptype datasource_name: str
    """

    def __init__(
        self,
        config: RedshiftConnectionConfig,
        *,
        datasource_name: str = "unknown",
        connect_guard: ConnectGuard | None = None,
        cancel_timeout_seconds: float = _CANCEL_TIMEOUT_SECONDS,
        on_page: Callable[[int], None] | None = None,
        connection_wait_notice_seconds: float = _CONNECTION_WAIT_NOTICE_SECONDS,
        meter: Any = None,
    ) -> None:
        """capture config; build bridge + cache; register finalize. no I/O.

        :param config: per-driver redshift config
        :ptype config: RedshiftConnectionConfig
        :param datasource_name: name of the datasource the driver
            serves; surfaces on every emitted OTel metric
        :ptype datasource_name: str
        :param connect_guard: asked before every fresh login and told of every
            refusal; ``None`` for an unguarded driver (an explicit probe)
        :ptype connect_guard: ConnectGuard | None
        :param cancel_timeout_seconds: how long the cancel path waits for its client-side close and
            its server-side terminate before it reports them as failed and moves on; neither is
            abandoned, only the wait ends. the production default is the module's cancel bound
        :ptype cancel_timeout_seconds: float
        :param on_page: told the rows each ``FETCH FORWARD`` page of a :meth:`fetch_within` read asks for, as it is
            sent (an operator's or a test's count of the pages a read costs); ``None`` tells no one
        :ptype on_page: Callable[[int], None] | None
        :param connection_wait_notice_seconds: how long a statement waits for one of the driver's connections before
            the wait is logged; the production default is the module's notice threshold
        :ptype connection_wait_notice_seconds: float
        :param meter: the OTel meter this driver's own instruments (``datasource.driver.statement.cancelled_on_leave``,
            ``datasource.driver.connection.wait``) are made on; None for the drivers' shared meter, as every other
        :ptype meter: Any
        :return: nothing
        :rtype: None
        """
        self._config = config
        self._on_page = on_page
        self._connection_wait_notice_seconds = connection_wait_notice_seconds
        self._meter = meter
        self._connect_guard = connect_guard
        self._cancel_timeout_seconds = cancel_timeout_seconds
        # bridge sized from config -- the enforcement test catches
        # inline literals. construction does NOT spawn workers; the
        # executor is started lazily on first submission.
        self._bridge = AsyncSyncBridge(
            max_workers=config.executor_max_workers,
            name=f"rs-{config.host}",
        )
        # connection cache: a tuple bounded by config.connection_cache_size, replaced whole under the cache lock.
        # lazy-fill -- no eager warmup. each enqueued connection has
        # already had ``SET statement_timeout`` applied (see
        # :meth:`_open_connection`).
        self._cache = _CachedConnections()
        self._cache_size = config.connection_cache_size
        # cache mutations are guarded inside this lock so concurrent
        # acquire/release on the same event loop don't race.
        self._cache_lock = asyncio.Lock()
        # bound simultaneously-open connections to connection_cache_size: every
        # connection-holding call (_acquire_and_run, fetch_iter) acquires this
        # BEFORE opening, so the (cache_size + 1)th concurrent caller waits here
        # rather than opening a connection past the warehouse user's CONNECTION
        # LIMIT. sized to the cache so total open never exceeds what the cache
        # retains -- the executor (executor_max_workers) bounds concurrent WORK,
        # this bounds concurrent open CONNECTIONS.
        self._connection_semaphore = asyncio.Semaphore(config.connection_cache_size)
        # statements waiting on the semaphore now: the "how many ahead" a wait's log line names. an int changed only
        # on the event loop, with no await between its read and its write
        self._connection_waiters = 0
        # per-connection server-side backend pid captured at open via
        # ``SELECT pg_backend_pid()``. on cancel the driver opens a
        # FRESH connection to issue ``pg_terminate_backend(<pid>)`` --
        # closing the CLIENT socket does NOT kill the SERVER-SIDE
        # query (a real abandoned query ran for 7.4h in production,
        # leaking a pool slot). keyed weakly so an evicted / GC'd
        # connection's pid goes with it, with no cleanup pass.
        self._backend_pids: FrozenWeakKeys[RedshiftConnection, int] = FrozenWeakKeys()
        # connections a cancel reached between two statements (fetch_within's pages): their session is idle, so the
        # cancel path leaves them to the release path's rollback and the cache instead of terminating them
        self._idle_at_cancel: FrozenWeakSet[RedshiftConnection] = FrozenWeakSet()
        # the two above are replaced whole under this lock: a pid is kept on a login's worker thread, and logins run
        # side by side; never held across an await
        self._held_lock = threading.Lock()
        self._closed = False
        # each fingerprinted relation's boolean columns, kept once a fingerprint has used them and
        # forgotten when one fails, so a relation rebuilt with a column turned boolean is read again
        # (one per relation fingerprinted: a few; replaced whole, on the event loop, never from the worker thread)
        self._boolean_columns: Mapping[str, frozenset[str]] = EMPTY
        # read by :func:`observed` as the ``datasource_name`` attribute
        # on every metric emission. matches the AsyncpgDriver contract.
        self._datasource_name = datasource_name
        # pod-crash mitigation per DS-11-11: register a finalize
        # callback that drains the cache at GC time. NOT a guarantee
        # against SIGKILL pod crashes; the cluster reaps orphaned
        # sessions on its session timeout (~4h default).
        #
        # pass the LIVE deque (not list(self._cache) at init time --
        # lazy-fill means the cache is empty here; a snapshot would
        # drain nothing). weakref.finalize holds a strong ref to the
        # deque, which is safe because the deque doesn't ref-cycle
        # back to the driver instance.
        self._finalize = weakref.finalize(
            self,
            _drain_cache_static,
            self._cache,
        )

    # -------------------------------------------------------------------
    # Connection lifecycle
    # -------------------------------------------------------------------

    def _login_sync(self) -> RedshiftConnection:
        """log in: open a ``redshift_connector.Connection`` with the datasource's credential (sync).

        THE ONE login routine, shared by the session this driver serves queries on
        and the connection the cancel path terminates a backend from, so the two
        cannot disagree on TLS or the connect timeout. every caller runs it under
        the connect guard.

        :return: the connection, with TCP keepalive applied and nothing else set
        :rtype: RedshiftConnection
        :raises DriverMissingCredentialError: before any network attempt, when no
            password resolves -- an empty one is a failed login Redshift counts
            toward locking the account
        :raises DriverAuthError: when the server refuses the login; carries its
            SQLSTATE and message
        :raises DriverConnectError: on any other connect failure; the wrapper
            carries host/port/database but NEVER the password
        """
        cfg = self._config
        password = required_password(cfg, datasource_name=self._datasource_name)
        try:
            conn = redshift_connector.connect(
                host=cfg.host,
                port=cfg.port,
                database=cfg.database,
                user=cfg.username,
                password=password.get_secret_value(),
                sslmode=cfg.sslmode,
                # bounds the login: every login with this credential waits its turn behind
                # the one in flight, so an unbounded hang would stall them all. redshift_connector
                # leaves it on the socket for the connection's life, so it is lifted below.
                timeout=cfg.connect_timeout_seconds,
                # redshift_connector.connect (2.1.7) accepts only the tcp_keepalive
                # BOOL. the granular idle / interval / count are applied post-connect
                # via setsockopt (see _apply_socket_keepalive) -- passing them as
                # connect kwargs raises TypeError, which this method used to swallow
                # into a bare "connection failed", masking a total datasource outage.
                tcp_keepalive=cfg.tcp_keepalive,
            )
        except Exception as exc:
            # break the cause chain (``from None``) so the original redshift_connector
            # exception -- which may embed sensitive connection detail in its message
            # or nested context -- cannot reach loggers / tracebacks. what survives is
            # read off it first: its TYPE, and when the server answered, its SQLSTATE
            # and message. a bare "connection failed" hid a total outage once (connect
            # rejecting a keepalive kwarg) and a locked production account again (every
            # retry another failed login, nothing saying the account was locked).
            raise connect_error_from(
                f"connection failed for {cfg.host}:{cfg.port}/{cfg.database}",
                exc,
                password=password,
            ) from None
        # Aggressive TCP keepalive so the OS detects a half-dead socket (a silently-
        # dropped Redshift connection while a worker blocks awaiting a query result)
        # in ~1 min and surfaces it as a socket error -- instead of the bridge worker
        # hanging forever in a native SSL read no client-side async / statement
        # timeout can cancel. Applied here (not as connect kwargs) because
        # redshift_connector's connect() has no granular keepalive parameters.
        _apply_socket_keepalive(conn, cfg)
        # lift the connect timeout: left on, it would fail every statement longer than the
        # login bound with a "connection time out". a socket this cannot reach would carry
        # that failure to a long build hours later, so the login fails now, naming it.
        sock = connection_socket(conn)
        if sock is None:
            with self._suppress_close():
                _close_connection_sync(conn)
            raise DriverConnectError(
                f"connected to {cfg.host}:{cfg.port}/{cfg.database} but redshift_connector exposes no socket "
                f"to lift the {cfg.connect_timeout_seconds}s login timeout from, so every statement longer "
                "than it would fail; the installed redshift_connector is not one this driver supports"
            )
        sock.settimeout(None)
        return conn

    def _open_connection_sync(self) -> RedshiftConnection:
        """open a fresh session for queries: log in, then configure it (sync).

        called from a worker thread via the bridge. issues
        ``SET statement_timeout`` once so the server-side cancel
        fires cleanly if a query overruns
        :attr:`RedshiftConnectionConfig.query_timeout_seconds`.

        :return: live connection with statement_timeout configured
        :rtype: RedshiftConnection
        :raises DriverMissingCredentialError: before any network attempt, when no
            password resolves
        :raises DriverAuthError: when the server refuses the login
        :raises DriverConnectError: on any other connect or setup failure; the
            wrapper carries host/port/database but NEVER the password
        """
        cfg = self._config
        conn = self._login_sync()
        # apply the server-side statement timeout once per connection.
        # Redshift expects milliseconds AND does not accept bind params
        # in ``SET`` statements (parser rejects ``SET x = $1`` with
        # ``syntax error``). format the int inline -- the value is
        # pydantic-validated as int at config-build time, NEVER from
        # user-controlled SQL, so this is not an injection vector.
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(build_set_statement_timeout_sql(cfg.query_timeout_seconds))
            finally:
                cursor.close()
            # commit so the SET survives the release path's ROLLBACK.
            # redshift_connector opens a transaction block for us --
            # ``Cursor.execute`` issues ``begin transaction`` whenever
            # the session is idle and autocommit is off (cursor.py
            # 251-254) -- and a session-level ``SET`` made inside a
            # block that later ROLLBACKs is DISCARDED. without this
            # commit the ceiling would silently vanish the first time a
            # completed SELECT closed its transaction on release.
            conn.commit()
        except Exception:
            # failure to apply timeout is non-fatal for connect but
            # we still wrap with from None so the original error
            # can't leak the password.
            with self._suppress_close():
                _close_connection_sync(conn)
            raise DriverConnectError(
                f"failed to set statement_timeout on {cfg.host}:{cfg.port}/{cfg.database}"
            ) from None
        # apply the configured ``search_path`` once per connection so
        # agents can write unqualified table references in SQL
        # (``SELECT * FROM report_geofacts_joined_data`` resolves
        # through the search_path instead of requiring
        # ``reporting_prod.report_geofacts_joined_data`` everywhere).
        # this must run AFTER statement_timeout so the timeout caps
        # the search_path SET itself. it is ALSO re-applied on every
        # cache-hit acquisition (see :meth:`_acquire_connection`) so a
        # reused session that lost the setting still resolves unqualified
        # names -- the alternative is intermittent "relation does not
        # exist" the moment a connection is recycled.
        try:
            self._apply_search_path_sync(conn)
        except Exception:
            # same failure shape as statement_timeout: wrap so the
            # original redshift_connector error (which can carry the
            # password in nested context) does not leak via the
            # exception cause chain. allowed_schemas is the
            # adversarial surface here -- a malformed identifier
            # would land in the server-side syntax error path; we
            # still don't want to surface it to the agent because
            # the wrapper's message is the only thing callers see.
            with self._suppress_close():
                _close_connection_sync(conn)
            raise DriverConnectError(f"failed to set search_path on {cfg.host}:{cfg.port}/{cfg.database}") from None
        # capture the server-side backend pid (best-effort) so the
        # cancel path can issue ``pg_terminate_backend(<pid>)`` from a
        # FRESH connection -- closing the client socket alone does NOT
        # kill the running Redshift query. a failure to read the pid is
        # NON-FATAL: the connection is still usable for queries, only
        # the server-side cancel degrades, so we log + continue rather
        # than close / raise.
        pid = self._read_backend_pid_sync(conn)
        if pid is not None:
            with self._held_lock:
                self._backend_pids = self._backend_pids.with_entry(conn, pid)
        return conn

    def _read_backend_pid_sync(self, conn: RedshiftConnection) -> int | None:
        """read ``pg_backend_pid()`` on ``conn`` best-effort (sync).

        called from a worker thread at open. the pid lets the cancel
        path terminate the SERVER-SIDE backend via a fresh connection.
        ANY failure is non-fatal -- the connection stays usable for
        queries; only the server-side cancel degrades -- so the failure
        is logged at WARNING and ``None`` is returned rather than
        raised.

        :param conn: live redshift connection to read the pid from
        :ptype conn: RedshiftConnection
        :return: backend pid, or None when the read fails / is empty
        :rtype: int | None
        """
        pid: int | None = None
        try:
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT pg_backend_pid()")
                row = cursor.fetchone()
            finally:
                cursor.close()
            if row is not None:
                pid = int(row[0])
        except Exception as exc:  # noqa: BLE001 -- best-effort pid read
            # non-fatal: the connection is still usable; only the
            # server-side cancel degrades. log + continue.
            contain(exc, log=log, what=f"redshift backend pid read failed: {exc}; server-side cancel will degrade")
            pid = None
        return pid

    def _apply_search_path_sync(self, conn: RedshiftConnection) -> None:
        """issue ``SET search_path`` on ``conn`` from the configured schemas (sync).

        no-op when ``allowed_schemas`` is empty (the build helper returns ``None``),
        so datasources that do not configure a search_path pay nothing. raises on a
        failed SET; callers decide whether to close + evict (cache-hit) or close +
        wrap (fresh open).

        :param conn: a live redshift connection
        :ptype conn: RedshiftConnection
        :return: nothing
        :rtype: None
        """
        search_path_sql = build_set_search_path_sql(self._config.allowed_schemas)
        if search_path_sql is not None:
            cursor = conn.cursor()
            try:
                cursor.execute(search_path_sql)
            finally:
                cursor.close()
            # same reason as the timeout SET at open: the statement ran
            # inside the transaction block redshift_connector opened for
            # it, and the release path's ROLLBACK would otherwise
            # discard the search_path along with the read snapshot.
            conn.commit()

    @staticmethod
    @contextlib.contextmanager
    def _suppress_close() -> Iterator[None]:
        """record-and-swallow a failure on a fallback-close path.

        used in places where a best-effort close is desirable but a
        failure must NOT propagate (finalize, cancel cleanup, double-
        close paths). a single helper centralizes the discipline so a
        future reviewer can see every suppression site at one grep --
        and so every one of them leaves a debug line, since a close
        that keeps failing is how a connection leak starts.

        :return: context-manager that logs and absorbs any exception
        :rtype: Iterator[None]
        """
        try:
            yield
        except Exception as exc:  # noqa: BLE001 -- best-effort close; failure must not propagate
            contain(
                exc,
                log=log,
                what="best-effort close failed (ignored)",
                extra={"error": str(exc), "error_type": type(exc).__name__},
            )

    async def _acquire_connection(self) -> RedshiftConnection:
        """pop a warm connection from the cache OR open a fresh one.

        cache-hit path: pop the leftmost (LIFO would be marginally
        better for thermal locality but the deque cycles fast enough
        that FIFO is fine). cache-miss path: open a new connection
        through the bridge (TLS+auth blocks for ~1-3s on Redshift).

        bumps :data:`datasource.driver.cache.hit` or ``.miss``
        accordingly. attribute carries ``datasource_name`` so per-
        datasource cache effectiveness is observable.

        :return: a connection ready for use
        :rtype: RedshiftConnection
        :raises RuntimeError: if the driver was previously closed
        :raises DriverCredentialPausedError: on a cache miss, when the connect
            guard holds this credential refused; no login is attempted
        :raises DriverConnectError: on auth/network failure
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        conn: RedshiftConnection | None = None
        async with self._cache_lock:
            held = self._cache.held
            if held:
                conn = held[0]
                self._cache.held = held[1:]
        if conn is not None:
            # re-apply search_path on the reused session: a recycled / reset
            # redshift connection can lose the SET issued at open, which surfaces
            # as intermittent "relation does not exist" on unqualified names. the
            # SET is cheap and a no-op when no search_path is configured. if it
            # fails the connection is unhealthy -- drop it and fall through to a
            # fresh open rather than hand back a broken connection.
            try:
                await self._bridge.to_thread_with_cancel(
                    lambda: self._apply_search_path_sync(conn),
                    cancel_cb=lambda: None,
                )
            except Exception as exc:
                contain(exc, log=log, what="redshift search_path setup failed; closing the connection")
                # off the loop, like every other close: it writes to a socket that is
                # most likely dead (an idle cached connection the network dropped).
                with self._suppress_close():
                    await self._bridge.to_thread_with_cancel(
                        _closer(conn),
                        cancel_cb=lambda: None,
                    )
                conn = None
        if conn is not None:
            hit_counter = _get_cache_hit_counter()
            if hit_counter is not None:
                hit_counter.add(1, attributes={"datasource_name": self._datasource_name})
            return conn
        # cache miss: open a fresh connection through the bridge so
        # the TLS+auth wait doesn't block the asyncio loop.
        miss_counter = _get_cache_miss_counter()
        if miss_counter is not None:
            miss_counter.add(1, attributes={"datasource_name": self._datasource_name})
        # the login runs under the connect guard, so a credential already
        # refused is not sent again and a new refusal pauses it for every
        # replica. it runs as its own task, shielded: a login cannot be
        # interrupted once its worker thread has started, so a caller cancelled
        # mid-login would otherwise abandon a connection the thread goes on to
        # open, with nothing left holding it to close. when that happens the
        # connection is closed as soon as the login finishes.
        opening: asyncio.Future[RedshiftConnection] = asyncio.ensure_future(
            guarded_connect(
                self._connect_guard,
                lambda: self._bridge.to_thread_with_cancel(
                    self._open_connection_sync,
                    cancel_cb=lambda: None,
                ),
            )
        )
        try:
            new_conn = await asyncio.shield(opening)
        except asyncio.CancelledError:
            opening.add_done_callback(self._close_abandoned_login)
            raise
        return new_conn

    def _close_abandoned_login(self, opening: asyncio.Future[RedshiftConnection]) -> None:
        """close the connection a login opened after its caller was cancelled.

        a failed login opened nothing; its error was the caller's to see, and the
        caller is gone, so it is read here only so asyncio does not report it
        as never retrieved.

        :param opening: the finished login
        :ptype opening: asyncio.Future[RedshiftConnection]
        :return: nothing
        :rtype: None
        """
        if opening.cancelled() or opening.exception() is not None:
            return
        spawn_background(
            self._evict_connection(opening.result()),
            name="redshift-close-abandoned-login",
            logger=log,
        )

    def _reset_session_sync(self, conn: RedshiftConnection, restore_timeout: bool) -> None:
        """close the open transaction and restore the timeout ceiling (sync).

        the ONE release-path reset both fixes share. two things happen,
        in this order and only this order:

        1. ``rollback`` -- ``redshift_connector`` runs without
           autocommit and ``Cursor.execute`` opens a transaction block
           for every statement (cursor.py 251-254), so a completed
           ``SELECT`` returns a connection holding an open snapshot and
           its locks. that is what makes a ``DROP`` or an ownership
           change block behind a *finished* query, and it is a
           prerequisite for reaping and stats sharing a warehouse, not
           a tidy-up. the lib no-ops the call when the session is
           already idle, so the hot path pays nothing.
        2. re-assert the datasource ceiling, but ONLY when this
           checkout lowered it. per-statement overrides use ``SET
           LOCAL``, which unwinds with the transaction and therefore
           cannot leak -- this second pass is defence for the case
           where the engine degrades ``SET LOCAL`` to session scope,
           which a unit test cannot rule out. the commit that follows
           makes the restored ceiling durable against the NEXT
           release-path rollback.

        the ordering matters: rollback first, because a session-level
        ``SET`` issued inside a transaction that later rolls back is
        discarded with it.

        :param conn: connection being released
        :ptype conn: RedshiftConnection
        :param restore_timeout: True when a per-statement override ran
            on this checkout
        :ptype restore_timeout: bool
        :return: nothing
        :rtype: None
        :raises Exception: any redshift_connector failure propagates to
            the async caller, which evicts the connection
        """
        conn.rollback()
        if restore_timeout:
            cursor = conn.cursor()
            try:
                cursor.execute(build_set_statement_timeout_sql(self._config.query_timeout_seconds))
            finally:
                cursor.close()
            conn.commit()

    async def _finish_checkout(self, checkout: _Checkout) -> None:
        """reset the session, then return the connection to the cache.

        ALWAYS called from a ``finally``. a reset skipped on the error
        path IS the leak, and a connection returned to the cache with
        an open snapshot IS the blocked ``DROP``, so both live here and
        every acquire site routes through this one method.

        a reset that itself fails poisons the connection: a session
        whose transaction state we could not establish must never be
        handed to the next caller.

        :param checkout: the checkout being finished
        :ptype checkout: _Checkout
        :return: nothing
        :rtype: None
        """
        if not checkout.poisoned:
            try:
                await self._bridge.to_thread_with_cancel(
                    functools.partial(self._reset_session_sync, checkout.conn, checkout.timeout_overridden),
                    cancel_cb=lambda: None,
                )
            except Exception as exc:  # noqa: BLE001 -- release path must not raise over the caller's result
                contain(
                    exc,
                    log=log,
                    what=f"redshift release-path rollback / timeout reset failed: {exc}; evicting connection",
                )
                checkout.poisoned = True
        if checkout.poisoned:
            await self._evict_connection(checkout.conn)
        else:
            await self._release_connection(checkout.conn)

    async def _cancel_checkout(self, checkout: _Checkout) -> None:
        """abort the in-flight statement and poison the checkout, unless the cancel found the session idle.

        A cancel :meth:`fetch_within` let finish its page reaches here with the session between statements: nothing
        runs, so nothing is terminated and the release path caches the connection. Every other cancel aborts
        (:meth:`_abort_checkout`).

        the cancel path for every acquire site. terminates the
        SERVER-SIDE backend first -- closing the client socket does NOT
        kill a running Redshift query (one leaked a pool slot for 7.4h
        in production) -- then closes the client socket. both are
        best-effort and neither raises; the failure is counted so it is
        observable rather than silent.

        killing the session is also what rolls back an in-flight
        transaction: Redshift discards the block when the backend dies,
        so a cancellation mid-transaction cannot leave a half-applied
        promote behind.

        :param checkout: the checkout whose statement is being cancelled
        :ptype checkout: _Checkout
        :return: nothing
        :rtype: None
        """
        with self._held_lock:
            idle = checkout.conn in self._idle_at_cancel
            if idle:
                # between statements (fetch_within finished its page first): nothing runs to abort, and the release
                # path's rollback closes the transaction and its cursor before the connection is cached
                self._idle_at_cancel = self._idle_at_cancel.without_item(checkout.conn)
        if not idle:
            await self._abort_checkout(checkout)

    async def _abort_checkout(self, checkout: _Checkout) -> None:
        """terminate the checkout's backend, close its socket, and poison it: a cancel that reached a running statement.

        The caller left a statement that was sent: the terminate goes first, while the session is still the
        one the statement runs in, then the socket is closed; each is bounded by the cancel bound. Every such
        statement is one count of ``datasource.driver.statement.cancelled_on_leave`` by outcome, and one the
        warehouse may still be running (no pid, or a terminate that failed) is a WARNING naming its pid, which is
        ``session_id`` in ``sys_query_history``, so an operator can find it. The connection is poisoned first, so it
        never goes back to the cache with the statement on it.

        :param checkout: the checkout whose statement is being cancelled
        :ptype checkout: _Checkout
        :return: nothing
        :rtype: None
        """
        checkout.poisoned = True
        cancel_fired = _get_cancellation_fired_counter()
        cancel_failed = _get_cancellation_failed_counter()
        left = _get_cancelled_on_leave_counter(self._meter)
        pid = self._backend_pids.get(checkout.conn)
        if pid is None:
            outcome = "no_pid"
            log.warning(
                "a statement whose caller left could not be cancelled on the warehouse: its session's backend pid "
                "was never read; it runs on until its statement_timeout",
                extra={"extra_data": {"datasource_name": self._datasource_name}},
            )
        else:
            outcome = "terminated" if await self._terminate_backend(pid) else "terminate_failed"
        if left is not None:
            left.add(
                1, attributes={"driver_type": "redshift", "datasource_name": self._datasource_name, "outcome": outcome}
            )
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_close_connection_sync, checkout.conn),
                timeout=self._cancel_timeout_seconds,
            )
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
            contain(exc, log=log, what=f"redshift cancel (conn.close) failed: {exc}; evicting connection")
            if cancel_failed is not None:
                cancel_failed.add(1, attributes={"driver_type": "redshift"})
        else:
            if cancel_fired is not None:
                cancel_fired.add(1, attributes={"driver_type": "redshift"})

    async def _release_connection(self, conn: RedshiftConnection) -> None:
        """return a connection to the cache; close it if cache is full.

        the deque's ``maxlen`` guarantees no unbounded growth -- an
        ``append`` on a full deque drops the leftmost element. we
        explicitly close the dropped element so the connection
        doesn't leak.

        :param conn: connection to release
        :ptype conn: RedshiftConnection
        :return: nothing
        :rtype: None
        """
        if self._closed:
            # driver is shutting down; just close the connection.
            await self._bridge.to_thread_with_cancel(
                _closer(conn),
                cancel_cb=lambda: None,
            )
            return
        evicted: RedshiftConnection | None = None
        async with self._cache_lock:
            held = self._cache.held
            if len(held) >= self._cache_size:
                # the cache is full: drop the oldest explicitly so we can close it cleanly.
                evicted = held[0]
                held = held[1:]
            self._cache.held = (*held, conn)
        if evicted is not None:
            with self._suppress_close():
                await self._bridge.to_thread_with_cancel(
                    _closer(evicted),
                    cancel_cb=lambda: None,
                )

    async def _evict_connection(self, conn: RedshiftConnection) -> None:
        """explicitly drop a connection from the cache + close it.

        called from the cancellation path -- a closed connection
        cannot be returned to the cache. also called when the cancel
        callback's ``wait_for(..., 5.0)`` itself fails so the
        connection is treated as poisoned regardless of which side
        of the close timed out.

        :param conn: connection to evict + close
        :ptype conn: RedshiftConnection
        :return: nothing
        :rtype: None
        """
        async with self._cache_lock:
            # remove if present; the connection may already be out of
            # the cache if it's currently checked out for a query.
            held = self._cache.held
            if conn in held:
                at = held.index(conn)
                self._cache.held = held[:at] + held[at + 1 :]
        with self._suppress_close():
            await self._bridge.to_thread_with_cancel(
                _closer(conn),
                cancel_cb=lambda: None,
            )

    def _terminate_on_sync(self, conn: RedshiftConnection, pid: int) -> None:
        """``pg_terminate_backend(<pid>)`` on a fresh connection, then close it (sync).

        closing the CLIENT socket of the running connection does NOT kill the
        SERVER-SIDE Redshift query; a fresh connection issuing
        ``pg_terminate_backend`` does (our DB user is not a superuser, so
        ``CANCEL`` does not work but ``pg_terminate_backend`` does). the connection
        is closed in a ``finally`` whether the terminate succeeded or not.

        :param conn: the fresh connection the cancel path logged in with
        :ptype conn: RedshiftConnection
        :param pid: server-side backend pid to terminate; captured from
            the server at open via ``pg_backend_pid()``, never user SQL
        :ptype pid: int
        :return: nothing
        :rtype: None
        :raises Exception: any redshift_connector failure propagates to the async
            wrapper, which logs and swallows it (best-effort)
        """
        try:
            cursor = conn.cursor()
            try:
                # pid is an int captured from the SERVER at open
                # (``pg_backend_pid()``), never user-controlled SQL --
                # same justification as the inline statement_timeout
                # format. Redshift also rejects bind params in this
                # admin function call, so the int is formatted inline.
                cursor.execute("SELECT pg_terminate_backend(%d)" % pid)
            finally:
                cursor.close()
        finally:
            with self._suppress_close():
                _close_connection_sync(conn)

    async def _terminate_backend_unit(self, pid: int) -> None:
        """log in under the guard, then terminate and close -- the whole cancel, as one task.

        the login alone holds the credential's login slot: the guard serializes
        LOGINS, and holding it through the terminate statement would stall every
        other login with the credential for as long as that statement ran. the
        caller runs this as its own shielded task, so a timeout on the caller's
        wait never lands between the login and the close.

        :param pid: server-side backend pid to terminate
        :ptype pid: int
        :return: nothing
        :rtype: None
        :raises DriverCredentialPausedError: when the guard holds the credential refused
        :raises DriverMissingCredentialError: when no password resolves; nothing is sent
        :raises DriverAuthError: when the server refuses the login; the guard recorded it
        :raises DriverConnectError: on any other login failure
        :raises Exception: any ``redshift_connector`` failure of the terminate
            statement itself propagates; the connection is closed first
        """
        conn = await guarded_connect(self._connect_guard, lambda: to_thread(self._login_sync))
        await to_thread(functools.partial(self._terminate_on_sync, conn, pid))

    async def _terminate_backend(self, pid: int) -> bool:
        """terminate the server-side backend ``pid`` best-effort via a fresh connection.

        the fresh connection is a login with the stored credential, so it goes
        through the connect guard like every other: a credential already refused is
        not sent again (each refusal counts toward the warehouse's lock), and a new
        refusal pauses it. when the guard refuses the login the terminate is skipped
        and says so -- the server-side query then runs on until its
        ``statement_timeout``.

        runs as one shielded task under ``asyncio.wait_for``, so a hung connect /
        terminate cannot pin the cancellation path and a timeout never strands the
        connection the login opened. NEVER raises: a TimeoutError /
        Exception is logged at WARNING (and the ``cancellation.failed`` counter is
        bumped) so the failure is observable, never silent -- the client-socket close
        + evict path still runs regardless.

        :param pid: server-side backend pid to terminate
        :ptype pid: int
        :return: True when the terminate ran within the cancel bound; False when it failed, was skipped, or is
            still going on in the background (the statement may run on until its ``statement_timeout``)
        :rtype: bool
        """
        cancel_failed = _get_cancellation_failed_counter()
        terminated = False
        # its own task, shielded from the timeout: the timeout ends the WAIT, not the
        # terminate. the unit keeps this credential's login slot until its LOGIN resolves
        # (not through the terminate statement) and records a refusal if there is one --
        # a timeout that tore it down would free the slot under a login still in flight,
        # lose that refusal, and strand the connection between the login and the close.
        unit: asyncio.Future[None] = asyncio.ensure_future(self._terminate_backend_unit(pid))
        try:
            await asyncio.wait_for(asyncio.shield(unit), timeout=self._cancel_timeout_seconds)
        except asyncio.CancelledError:
            unit.add_done_callback(_report_late_terminate)
            raise
        except TimeoutError:
            unit.add_done_callback(_report_late_terminate)
            log.warning(
                "redshift server-side terminate (pg_terminate_backend) did not finish within %ss for pid=%s; "
                "it goes on in the background",
                self._cancel_timeout_seconds,
                pid,
            )
            if cancel_failed is not None:
                cancel_failed.add(1, attributes={"driver_type": "redshift"})
        except DriverCredentialPausedError:
            log.warning(
                "redshift server-side terminate skipped for pid=%s: the datasource's credential is paused, so no "
                "login was attempted; the query runs on until its statement_timeout",
                pid,
                extra={"extra_data": {"datasource_name": self._datasource_name}},
            )
            if cancel_failed is not None:
                cancel_failed.add(1, attributes={"driver_type": "redshift"})
        except Exception as exc:  # noqa: BLE001 -- best-effort terminate
            contain(
                exc, log=log, what=f"redshift server-side terminate (pg_terminate_backend) failed for pid={pid}: {exc}"
            )
            if cancel_failed is not None:
                cancel_failed.add(1, attributes={"driver_type": "redshift"})
        else:
            terminated = True
            log.info("terminated server-side backend pid=%s", pid)
        return terminated

    async def _wait_for_connection(self, bound_seconds: float) -> float:
        """take one permit of the open-connection semaphore within ``bound_seconds``; how long the wait took.

        WHY a bound: the semaphore is sized to ``connection_cache_size``, so the (cache_size + 1)th statement waits
        here, before its warehouse ``statement_timeout`` has started, and it used to wait with no bound and no log
        line -- unseen, while the caller's own deadline ran out. Now the wait counts against the
        statement's deadline: past it, the statement is refused :class:`DriverConnectionWaitError` (nothing ran, so
        the host answers ``DATASOURCE_BUSY`` and the caller may ask again). A wait past
        ``connection_wait_notice_seconds`` (:data:`_CONNECTION_WAIT_NOTICE_SECONDS` by default) is logged while it waits and when it ends, with how many were ahead,
        and every wait is one sample of ``datasource.driver.connection.wait``.

        :param bound_seconds: the most it may wait: the statement's deadline
        :ptype bound_seconds: float
        :return: the seconds it waited
        :rtype: float
        :raises DriverConnectionWaitError: when no permit came free within ``bound_seconds``
        """
        semaphore = self._connection_semaphore
        histogram = _get_connection_wait_histogram(self._meter)
        notice_seconds = self._connection_wait_notice_seconds
        attributes = {"driver_type": "redshift", "datasource_name": self._datasource_name}
        if not semaphore.locked():
            # a free connection: no wait, and none to name
            await semaphore.acquire()
            if histogram is not None:
                histogram.record(0.0, attributes={**attributes, "outcome": "acquired"})
            return 0.0
        ahead = self._connection_waiters
        self._connection_waiters += 1
        started = time.monotonic()
        noticed = False
        try:
            try:
                async with asyncio.timeout(min(bound_seconds, notice_seconds)):
                    await semaphore.acquire()
            except TimeoutError:
                if bound_seconds <= notice_seconds:
                    raise
                noticed = True
                log.warning(
                    "a statement is waiting for one of this driver's warehouse connections",
                    extra={
                        "extra_data": {
                            "datasource_name": self._datasource_name,
                            "waited_seconds": round(time.monotonic() - started, 3),
                            "ahead": ahead,
                            "connections": self._config.connection_cache_size,
                            "bound_seconds": bound_seconds,
                        }
                    },
                )
                async with asyncio.timeout(max(0.0, bound_seconds - (time.monotonic() - started))):
                    await semaphore.acquire()
        except TimeoutError:
            waited = time.monotonic() - started
            if histogram is not None:
                histogram.record(waited, attributes={**attributes, "outcome": "expired"})
            log.warning(
                "a statement waited out its deadline for one of this driver's warehouse connections; nothing ran",
                extra={
                    "extra_data": {
                        "datasource_name": self._datasource_name,
                        "waited_seconds": round(waited, 3),
                        "ahead": ahead,
                        "connections": self._config.connection_cache_size,
                        "bound_seconds": bound_seconds,
                    }
                },
            )
            raise DriverConnectionWaitError(
                f"no connection came free on the driver's connection semaphore within the statement's "
                f"{bound_seconds:g} s deadline: all {self._config.connection_cache_size} of this worker's connections "
                f"to {self._datasource_name} were held, {ahead} statement(s) waiting ahead; nothing ran"
            ) from None
        finally:
            self._connection_waiters -= 1
        waited = time.monotonic() - started
        if histogram is not None:
            histogram.record(waited, attributes={**attributes, "outcome": "acquired"})
        if noticed or waited >= notice_seconds:
            log.warning(
                "a statement waited for one of this driver's warehouse connections",
                extra={
                    "extra_data": {
                        "datasource_name": self._datasource_name,
                        "waited_seconds": round(waited, 3),
                        "ahead": ahead,
                        "connections": self._config.connection_cache_size,
                    }
                },
            )
        return waited

    async def _acquire_and_run(
        self,
        op: Callable[["RedshiftConnection", _StatementDeadline | None], Awaitable[Any]],
        *,
        timeout_seconds: int | None = None,
    ) -> Any:
        """acquire the open-connection semaphore within the statement's deadline, then run ``op`` holding one
        connection.

        the semaphore is sized to ``connection_cache_size``, so at most that many
        connections are open at once across concurrent callers: the
        (cache_size + 1)th concurrent caller WAITS here instead of opening a
        connection past the warehouse user's CONNECTION LIMIT. the cache amortizes
        the TLS+auth handshake; the semaphore bounds the count. the held span is
        exactly "this call holds a connection" -- acquired before the open in
        :meth:`_run_with_connection`, released after that method returns the
        connection to the cache.

        the wait is part of the statement's deadline (:meth:`_wait_for_connection`): ``op`` is handed the deadline
        itself (:class:`_StatementDeadline`), started when the caller asked, and its ``SET LOCAL`` reads what is left
        when it is sent, so the wait, the login, the setup and the statement together stay within what the caller
        asked. with no ``timeout_seconds`` the wait is bounded by the connection ceiling
        (``query_timeout_seconds``) and the statement runs under that ceiling as before.

        :param op: callable taking the acquired connection and the statement's deadline (None when the caller asked
            none), returning the awaitable
        :ptype op: Callable[["RedshiftConnection", _StatementDeadline | None], Awaitable[Any]]
        :param timeout_seconds: the statement's deadline, issued by ``op`` as a per-statement
            ``SET LOCAL statement_timeout``, so the release path re-asserts the datasource ceiling
        :ptype timeout_seconds: int | None
        :return: whatever ``op(conn, timeout)`` resolved to
        :rtype: Any
        :raises RuntimeError: if the driver was previously closed
        :raises DriverConnectionWaitError: when no connection came free within the deadline (nothing ran)
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        bound = self._config.query_timeout_seconds if timeout_seconds is None else timeout_seconds
        # the deadline starts now, when the caller asked: the wait, the login and the setup all count against it, and
        # the statement's SET LOCAL reads what is left when it is sent (never less than a second)
        deadline = None if timeout_seconds is None else _StatementDeadline(at=time.monotonic() + timeout_seconds)
        await self._wait_for_connection(bound)
        try:
            result = await self._run_with_connection(
                lambda conn: op(conn, deadline), timeout_overridden=timeout_seconds is not None
            )
        finally:
            self._connection_semaphore.release()
        return result

    async def _run_with_connection(
        self,
        op: Callable[["RedshiftConnection"], Awaitable[Any]],
        *,
        timeout_overridden: bool = False,
    ) -> Any:
        """acquire a connection + route through :meth:`_with_cancellation`.

        canonical wrapper every single-statement method uses. wires
        :meth:`_cancel_checkout` as the cancel callback so an outer
        ``asyncio.CancelledError`` terminates the server-side backend,
        closes the socket, and bumps the ``cancellation.fired`` (or
        ``.failed``) counter so the observability is honest.

        the ``finally`` routes through :meth:`_finish_checkout`, which
        closes the session's transaction and restores the timeout
        ceiling before the connection goes anywhere near the cache.
        that placement is load-bearing on both counts: a reset skipped
        on the error path is the timeout leak, and a connection cached
        mid-snapshot is the ``DROP`` that blocks behind a finished
        ``SELECT``. this method used to roll back only on the error
        path, which is exactly the read-path hole -- the success path
        now closes its transaction too.

        also emits one ``datasource.driver.executor.saturation``
        sample per invocation so the bridge-executor pressure is
        observable. snapshot is best-effort -- we cannot interrogate
        the executor's idle/busy split precisely, so the metric
        reports a +1 / -1 delta around the call window.

        :param op: callable that takes the acquired
            :class:`redshift_connector.Connection` and returns the
            awaitable to run (typically a wrapper that runs the sync
            cursor methods through the bridge)
        :ptype op: Callable[["RedshiftConnection"], Awaitable[Any]]
        :param timeout_overridden: True when ``op`` issues a
            per-statement ``SET LOCAL statement_timeout``
        :ptype timeout_overridden: bool
        :return: whatever ``op(conn)`` resolved to
        :rtype: Any
        :raises asyncio.CancelledError: propagated after best-effort
            backend cancellation via :meth:`Connection.close`
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        conn = await self._acquire_connection()
        checkout = _Checkout(conn=conn, timeout_overridden=timeout_overridden)
        # saturate-gauge +1: the next worker is now busy from the
        # asyncio side. -1 happens in the finally below.
        saturation = _get_executor_saturation_gauge()
        if saturation is not None:
            saturation.add(1, attributes={"datasource_name": self._datasource_name})
        try:
            result = await self._with_cancellation(
                lambda: op(conn),
                cancel_callback=lambda: self._cancel_checkout(checkout),
            )
        finally:
            if saturation is not None:
                saturation.add(-1, attributes={"datasource_name": self._datasource_name})
            await self._finish_checkout(checkout)
        return result

    # -------------------------------------------------------------------
    # Driver ABC: query surface
    # -------------------------------------------------------------------

    def _apply_statement_timeout_sync(
        self,
        cursor: RedshiftCursor,
        timeout_seconds: int | _StatementDeadline | None,
    ) -> None:
        """issue the transaction-local per-statement timeout, when one was asked for.

        ``SET LOCAL`` scopes the value to the transaction block
        ``redshift_connector`` opened for this statement (its
        ``Cursor.execute`` issues ``begin transaction`` whenever the
        session is idle and autocommit is off), so it unwinds on the
        commit or rollback that ends the block. that is what makes the
        leak structurally impossible instead of merely unlikely: a
        bare ``SET`` would persist on the cached connection and hand a
        bounded aggregate's 120s to whatever build borrowed it next.

        a deadline is read here, as the ``SET LOCAL`` is sent: see :class:`_StatementDeadline`.

        :param cursor: live cursor the caller's statement will run on
        :ptype cursor: RedshiftCursor
        :param timeout_seconds: per-statement override (seconds, or the caller's deadline), or None
        :ptype timeout_seconds: int | _StatementDeadline | None
        :return: nothing
        :rtype: None
        :raises ValueError: if the override is not a positive int
        """
        if isinstance(timeout_seconds, _StatementDeadline):
            timeout_seconds = timeout_seconds.seconds_left()
        if timeout_seconds is not None:
            cursor.execute(build_set_local_statement_timeout_sql(timeout_seconds))

    def _fetch_sync(
        self,
        conn: RedshiftConnection,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | _StatementDeadline | None,
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        """run one SELECT on ``conn`` and materialize its rows (sync), at most ``max_rows`` of them.

        shared by :meth:`fetch` and the transaction handle so both
        apply the per-statement timeout the same way.

        :param conn: connection to run on
        :ptype conn: RedshiftConnection
        :param sql: already-translated SQL text
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | _StatementDeadline | None
        :param max_rows: the most rows to take off the cursor; every row when None
        :ptype max_rows: int | None
        :return: list of column-name -> value dicts in row order
        :rtype: list[dict[str, Any]]
        """
        cursor = conn.cursor()
        try:
            _label_sync(cursor, QUERY_GROUP_READ)
            self._apply_statement_timeout_sync(cursor, timeout_seconds)
            # redshift_connector accepts a tuple OR None for the
            # parameters argument; pass None when there are no
            # params so the lib's "no params" path runs.
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            rows = cursor.fetchall() if max_rows is None else cursor.fetchmany(max_rows)
            cols = [c[0] for c in cursor.description]
            result = [dict(zip(cols, row)) for row in rows]
        finally:
            cursor.close()
        return result

    def _fetch_arrow_sync(
        self,
        conn: RedshiftConnection,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | _StatementDeadline | None,
        max_rows: int,
        schema: Any,
    ) -> Any:
        """:meth:`_fetch_sync` as Arrow (sync): at most ``max_rows`` rows off the cursor, made a table typed by
        ``schema`` here, on the bridge's thread, a column at a time (:func:`~threetears.datasources.reply_arrow.rows_table`),
        never a dict a row.

        :param conn: connection to run on
        :ptype conn: RedshiftConnection
        :param sql: already-translated SQL text
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | _StatementDeadline | None
        :param max_rows: the most rows to take off the cursor
        :ptype max_rows: int
        :param schema: each column asked for and its Arrow type
        :ptype schema: pyarrow.Schema
        :return: the rows
        :rtype: pyarrow.Table
        """
        cursor = conn.cursor()
        try:
            _label_sync(cursor, QUERY_GROUP_READ)
            self._apply_statement_timeout_sync(cursor, timeout_seconds)
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            rows = cursor.fetchmany(max_rows)
            names = [c[0] for c in cursor.description]
        finally:
            cursor.close()
        return rows_table(names, rows, schema)

    def _statement_columns_sync(
        self,
        conn: RedshiftConnection,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | _StatementDeadline | None,
    ) -> tuple[StatementColumn, ...]:
        """run one statement on ``conn`` and answer its result's columns (sync), taking no row off the cursor.

        :param conn: connection to run on
        :ptype conn: RedshiftConnection
        :param sql: already-translated SQL text
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | _StatementDeadline | None
        :return: the columns, in the statement's order
        :rtype: tuple[StatementColumn, ...]
        """
        cursor = conn.cursor()
        try:
            _label_sync(cursor, QUERY_GROUP_READ)
            self._apply_statement_timeout_sync(cursor, timeout_seconds)
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            columns = redshift_statement_columns(cursor.description or (), result_type_modifiers(cursor))
        finally:
            cursor.close()
        return columns

    def _declare_within_sync(
        self,
        conn: RedshiftConnection,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | _StatementDeadline | None,
    ) -> RedshiftCursor:
        """declare :meth:`fetch_within`'s cursor over ``sql`` on ``conn`` (sync): the statement runs here.

        :param conn: connection to run on
        :ptype conn: RedshiftConnection
        :param sql: already-translated SELECT
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | _StatementDeadline | None
        :return: the cursor the pages are fetched on
        :rtype: RedshiftCursor
        """
        cursor = conn.cursor()
        _label_sync(cursor, QUERY_GROUP_READ)
        self._apply_statement_timeout_sync(cursor, timeout_seconds)
        declare = f"DECLARE {_WITHIN_CURSOR} CURSOR FOR {sql}"
        if params:
            cursor.execute(declare, params)
        else:
            cursor.execute(declare)
        return cursor

    def _execute_sync(
        self,
        conn: RedshiftConnection,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | _StatementDeadline | None,
        *,
        commit: bool,
    ) -> int | None:
        """run one DML / DDL statement on ``conn`` (sync), answering the rows it wrote.

        The rows are the warehouse's own record of the statement: the cursor's ``rowcount`` where the driver reports
        one, else, for a statement that writes rows and that the driver reports ``-1`` for (``CREATE TABLE AS``),
        Redshift's ``stl_insert`` log of this session's last query, read on the same session before anything else
        runs on it.

        shared by :meth:`execute` and the transaction handle. the
        transaction handle passes ``commit=False`` -- committing per
        statement is precisely what makes a multi-statement promote
        inexpressible.

        :param conn: connection to run on
        :ptype conn: RedshiftConnection
        :param sql: already-translated SQL text
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | _StatementDeadline | None
        :param commit: whether to commit after the statement
        :ptype commit: bool
        :return: the rows the statement wrote, or ``None`` when neither record names any
        :rtype: int | None
        """
        cursor = conn.cursor()
        try:
            _label_sync(cursor, QUERY_GROUP_HOUSEKEEPING)
            self._apply_statement_timeout_sync(cursor, timeout_seconds)
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            count = cursor.rowcount
            rows: int | None = count if isinstance(count, int) and count >= 0 else None
            # only a statement the driver cannot count (rowcount -1: a CREATE TABLE AS) asks stl_insert, on this
            # same cursor's session before anything else runs on it; every other statement sends nothing more
            if isinstance(count, int) and count == -1 and writes_rows(sql):
                cursor.execute(LAST_QUERY_INSERTED_SQL)
                logged = cursor.fetchone()
                rows = int(logged[0]) if logged is not None and logged[0] is not None else None
            if commit:
                # DDL/DML doesn't always autocommit in DB-API; commit
                # explicitly so callers see the change.
                conn.commit()
        finally:
            cursor.close()
        return rows

    @traced
    @observed(driver_type="redshift")
    async def fetch(self, sql: str, *params: Any, timeout_seconds: int | None = None) -> list[dict[str, Any]]:
        """run a SELECT statement; materialize all rows in memory.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param timeout_seconds: per-statement timeout override in
            seconds, applied as ``SET LOCAL statement_timeout`` so it
            cannot leak to the next borrower of this cached connection.
            None leaves ``query_timeout_seconds`` -- the connection
            CEILING -- in force
        :ptype timeout_seconds: int | None
        :return: list of column-name -> value dicts in row order
        :rtype: list[dict[str, Any]]
        :raises asyncio.CancelledError: propagated after backend cancel
        :raises RuntimeError: if the driver was previously closed
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        :raises DriverConnectError: if connection acquisition fails
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        # validate BEFORE a connection is taken out of the cache: a bad
        # override is a caller bug, not a reason to burn a checkout.
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "pyformat")

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                functools.partial(self._fetch_sync, conn, translated, params, left),
                cancel_cb=_left_to_the_checkout,
            )

        result: list[dict[str, Any]] = await self._acquire_and_run(
            _op,
            timeout_seconds=timeout_seconds,
        )
        return result

    @traced
    @observed(driver_type="redshift")
    async def statement_columns(
        self, sql: str, *params: Any, timeout_seconds: int | None = None
    ) -> tuple[StatementColumn, ...]:
        """a statement's columns, from the description the warehouse sends with its result: each column's name, its
        type as the catalogue names it, and a ``numeric``'s precision and scale or a character type's length.

        For a relation's columns, send a statement of no rows (``SELECT * FROM <relation> WHERE 1 = 0``): the result's
        description is the relation's columns in their order, and no catalogue is read
        (:mod:`~threetears.datasources.drivers.statement_columns` says why). ``redshift_connector`` receives a
        statement's whole result inside ``execute``, so a statement that returns rows sends them all and this drops
        them: the caller bounds the statement, never this.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param timeout_seconds: per-statement timeout override, as :meth:`fetch` takes it
        :ptype timeout_seconds: int | None
        :return: the columns, in the statement's order
        :rtype: tuple[StatementColumn, ...]
        :raises RuntimeError: if the driver was previously closed
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "pyformat")

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                functools.partial(self._statement_columns_sync, conn, translated, params, left),
                cancel_cb=_left_to_the_checkout,
            )

        result: tuple[StatementColumn, ...] = await self._acquire_and_run(_op, timeout_seconds=timeout_seconds)
        return result

    @property
    def concurrent_queries(self) -> int:
        """the driver's own cap on open connections (``connection_cache_size``).

        :return: the cap
        :rtype: int
        """
        return self._config.connection_cache_size

    @traced
    @observed(driver_type="redshift")
    async def fetch_at_most(
        self, sql: str, *params: Any, max_rows: int, timeout_seconds: int | None = None
    ) -> list[dict[str, Any]]:
        """run a SELECT and take at most ``max_rows`` rows off its cursor .

        ``redshift_connector`` receives a statement's whole result inside ``execute`` (it has no
        streaming read), so this bounds the rows turned into the answer, not what crossed the wire:
        a caller that must bound that too asks the warehouse for no more (a ``LIMIT``), as the hub's
        responder does wherever the statement takes one.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param max_rows: the most rows to keep, at least 1
        :ptype max_rows: int
        :param timeout_seconds: per-statement timeout override, as :meth:`fetch` takes it
        :ptype timeout_seconds: int | None
        :return: at most ``max_rows`` column-name -> value dicts, in row order
        :rtype: list[dict[str, Any]]
        :raises ValueError: if ``max_rows`` is below 1, or ``timeout_seconds`` is not a positive int
        :raises RuntimeError: if the driver was previously closed
        """
        check_max_rows(max_rows)
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "pyformat")

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                functools.partial(self._fetch_sync, conn, translated, params, left, max_rows),
                cancel_cb=_left_to_the_checkout,
            )

        result: list[dict[str, Any]] = await self._acquire_and_run(
            _op,
            timeout_seconds=timeout_seconds,
        )
        return result

    @traced
    @observed(driver_type="redshift")
    async def fetch_within(
        self,
        sql: str,
        *params: Any,
        max_bytes: int,
        encode: Callable[[list[dict[str, Any]]], bytes],
        max_rows: int | None = None,
        page_rows: int = DEFAULT_PAGE_ROWS,
        timeout_seconds: int | None = None,
    ) -> BoundedRows:
        """run a SELECT through a server-side cursor, ``page_rows`` at a time, until its rows pass ``max_bytes``.

        ``redshift_connector`` receives a plain SELECT's whole result inside ``execute``, so the statement is
        declared as a cursor (``DECLARE ... CURSOR FOR``, in the checkout's transaction, after its ``SET LOCAL``
        timeout) and read with ``FETCH FORWARD``: only the pages up to the cut cross the wire. Each page is
        read, turned into rows and encoded in the bridge's worker thread, never on the event loop.

        A cancel while the statement runs (the ``DECLARE``) aborts it as every other read does: the backend is
        terminated and the connection evicted. A cancel while a page is read lets that page finish (it is
        bounded), so the session stands between statements: the release path's rollback closes the cursor, the
        connection goes back to the cache, and the cancellation is raised then.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param max_bytes: the most bytes the kept rows' JSON array may take, at least 2
        :ptype max_bytes: int
        :param encode: rows to their JSON array, as the caller's reply will carry them
        :ptype encode: Callable[[list[dict[str, Any]]], bytes]
        :param max_rows: the most rows kept, at least 1; None for no row bound
        :ptype max_rows: int | None
        :param page_rows: the rows a page reads, at least 1
        :ptype page_rows: int
        :param timeout_seconds: per-statement timeout override, as :meth:`fetch` takes it
        :ptype timeout_seconds: int | None
        :return: the rows kept, their encodings, and whether the result had more
        :rtype: BoundedRows
        :raises asyncio.CancelledError: after the connection is back in the cache (a cancel while a page was
            read) or evicted (a cancel while the statement ran)
        :raises ValueError: if a bound is out of range, or ``timeout_seconds`` is not a positive int
        :raises RuntimeError: if the driver was previously closed
        """
        budget = start_budget(max_bytes=max_bytes, encode=encode, max_rows=max_rows, page_rows=page_rows)
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql.rstrip().rstrip(";"), "pyformat")

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> None:
            cursor = await self._bridge.to_thread_with_cancel(
                functools.partial(self._declare_within_sync, conn, translated, params, left),
                cancel_cb=_left_to_the_checkout,
            )
            going = True
            while going:
                wanted = budget.wanted(page_rows)
                if self._on_page is not None:
                    self._on_page(wanted)
                page = asyncio.ensure_future(
                    self._bridge.to_thread_with_cancel(
                        functools.partial(_page_within_sync, cursor, budget, wanted),
                        cancel_cb=_leave_running,
                    )
                )
                try:
                    going = await asyncio.shield(page)
                except asyncio.CancelledError:
                    # a page is bounded: let it finish, so the session is between statements and is cached,
                    # not terminated, by the cancel path (_cancel_checkout) the cancellation goes on to
                    await page
                    cursor.close()
                    with self._held_lock:
                        self._idle_at_cancel = self._idle_at_cancel.with_item(conn)
                    raise
            cursor.close()

        await self._acquire_and_run(_op, timeout_seconds=timeout_seconds)
        return budget.result()

    @traced
    @observed(driver_type="redshift")
    async def fetch_arrow_at_most(
        self, sql: str, *params: Any, schema: Any, max_rows: int, timeout_seconds: int | None = None
    ) -> Any:
        """:meth:`fetch_at_most`, its rows made one Arrow table on the bridge's thread they were read on
        (:meth:`_fetch_arrow_sync`): never a dict a row, never on the event loop.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param schema: each column asked for and its Arrow type, in order
        :ptype schema: pyarrow.Schema
        :param max_rows: the most rows to keep, at least 1
        :ptype max_rows: int
        :param timeout_seconds: per-statement timeout override, as :meth:`fetch` takes it
        :ptype timeout_seconds: int | None
        :return: at most ``max_rows`` rows
        :rtype: pyarrow.Table
        :raises ValueError: if ``max_rows`` is below 1, or ``timeout_seconds`` is not a positive int
        :raises RuntimeError: if the driver was previously closed
        :raises ReplyNotArrowError: when a column's values are not of its type
        """
        check_max_rows(max_rows)
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "pyformat")

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                functools.partial(self._fetch_arrow_sync, conn, translated, params, left, max_rows, schema),
                cancel_cb=_left_to_the_checkout,
            )

        return await self._acquire_and_run(_op, timeout_seconds=timeout_seconds)

    @traced
    @observed(driver_type="redshift")
    async def fetch_arrow_within(
        self,
        sql: str,
        *params: Any,
        schema: Any,
        max_bytes: int,
        max_rows: int | None = None,
        page_rows: int = DEFAULT_PAGE_ROWS,
        timeout_seconds: int | None = None,
    ) -> BoundedArrow:
        """:meth:`fetch_within` as Arrow: the same server-side cursor and pages, each page made Arrow on the bridge's
        thread it was read on and kept while the kept rows' buffers fit ``max_bytes``
        (:class:`~threetears.datasources.reply_arrow.ArrowBudget`). Cancelled as :meth:`fetch_within` is.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param schema: each column asked for and its Arrow type, in order
        :ptype schema: pyarrow.Schema
        :param max_bytes: the most bytes the kept rows may take, at least 1
        :ptype max_bytes: int
        :param max_rows: the most rows kept, at least 1; None for no row bound
        :ptype max_rows: int | None
        :param page_rows: the rows a page reads, at least 1
        :ptype page_rows: int
        :param timeout_seconds: per-statement timeout override, as :meth:`fetch` takes it
        :ptype timeout_seconds: int | None
        :return: the rows kept, whether the result had more, and their bytes
        :rtype: BoundedArrow
        :raises asyncio.CancelledError: as :meth:`fetch_within` raises it
        :raises ValueError: if a bound is out of range, or ``timeout_seconds`` is not a positive int
        :raises RuntimeError: if the driver was previously closed
        :raises ReplyNotArrowError: when a column's values are not of its type
        """
        budget = start_arrow_budget(schema=schema, max_bytes=max_bytes, max_rows=max_rows, page_rows=page_rows)
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql.rstrip().rstrip(";"), "pyformat")

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> None:
            cursor = await self._bridge.to_thread_with_cancel(
                functools.partial(self._declare_within_sync, conn, translated, params, left),
                cancel_cb=_left_to_the_checkout,
            )
            going = True
            while going:
                wanted = budget.wanted(page_rows)
                if self._on_page is not None:
                    self._on_page(wanted)
                page = asyncio.ensure_future(
                    self._bridge.to_thread_with_cancel(
                        functools.partial(_page_arrow_sync, cursor, budget, wanted),
                        cancel_cb=_leave_running,
                    )
                )
                try:
                    going = await asyncio.shield(page)
                except asyncio.CancelledError:
                    # as fetch_within: the bounded page finishes, so the session is cached, not terminated
                    await page
                    cursor.close()
                    with self._held_lock:
                        self._idle_at_cancel = self._idle_at_cancel.with_item(conn)
                    raise
            cursor.close()

        await self._acquire_and_run(_op, timeout_seconds=timeout_seconds)
        return budget.result()

    @traced
    @observed(driver_type="redshift")
    async def execute(self, sql: str, *params: Any, timeout_seconds: int | None = None) -> int | None:
        """run a DML / DDL statement; discard any returned rows.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param timeout_seconds: per-statement timeout override in
            seconds; see :meth:`fetch`
        :ptype timeout_seconds: int | None
        :return: the rows the statement wrote (:meth:`_execute_sync`), or ``None``
        :rtype: int | None
        :raises asyncio.CancelledError: propagated after backend cancel
        :raises RuntimeError: if the driver was previously closed
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "pyformat")

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                functools.partial(self._execute_sync, conn, translated, params, left, commit=True),
                cancel_cb=_left_to_the_checkout,
            )

        rows: int | None = await self._acquire_and_run(_op, timeout_seconds=timeout_seconds)
        return rows

    # -------------------------------------------------------------------
    # Driver ABC: transaction surface (DSD-01-01 / DSD-01-02)
    # -------------------------------------------------------------------

    @traced
    async def begin(self) -> Transaction:
        """open a transaction pinned to one Redshift session.

        the connection leaves the cache here and does not return until
        commit or rollback, so a transaction reduces effective pool
        capacity for its duration -- which is why the executor caps
        build concurrency at enqueue rather than letting arbitrarily
        many transactions contend for the cache. the two must not be
        tuned independently.

        NO explicit ``BEGIN`` is issued. ``redshift_connector`` runs
        without autocommit and its ``Cursor.execute`` sends ``begin
        transaction`` itself whenever the session is idle (cursor.py
        251-254), so the block opens with the transaction's first
        statement; an explicit ``BEGIN`` here would nest and warn.
        pinning the CONNECTION -- not merely the result -- is what
        makes the block one unit of work.

        :return: a live transaction handle over the pinned session
        :rtype: Transaction
        :raises RuntimeError: if the driver was previously closed
        :raises DriverConnectError: if connection acquisition fails
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        # a statement with no deadline of its own: its wait for a connection is bounded by the connection ceiling
        await self._wait_for_connection(self._config.query_timeout_seconds)
        try:
            conn = await self._acquire_connection()
        except BaseException:
            self._connection_semaphore.release()
            raise
        checkout = _Checkout(conn=conn)
        return CallbackTransaction(
            on_fetch=functools.partial(self._transaction_fetch, checkout),
            on_execute=functools.partial(self._transaction_execute, checkout),
            on_finish=functools.partial(self._transaction_finish, checkout),
        )

    async def _transaction_fetch(
        self,
        checkout: _Checkout,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | None,
    ) -> list[dict[str, Any]]:
        """run a SELECT on the transaction's pinned session.

        :param checkout: the pinned checkout
        :ptype checkout: _Checkout
        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | None
        :return: list of column-name -> value dicts in row order
        :rtype: list[dict[str, Any]]
        :raises asyncio.CancelledError: propagated after backend cancel
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        translated = translate_placeholders(sql, "pyformat")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
            checkout.timeout_overridden = True
        result: list[dict[str, Any]] = await self._with_cancellation(
            lambda: self._bridge.to_thread_with_cancel(
                functools.partial(self._fetch_sync, checkout.conn, translated, params, timeout_seconds),
                cancel_cb=_left_to_the_checkout,
            ),
            cancel_callback=lambda: self._cancel_checkout(checkout),
        )
        return result

    async def _transaction_execute(
        self,
        checkout: _Checkout,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | None,
    ) -> int | None:
        """run a DML / DDL statement on the transaction's pinned session.

        does NOT commit -- the whole point of the transaction API is
        that the unit of work ends where the caller says it does.

        :param checkout: the pinned checkout
        :ptype checkout: _Checkout
        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | None
        :return: the rows the statement wrote (:meth:`_execute_sync`), or ``None``
        :rtype: int | None
        :raises asyncio.CancelledError: propagated after backend cancel
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        translated = translate_placeholders(sql, "pyformat")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
            checkout.timeout_overridden = True
        rows: int | None = await self._with_cancellation(
            lambda: self._bridge.to_thread_with_cancel(
                functools.partial(
                    self._execute_sync,
                    checkout.conn,
                    translated,
                    params,
                    timeout_seconds,
                    commit=False,
                ),
                cancel_cb=_left_to_the_checkout,
            ),
            cancel_callback=lambda: self._cancel_checkout(checkout),
        )
        return rows

    async def _transaction_finish(self, checkout: _Checkout, commit: bool) -> None:
        """end the transaction and return its pinned connection.

        runs the caller's disposition first, then the same
        :meth:`_finish_checkout` every other acquire site uses, then
        releases the open-connection permit. the permit release is in
        the outermost ``finally`` so a failed commit cannot strand a
        slot and starve every subsequent caller.

        :param checkout: the pinned checkout
        :ptype checkout: _Checkout
        :param commit: True to commit, False to roll back
        :ptype commit: bool
        :return: nothing
        :rtype: None
        :raises Exception: a failing commit propagates; the connection
            is still released
        """
        try:
            if not checkout.poisoned:
                await self._bridge.to_thread_with_cancel(
                    checkout.conn.commit if commit else checkout.conn.rollback,
                    cancel_cb=lambda: None,
                )
        except Exception:
            # a commit that failed leaves the session in an unknown
            # transaction state; never hand that to the next caller.
            checkout.poisoned = True
            raise
        finally:
            try:
                await self._finish_checkout(checkout)
            finally:
                self._connection_semaphore.release()

    @traced
    async def fetch_iter(self, sql: str, *params: Any) -> AsyncIterator[dict[str, Any]]:
        """stream rows via DB-API ``fetchmany`` (server-side cursor).

        overrides the ABC default. composes the streaming so each
        chunk-pull runs through the bridge (the
        :class:`redshift_connector.Cursor` is sync) -- per-chunk
        bridge hops rather than per-row, so the asyncio loop stays
        responsive without paying executor-submit overhead for each
        row yield.

        cancellation between chunks is best-effort: a cancellation
        between two ``fetchmany`` chunks propagates naturally
        through the generator. cancellation during the statement or a
        ``fetchmany`` runs the checkout's cancel path
        (:meth:`_cancel_checkout`): the session is terminated on the
        warehouse, then the socket closed. the connection is
        NOT returned to the cache after this generator completes --
        the cursor lifecycle is tied to the connection lifecycle and
        a half-consumed cursor leaves the connection in an
        ambiguous state.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :return: async iterator over column-name -> value dicts
        :rtype: AsyncIterator[dict[str, Any]]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        translated = translate_placeholders(sql, "pyformat")
        # hold the open-connection semaphore for the whole streaming span -- the
        # connection is checked out until the generator is exhausted or closed;
        # released in the finally after the connection is released/evicted. guard
        # the acquire so a failed open does not leak a permit.
        # a statement with no deadline of its own: its wait for a connection is bounded by the connection ceiling
        await self._wait_for_connection(self._config.query_timeout_seconds)
        try:
            conn = await self._acquire_connection()
        except BaseException:
            self._connection_semaphore.release()
            raise
        checkout = _Checkout(conn=conn)
        cursor: "RedshiftCursor | None" = None

        def _open_cursor() -> tuple["RedshiftCursor", list[str]]:
            """open the cursor + execute the statement; return cursor + col names."""
            cur = conn.cursor()
            cur.arraysize = _FETCH_ITER_ARRAYSIZE
            _label_sync(cur, QUERY_GROUP_READ)
            if params:
                cur.execute(translated, params)
            else:
                cur.execute(translated)
            cols = [c[0] for c in cur.description]
            return cur, cols

        def _next_chunk(
            cur: "RedshiftCursor",
        ) -> list[tuple[Any, ...]]:
            """pull the next batch from the cursor; sync."""
            return list(cur.fetchmany())

        try:
            cursor, col_names = await self._bridge.to_thread_with_cancel(
                _open_cursor,
                cancel_cb=_left_to_the_checkout,
            )
            # bind cursor into a non-Optional local so the inner
            # lambda's mypy inference doesn't trip on the | None type
            # of the outer ``cursor`` variable.
            live_cursor = cursor

            def _pull_next() -> list[tuple[Any, ...]]:
                return _next_chunk(live_cursor)

            while True:
                chunk = await self._bridge.to_thread_with_cancel(
                    _pull_next,
                    cancel_cb=_left_to_the_checkout,
                )
                if not chunk:
                    break
                for row in chunk:
                    yield dict(zip(col_names, row))
        except asyncio.CancelledError:
            # the caller left while the statement or a chunk was in flight: the same cancel path as every other
            # statement (terminate on the warehouse, then close, counted), which poisons the checkout. it used to
            # close the socket only, which leaves the statement running on the warehouse
            await self._cancel_checkout(checkout)
            raise
        except Exception:
            checkout.poisoned = True
            raise
        finally:
            if cursor is not None:
                with self._suppress_close():
                    await self._bridge.to_thread_with_cancel(
                        cursor.close,
                        cancel_cb=lambda: None,
                    )
            # same release path as every other acquire site: close the
            # streaming transaction before the connection can be cached,
            # then release (clean) or evict (poisoned). a streamed
            # SELECT holds a snapshot exactly like a materialized one.
            await self._finish_checkout(checkout)
            # release the open-connection permit AFTER the connection is back in
            # the cache (clean) or closed (poisoned), so a waiting caller that
            # wakes finds the cached connection to reuse rather than opening anew.
            self._connection_semaphore.release()

    # -------------------------------------------------------------------
    # Driver ABC: introspection surface
    # -------------------------------------------------------------------

    @traced
    @observed(driver_type="redshift")
    async def list_tables(self, schemas: list[str]) -> list[TableRow]:
        """list tables in the schema allow-list using pg-compatible SQL.

        :param schemas: schema-name allow-list; empty list returns no rows
        :ptype schemas: list[str]
        :return: :class:`TableRow` dicts
        :rtype: list[TableRow]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")

        sql = _REDSHIFT_TABLES_SQL_TEMPLATE.format(placeholders=_build_in_clause(len(schemas)))
        params = tuple(schemas)

        def _do_sync(
            conn: RedshiftConnection,
        ) -> list[TableRow]:
            cursor = conn.cursor()
            try:
                # empty allow-list: skip the round-trip + return [].
                # Redshift's ``IN ()`` is a parse error so we MUST
                # guard at the python level.
                if not params:
                    return []
                _label_sync(cursor, QUERY_GROUP_HOUSEKEEPING)
                rows = _privilege_rows(conn, cursor, sql, params)
                log_unselectable_relations(
                    datasource_name=self._datasource_name,
                    method="list_tables",
                    left_out=((row[0], row[1]) for row in rows if not row[2]),
                )
                return [TableRow(table_schema=row[0], table_name=row[1]) for row in rows if row[2]]
            finally:
                cursor.close()

        async def _op(conn: RedshiftConnection, _left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                lambda: _do_sync(conn),
                cancel_cb=_left_to_the_checkout,
            )

        result: list[TableRow] = await self._acquire_and_run(_op)
        return result

    @traced
    @observed(driver_type="redshift")
    async def list_columns(self, schemas: list[str]) -> list[ColumnRow]:
        """list columns for every table in the schema allow-list.

        ``is_nullable`` is preserved as the raw warehouse string
        (``'YES'`` / ``'NO'``) -- never normalized to bool. the
        Tier-2 hash depends on byte-equality with the warehouse-side
        MD5 in :data:`_REDSHIFT_TABLE_HASHES_SQL_TEMPLATE`.

        THIS IS THE METHOD whose timeout drove the whole datasource
        migration; on Redshift's ``reporting_prod`` schema this call
        returns ~6000 rows in <60s with ``redshift_connector`` where
        ``asyncpg`` never completes.

        :param schemas: schema-name allow-list
        :ptype schemas: list[str]
        :return: :class:`ColumnRow` dicts
        :rtype: list[ColumnRow]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")

        sql = _REDSHIFT_COLUMNS_SQL_TEMPLATE.format(placeholders=_build_in_clause(len(schemas)))
        selectable_sql = _REDSHIFT_SELECTABLE_RELATIONS_SQL_TEMPLATE.format(placeholders=_build_in_clause(len(schemas)))
        params = tuple(schemas)

        def _do_sync(
            conn: RedshiftConnection,
        ) -> list[ColumnRow]:
            cursor = conn.cursor()
            try:
                if not params:
                    return []
                _label_sync(cursor, QUERY_GROUP_HOUSEKEEPING)
                selectable, unselectable = _selectable_relations(conn, cursor, selectable_sql, params)
                log_unselectable_relations(
                    datasource_name=self._datasource_name, method="list_columns", left_out=unselectable
                )
                cursor.execute(sql, params)
                rows = cursor.fetchall()
                cols = [c[0] for c in cursor.description]
                dicts = [dict(zip(cols, row)) for row in rows]
                return [
                    ColumnRow(
                        table_schema=r["table_schema"],
                        table_name=r["table_name"],
                        column_name=r["column_name"],
                        data_type=r["data_type"],
                        is_nullable=r["is_nullable"],
                        ordinal_position=r["ordinal_position"],
                    )
                    for r in dicts
                    if (r["table_schema"], r["table_name"]) in selectable
                ]
            finally:
                cursor.close()

        async def _op(conn: RedshiftConnection, _left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                lambda: _do_sync(conn),
                cancel_cb=_left_to_the_checkout,
            )

        result: list[ColumnRow] = await self._acquire_and_run(_op)
        return result

    @traced
    @observed(driver_type="redshift")
    async def relation_fingerprint(
        self, relation: str, key: list[str], where: Mapping[str, FilterValue] | None = None
    ) -> RelationFingerprint:
        """count and fingerprint ``relation`` over ``key``, in one statement.

        Redshift turns a hash into a summable number with ``STRTOL``, which
        Postgres does not have and Snowflake spells as ``TO_NUMBER`` with a
        format model. That divergence is the whole reason this is a driver
        method: a caller reaching a datasource through the hub cannot know which
        of the three is answering.

        The per-row value is cast to ``DECIMAL(38,0)`` before summing. Redshift's
        ``SUM`` over ``BIGINT`` stays ``BIGINT`` and would wrap on a large enough
        relation -- and a wrapped sum fingerprints two different relations
        identically, which is the one failure a change-probe must not have.

        Redshift refuses to cast a boolean to text, so the relation's boolean columns are read from
        ``SVV_COLUMNS`` (on the same connection; kept once a fingerprint has used them, read again
        after one fails) and rendered through a ``CASE`` as the text Postgres's cast gives; a key may
        then name any column the relation has.

        :param relation: schema-qualified relation name, a TRUSTED identifier
        :ptype relation: str
        :param key: the columns the digest covers, TRUSTED identifiers
        :ptype key: list[str]
        :param where: equality filters, column -> value, naming the rows to fingerprint
        :ptype where: Mapping[str, FilterValue] | None
        :return: the relation's current row count and key digest
        :rtype: RelationFingerprint
        :raises ValueError: when ``key`` is empty
        :raises RuntimeError: if the driver was previously closed
        """
        filters, values = build_filter(where)
        [row] = await self._fingerprint_rows(relation, key, filters, values, group_by=None)
        return RelationFingerprint(row_count=int(row[0]), digest=str(row[1]))

    @traced
    @observed(driver_type="redshift")
    async def relation_fingerprint_groups(
        self,
        relation: str,
        key: list[str],
        group_by: str,
        where: Mapping[str, FilterValue] | None = None,
        where_in: Mapping[str, Sequence[FilterValue]] | None = None,
    ) -> dict[str | None, RelationFingerprint]:
        """count and fingerprint every value of ``group_by`` in ``relation``, in one statement.

        Each group's digest is exactly what :meth:`relation_fingerprint` answers for the rows
        ``group_by = value``: the same per-row hash, summed per group.

        :param relation: schema-qualified relation name, a TRUSTED identifier
        :ptype relation: str
        :param key: the columns the digest covers, TRUSTED identifiers
        :ptype key: list[str]
        :param group_by: the grouping column, a TRUSTED identifier
        :ptype group_by: str
        :param where: equality filters
        :ptype where: Mapping[str, FilterValue] | None
        :param where_in: set filters
        :ptype where_in: Mapping[str, Sequence[FilterValue]] | None
        :return: each group's value as text (``None`` for NULL) -> its fingerprint
        :rtype: dict[str | None, RelationFingerprint]
        :raises ValueError: when ``key`` is empty
        :raises RuntimeError: if the driver was previously closed
        """
        filters, values = build_filter(where, where_in)
        rows = await self._fingerprint_rows(relation, key, filters, values, group_by=group_by)
        return {
            (None if row[0] is None else str(row[0])): RelationFingerprint(row_count=int(row[1]), digest=str(row[2]))
            for row in rows
        }

    async def _fingerprint_rows(
        self, relation: str, key: list[str], filters: str, values: list[FilterValue], *, group_by: str | None
    ) -> list[tuple[Any, ...]]:
        """the rows of one fingerprint statement, whole or grouped: the one Redshift body both answer from.

        The relation's boolean columns are read from ``SVV_COLUMNS`` on the same connection, kept
        once a fingerprint has carried them through, and forgotten when one fails (the answer may
        be why it failed: a column turned boolean), so the next call reads them again.

        :param relation: schema-qualified relation name, a TRUSTED identifier
        :ptype relation: str
        :param key: the columns the digest covers, TRUSTED identifiers
        :ptype key: list[str]
        :param filters: the `` WHERE`` fragment, ``$n`` placeholders
        :ptype filters: str
        :param values: its bound values, in order
        :ptype values: list[FilterValue]
        :param group_by: the grouping column, a TRUSTED identifier; the whole relation when None
        :ptype group_by: str | None
        :return: ``(row_count, digest)`` once when whole; ``(g, row_count, digest)`` per group
        :rtype: list[tuple[Any, ...]]
        :raises ValueError: when ``key`` is empty
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        # refuses an empty key here, before a connection is taken
        relation_key_expression(key)
        known = self._boolean_columns.get(relation)

        def _do_sync(conn: RedshiftConnection) -> tuple[list[tuple[Any, ...]], frozenset[str]]:
            cursor = conn.cursor()
            try:
                _label_sync(cursor, QUERY_GROUP_FINGERPRINT)
                booleans = known if known is not None else _read_boolean_columns(cursor, relation)
                # the warehouse reads the relation whole and answers one row (a row a group): that aggregate is
                # the fingerprint, by design
                sql = translate_placeholders(
                    whole_read(
                        fingerprint_sql(
                            relation,
                            key,
                            filters,
                            row_number=_REDSHIFT_ROW_NUMBER,
                            group_by=group_by,
                            boolean_columns=booleans,
                        ),
                        kind="unbounded_by_warehouse",
                        reason="a client's warehouse relation fingerprinted for a change probe: it keeps no change record of ours, and the count and key digest are one aggregate the warehouse answers in one row",
                        ruling="Pace 2026-11-12: unbounded_by_warehouse; coordinator 2026-11-14: a driver's fingerprint of a datasource relation takes it (our speed bar is our side, not the warehouse's)",
                        proof="packages/datasources/tests/unit/test_fingerprint_reach.py::test_a_fingerprint_is_read_only_by_a_driver_over_its_datasources_warehouse_relation",
                    ),
                    "pyformat",
                )
                if values:
                    cursor.execute(sql, values)
                else:
                    cursor.execute(sql)
                rows = [tuple(row) for row in cursor.fetchall()] if group_by else [tuple(cursor.fetchone())]
                return rows, booleans
            finally:
                cursor.close()

        async def _op(conn: RedshiftConnection, _left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(lambda: _do_sync(conn), cancel_cb=_left_to_the_checkout)

        try:
            result: tuple[list[tuple[Any, ...]], frozenset[str]] = await self._acquire_and_run(_op)
        except Exception:  # prawduct:allow prawduct/broad-except -- forgets the column answer, then re-raises unchanged
            self._boolean_columns = without_entry(self._boolean_columns, relation)
            raise
        rows, booleans = result
        # kept only once it has carried a fingerprint through
        self._boolean_columns = with_entry(self._boolean_columns, relation, booleans)
        return rows

    @property
    def export_config(self) -> ExportConfig | None:
        """the datasource's export configuration, as its connection config carries it.

        :return: the export configuration, or None when it has none
        :rtype: ExportConfig | None
        """
        return self._config.export

    @traced
    @observed(driver_type="redshift")
    async def unload(
        self,
        select: str,
        destination: str,
        *,
        timeout_seconds: int | None = None,
        partition_by: str | None = None,
    ) -> ExportResult:
        """``UNLOAD`` ``select``'s rows as parquet under the datasource's export prefix, and count them.

        The statement is :func:`~threetears.datasources.export.redshift_unload_statement`'s, its
        options fixed there; the count is ``pg_last_unload_count()`` read on the same session, so it
        is this statement's and nobody else's.

        :param select: a plain ``SELECT``, already admitted as a read the caller may run
        :ptype select: str
        :param destination: where under the configured prefix, a relative path
        :ptype destination: str
        :param timeout_seconds: per-statement timeout, as :meth:`fetch` takes it
        :ptype timeout_seconds: int | None
        :param partition_by: a column to divide the files by, one directory per value; None for none
        :ptype partition_by: str | None
        :return: the rows written and where they are
        :rtype: ExportResult
        :raises DriverExportUnsupportedError: when the datasource has no export configured
        :raises ExportRefusedError: when the ``SELECT`` cannot be quoted or the destination is refused
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")
        export = self._config.export
        if export is None:
            raise DriverExportUnsupportedError("this datasource has no export configured (connection_config.export)")
        # refused here, before a connection is taken: a bad SELECT or destination is the caller's
        statement, location = redshift_unload_statement(select, export, destination, partition_by=partition_by)
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)

        def _do_sync(conn: RedshiftConnection, left: _StatementDeadline | None) -> int:
            cursor = conn.cursor()
            try:
                _label_sync(cursor, QUERY_GROUP_EXPORT)
                self._apply_statement_timeout_sync(cursor, left)
                cursor.execute(statement)
                cursor.execute("SELECT pg_last_unload_count()")
                row = cursor.fetchone()
                conn.commit()
            finally:
                cursor.close()
            return int(row[0]) if row is not None else 0

        async def _op(conn: RedshiftConnection, left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                lambda: _do_sync(conn, left), cancel_cb=_left_to_the_checkout
            )

        rows: int = await self._acquire_and_run(_op, timeout_seconds=timeout_seconds)
        return ExportResult(row_count=rows, **location.model_dump())

    async def table_hashes(self, schemas: list[str]) -> dict[tuple[str, str], str]:
        """per-table MD5 over the column shape (Tier-2 change-probe).

        the warehouse-side MD5 in :data:`_REDSHIFT_TABLE_HASHES_SQL_TEMPLATE`
        is byte-equivalent to the python-side
        :func:`~threetears.datasources.introspection.compute_column_hash`
        over the same ``SVV_COLUMNS`` rows. that equivalence holds per
        driver, not across drivers: ``SVV_COLUMNS`` spells ``data_type``
        differently from ``information_schema.columns``, so one table
        hashes differently here and on :class:`AsyncpgDriver`. the probe
        only ever compares a table's hash with its own earlier hash from
        the same datasource, so it needs no more than that.

        :param schemas: schema-name allow-list
        :ptype schemas: list[str]
        :return: mapping of ``(schema, table)`` -> column-shape hex digest
        :rtype: dict[tuple[str, str], str]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")

        sql = _REDSHIFT_TABLE_HASHES_SQL_TEMPLATE.format(placeholders=_build_in_clause(len(schemas)))
        selectable_sql = _REDSHIFT_SELECTABLE_RELATIONS_SQL_TEMPLATE.format(placeholders=_build_in_clause(len(schemas)))
        params = tuple(schemas)

        def _do_sync(
            conn: RedshiftConnection,
        ) -> dict[tuple[str, str], str]:
            cursor = conn.cursor()
            try:
                if not params:
                    return {}
                _label_sync(cursor, QUERY_GROUP_FINGERPRINT)
                selectable, unselectable = _selectable_relations(conn, cursor, selectable_sql, params)
                log_unselectable_relations(
                    datasource_name=self._datasource_name, method="table_hashes", left_out=unselectable
                )
                cursor.execute(sql, params)
                rows = cursor.fetchall()
                cols = [c[0] for c in cursor.description]
                dicts = [dict(zip(cols, row)) for row in rows]
                return {
                    (r["table_schema"], r["table_name"]): r["column_hash"]
                    for r in dicts
                    if (r["table_schema"], r["table_name"]) in selectable
                }
            finally:
                cursor.close()

        async def _op(conn: RedshiftConnection, _left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                lambda: _do_sync(conn),
                cancel_cb=_left_to_the_checkout,
            )

        result: dict[tuple[str, str], str] = await self._acquire_and_run(_op)
        return result

    # -------------------------------------------------------------------
    # Driver ABC: lifecycle
    # -------------------------------------------------------------------

    @traced
    @observed(driver_type="redshift")
    async def test_connection(self) -> None:
        """cheapest possible round-trip; verifies credentials + reachability.

        any failure surfaces as :class:`DriverConnectError`; the
        original ``redshift_connector`` exception is suppressed via
        ``from None`` so its message (which can carry password
        fragments) doesn't reach loggers.

        :return: nothing; raises on failure
        :rtype: None
        :raises RuntimeError: if the driver was previously closed
        :raises DriverConnectError: on any backend failure (auth /
            network / timeout); message carries host/port/database
            but never the password value
        """
        if self._closed:
            raise RuntimeError("RedshiftDriver is closed")

        def _do_sync(conn: RedshiftConnection) -> int:
            cursor = conn.cursor()
            try:
                _label_sync(cursor, QUERY_GROUP_HOUSEKEEPING)
                cursor.execute(_PING_SQL)
                row = cursor.fetchone()
                # row is a tuple; first column is the literal 1
                return int(row[0]) if row else 0
            finally:
                cursor.close()

        async def _op(conn: RedshiftConnection, _left: _StatementDeadline | None) -> Any:
            return await self._bridge.to_thread_with_cancel(
                lambda: _do_sync(conn),
                cancel_cb=_left_to_the_checkout,
            )

        try:
            await self._acquire_and_run(_op)
        except DriverConnectError:
            # already sanitized; re-raise unchanged.
            raise
        except Exception:
            # sanitize: wrap any backend-side failure with
            # connection identity, break the cause chain.
            identity = self._connection_identity()
            raise DriverConnectError(f"connection failed for {identity}") from None

    @traced
    async def close(self) -> None:
        """release driver resources; idempotent.

        sets :attr:`_closed` first so any in-flight method re-entry
        sees the flag. drains the cache: every cached connection is
        closed inside a worker thread (so an unresponsive Redshift
        endpoint doesn't pin the event loop). finally closes the
        bridge (``shutdown(wait=False)`` per the contract).

        idempotent: second call returns immediately.

        :return: nothing
        :rtype: None
        """
        if self._closed:
            return
        self._closed = True
        # snapshot + drain under the lock so concurrent acquire/
        # release don't race with the drain.
        async with self._cache_lock:
            to_close = list(self._cache.held)
            self._cache.held = ()
        for conn in to_close:
            with self._suppress_close():
                await self._bridge.to_thread_with_cancel(
                    _closer(conn),
                    cancel_cb=lambda: None,
                )
        # bridge close uses shutdown(wait=False) -- contract.
        await self._bridge.close()
        # the finalize is no longer useful; detach so it doesn't
        # try to close the (now-closed) connections at GC time.
        with self._suppress_close():
            self._finalize.detach()

    # -------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------

    def _connection_identity(self) -> str:
        """credential-free identity string for error messages.

        :return: ``host:port/database`` -- safe to log
        :rtype: str
        """
        cfg = self._config
        return f"{cfg.host}:{cfg.port}/{cfg.database}"


# log a module-level marker so operators can confirm from the log
# alone which driver module is loaded. DEBUG so production logging
# configurations stay quiet by default.
log.debug("threetears.datasources.drivers.redshift_driver module loaded")


def _page_within_sync(cursor: "RedshiftCursor", budget: RowBudget, wanted: int) -> bool:
    """fetch one page of :meth:`RedshiftDriver.fetch_within`'s cursor into its budget (sync, in the bridge).

    :param cursor: the cursor the statement was declared on
    :ptype cursor: RedshiftCursor
    :param budget: the read's budget
    :ptype budget: RowBudget
    :param wanted: the rows to fetch
    :ptype wanted: int
    :return: whether a further page may be read (every row kept, and the page was full)
    :rtype: bool
    """
    cursor.execute(f"FETCH FORWARD {wanted} FROM {_WITHIN_CURSOR}")
    rows = cursor.fetchall()
    cols = [c[0] for c in cursor.description]
    return budget.take(dict(zip(cols, row)) for row in rows) and len(rows) == wanted


def _page_arrow_sync(cursor: "RedshiftCursor", budget: ArrowBudget, wanted: int) -> bool:
    """fetch one page of :meth:`RedshiftDriver.fetch_arrow_within`'s cursor, made Arrow, into its budget (sync, in
    the bridge): the rows become columns in C, never a dict a row.

    :param cursor: the cursor the statement was declared on
    :ptype cursor: RedshiftCursor
    :param budget: the read's budget
    :ptype budget: ArrowBudget
    :param wanted: the rows to fetch
    :ptype wanted: int
    :return: whether a further page may be read (every row kept, and the page was full)
    :rtype: bool
    """
    cursor.execute(f"FETCH FORWARD {wanted} FROM {_WITHIN_CURSOR}")
    rows = cursor.fetchall()
    names = [c[0] for c in cursor.description]
    return budget.take(rows_table(names, rows, budget.schema)) and len(rows) == wanted
