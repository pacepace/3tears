"""asyncpg-backed concrete :class:`Driver` for postgres / yugabyte / agent_internal.

implements the full :class:`threetears.datasources.drivers.base.Driver`
ABC against ``asyncpg.Pool``. covers three backends that all speak
pgwire:

- :data:`DataSourceType.POSTGRES` -- standard PostgreSQL targets
- :data:`DataSourceType.YUGABYTE` -- YugabyteDB (same asyncpg driver,
  port 5433 by default)
- :data:`DataSourceType.AGENT_INTERNAL` -- agent-created tables; pool
  is BORROWED from Hub's L3 pool (constructor ``external_pool=``)
  rather than freshly opened. close() is a no-op for the borrowed-pool
  path -- Hub's L3 lifecycle owns the asyncpg.Pool.

design contract (datasource-task-10):

- DS-10-01: every abstract method is implemented; :meth:`fetch_iter`
  is overridden with a server-side cursor (the ABC default
  materializes via :meth:`fetch` -- defeats streaming for million-row
  results).
- DS-10-02: pool sizing reads from the
  :class:`PostgresConnectionConfig` / :class:`YugabyteConnectionConfig`
  fields (``pool_min_size``, ``pool_max_size``, ``command_timeout_seconds``).
  no inline literals. the enforcement test
  ``tests/enforcement/test_no_hardcoded_pool_params.py`` walks this
  module and fails the build on banned-kwarg literals.
- DS-10-04: callers pass ``$1``-style placeholders; asyncpg uses ``$N``
  natively. :func:`translate_placeholders` is called with target
  ``"asyncpg"`` (no-op) anyway -- the consistent surface across
  drivers makes the contract enforceable.
- DS-10-08 (superseded by dsd-task-02; see "cancellation" below):
  this driver issues NO cancellation of its own. it never calls
  ``terminate()`` either -- that force-closes the socket and EVICTS
  the connection from the pool, and forced teardown is
  :meth:`close`'s business, through ``Pool.close``.
- DS-10-10: passwords resolve via :meth:`config.resolve_password`
  returning :class:`pydantic.SecretStr`; ``.get_secret_value()`` is
  unwrapped at the LAST moment when handing to the pool start
  (:func:`threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout`).
  no intermediate ``str`` variable.
- DS-10-11: backend exceptions are wrapped in
  :class:`DriverConnectError` / :class:`DriverQueryError` with
  ``from None`` to break the cause chain. raw asyncpg errors
  sometimes carry the password value in nested context; sanitizing
  here keeps logs / tracebacks clean.
- DS-10-12: :func:`observed` decorator on every query-emitting
  method emits :data:`datasource.driver.query.duration` histogram
  + :data:`datasource.driver.error` counter automatically. the
  manual :data:`datasource.driver.cancellation.fired` counter is
  bumped from :meth:`AsyncpgDriver._observe_cancellation`, which is
  wired as the cancel callback at every statement site.

close concurrency (DS-09-12 / DS-10-07):

- :meth:`close` is idempotent. second call is a no-op.
- after :meth:`close`, every method raises :class:`RuntimeError`.
- for the borrowed-pool path (``AGENT_INTERNAL``), :meth:`close`
  marks the driver closed but does NOT call ``pool.close()`` -- the
  L3 lifecycle owns the pool. external (non-borrowed) drivers call
  ``await self._pool.close()`` exactly once.

transactions, per-statement timeouts, and the read path (dsd-task-01):

this driver is the local stand-in for Redshift, so it presents the
SAME surface -- a transaction API implemented on one engine and not the
other diverges silently until production. the mechanisms differ where
the engines do:

- **transactions** wrap ``asyncpg``'s own ``Connection.transaction``.
  :meth:`AsyncpgDriver.begin` acquires WITHOUT the ``async with`` form
  so the connection stays checked out across statements; the release is
  :meth:`AsyncpgDriver._transaction_finish`'s job.
- **the per-statement timeout override is ``SET LOCAL
  statement_timeout``**, issued inside a transaction the driver opens
  for the purpose. the transaction is not optional: ``SET LOCAL``
  outside a block is a no-op with a warning, so without it the override
  would silently leave the statement on the pool's ceiling. a
  ``RESET statement_timeout`` runs from a ``finally`` as the second
  line of defence.
- **the read path holds no snapshot** here: asyncpg runs each statement
  outside an explicit block unless the caller opens one, and
  ``Pool.release`` runs ``Connection.reset`` (``ROLLBACK`` when in a
  transaction, then ``CLOSE ALL`` / ``UNLISTEN *`` / ``RESET ALL`` --
  ``asyncpg/connection.py``, ``get_reset_query``). for a pool this driver
  OWNS, the configured ``search_path`` survives that ``RESET ALL``
  because it is sent in the pgwire STARTUP packet and is therefore the
  session default.
- **a BORROWED pool sends no startup packet**, so that mechanism does not
  reach the ``AGENT_INTERNAL`` path at all. It inherited the pool owner's
  ``search_path`` and was never scoped: an unqualified ``FROM users``
  resolved against the Hub's own schema and raised ``UndefinedTableError``
  while the same query fully qualified returned rows -- a datasource that
  did not route to the schema its own name advertises. Every acquire now
  issues ``SET search_path`` for that case
  (:meth:`AsyncpgDriver._scope_borrowed_connection`), which is safe on a
  shared pool precisely because ``RESET ALL`` on release restores the
  owner's startup default. Stating both halves here because describing
  only the owned-pool half is what let the gap sit unnoticed.

cancellation: what this driver does NOT do (dsd-task-02):

**this driver issues no backend cancellation of its own, deliberately.**
the decision and its evidence are recorded here because the code that
would carry them is the code that was removed.

what was there: three call sites -- the single-statement path and both
transaction statement paths -- passed ``conn.cancel()`` as the cancel
callback, one carrying a comment choosing it over ``terminate()``.
:class:`asyncpg.Connection` has no public ``cancel`` and never has (0.31.0
exposes only ``_cancel``, ``_cancel_current_command`` and
``_cancellations``). every call raised :class:`AttributeError` inside
:meth:`Driver._with_cancellation`, which logged a warning and swallowed
it, so cancellation returned to the caller while the backend statement
ran to completion. the unit tests assigned ``conn.cancel`` on a plain
mock, supplying the method the real class lacks, which is why it held.

why the private machinery was NOT substituted: asyncpg already drives
it. ``Protocol._new_waiter`` registers ``_on_waiter_completed`` as a
done-callback on every query waiter, and that callback calls
``_request_cancel()`` when the waiter was cancelled -- which is exactly
what happens when the awaiting task is cancelled.
``_request_cancel`` then calls ``Connection._cancel_current_command``,
which opens a fresh connection and sends the pgwire CancelRequest with
the backend pid and secret. a driver-side call would therefore be a
SECOND CancelRequest, with a fabricated waiter future, against a
protocol already in ``PROTOCOL_CANCELLED`` and awaiting its own
``cancel_sent_waiter`` -- racing the library's state machine to
duplicate work it has already done.

what is true after the fix: a cancelled task raises
:class:`asyncio.CancelledError` to its caller, and asyncpg -- not this
driver -- best-effort requests backend cancellation. a postgres
CancelRequest is advisory; the server may ignore it, and the statement
may run to completion regardless. **nothing in this driver, and nothing
in the platform, guarantees an in-flight warehouse statement stops**
(design section 12 / D18). that is why the Hub's build cancellation is
cooperative and bounded by statement completion. any shard tempted to
rely on driver-level cancellation must read this paragraph first.

the driver's remaining participation is observability only:
:meth:`AsyncpgDriver._observe_cancellation` bumps
:data:`datasource.driver.cancellation.fired` and returns. it is wired at
all three sites, so the transaction paths -- which never bumped the
counter at all -- now report like the single-statement path.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Final, TypeVar

import asyncpg

from threetears.core.sql_fragments import FilterValue
from threetears.core.declared import whole_read
from threetears.core.fingerprint import postgres_fingerprint_sql
from threetears.core.frozen_state import EMPTY, with_newest
from threetears.core.utils.pg_pool_acquire import PoolAcquireTimeoutError
from threetears.core.utils.pg_pool_kwargs import (
    PoolStartupTimeoutError,
    create_pool_with_startup_timeout,
    get_pg_pool_kwargs,
)
from threetears.datasources.config import (
    BorrowedPoolConnectionConfig,
    PostgresConnectionConfig,
    YugabyteConnectionConfig,
)
from threetears.datasources.bounded_rows import DEFAULT_PAGE_ROWS, BoundedRows, RowBudget, start_budget
from threetears.datasources.reply_arrow import ArrowBudget, BoundedArrow, records_table, start_arrow_budget
from threetears.datasources.drivers.statement_rows import rows_from_command_tag
from threetears.datasources.drivers.sql_fragments import (
    translate_placeholders,
    build_equality_filter,
    build_filter,
    build_reset_statement_timeout_sql,
    build_search_path_value,
    build_set_local_statement_timeout_sql,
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
from pydantic import SecretStr

from threetears.datasources.drivers.connect_guard import ConnectGuard, guarded_connect
from threetears.datasources.drivers.errors import (
    DriverConnectError,
    DriverPoolBusyError,
    connect_error_from,
    optional_password,
)
from threetears.observe import contain, get_logger, traced

__all__ = [
    "BORROWED_POOL_ACQUIRE_TIMEOUT_SECONDS",
    "AsyncpgDriver",
    "DriverCancellationError",
    "DriverQueryError",
    "bind_as_declared",
]

log = get_logger(__name__)


def _pool_start_budget_seconds(config: PostgresConnectionConfig | YugabyteConnectionConfig) -> float:
    """the startup budget for an owned pool of ``config.pool_min_size`` connections.

    under a connect guard the pool's logins run one at a time, so a fixed budget fails a pool of
    slow logins that each fit their own bound: four warehouse logins of nine seconds need 36s, more
    than the platform's 30s. the budget is one per-login bound (``connect_timeout_seconds``, by
    default :data:`threetears.core.config.DEFAULT_POOL_CONNECT_TIMEOUT_SECONDS`) for each of
    ``pool_min_size`` logins plus one more -- the headroom the start needs above its last login,
    and what keeps the budget longer than a single login's bound -- and never less than
    ``pool_startup_timeout_seconds`` (by default the platform's
    :data:`threetears.core.config.DEFAULT_POOL_STARTUP_TIMEOUT_SECONDS`). the driver's logins are
    not retried (its connect guard turns every failure into a ``DriverConnectError``), so no retry
    headroom is needed.

    :param config: the datasource's connection config
    :ptype config: PostgresConnectionConfig | YugabyteConnectionConfig
    :return: the budget in seconds
    :rtype: float
    """
    return max(config.pool_startup_timeout_seconds, config.connect_timeout_seconds * (config.pool_min_size + 1))


# ---------------------------------------------------------------------------
# SQL constants (DS-10-05)
# ---------------------------------------------------------------------------


#: the privilege test every catalog query answers: can the datasource's own user SELECT the
#: relation. ``information_schema`` lists a table its user holds ANY privilege on (an INSERT, a
#: REFERENCES), and a least-privilege warehouse user is granted a few tables of a schema it can
#: see whole; without this the catalog carried tables every later read of which -- the coverage
#: probe, the schema tool -- raised 42501 permission denied. the catalog therefore follows the
#: grants by construction: a revoked table drops out at the next introspection, a new grant
#: comes in.
#:
#: ASKED BY OID, NEVER BY NAME. ``information_schema`` answers from the query's snapshot, but a
#: name handed to ``has_table_privilege`` is resolved against the CURRENT catalog: a relation
#: dropped or renamed while the query runs (a promote's DROP / ALTER) raised ``relation does not
#: exist`` and failed the query for every table in scope. the snapshot's ``pg_class`` row
#: carries the OID, and for an OID that no longer exists the check answers NULL -- that relation
#: is simply left out (``tests/integration/test_asyncpg_driver_live.py`` drops one mid-read).
#:
#: AND THE SCHEMA'S USAGE. a SELECT grant on a table in a schema the user has no USAGE on still
#: answers true, and ``information_schema`` lists that table, but every read of it raises 42501;
#: so the table counts only with its schema's USAGE (asked by the namespace's OID, which never
#: raises). Redshift's check raises outright there instead (see its driver's ``_SELECTABLE``).
#:
#: the answer is a column (``selectable``: true, false, or NULL for vanished), not a WHERE
#: filter, so the driver can say which relations it left out for want of a grant
#: (:func:`~threetears.datasources.drivers.base.log_unselectable_relations`).
_SELECTABLE = (
    "(has_schema_privilege(current_user, rel.relnamespace, 'USAGE') "
    "AND has_table_privilege(current_user, rel.oid, 'SELECT'))"
)

#: the snapshot's ``pg_class`` row behind an ``information_schema`` row aliased ``src``
_RELATION_JOIN = (
    "JOIN pg_catalog.pg_namespace AS nsp ON nsp.nspname = src.table_schema\n"
    "JOIN pg_catalog.pg_class AS rel ON rel.relnamespace = nsp.oid AND rel.relname = src.table_name"
)


#: list tables visible inside the schema allow-list, each with whether the user can SELECT it.
#:
#: originally migrated verbatim from Hub's
#: ``aibots.hub.datasources.schema_introspector``; the shard-13 rewire has
#: since landed and the introspector calls this driver directly instead of
#: embedding its own copy of the SQL.
_POSTGRES_TABLES_SQL = f"""
SELECT src.table_schema, src.table_name, {_SELECTABLE} AS selectable
FROM information_schema.tables AS src
{_RELATION_JOIN}
WHERE src.table_schema::text = ANY($1::text[])
AND src.table_type = 'BASE TABLE'
ORDER BY src.table_schema, src.table_name
""".strip()


#: list columns for every table in the schema allow-list.
#:
#: ``is_nullable`` is the raw warehouse string (``'YES'`` / ``'NO'``);
#: the :class:`ColumnRow` TypedDict pins it that way so the Tier-2 hash
#: stays byte-equivalent with the warehouse-side MD5 (see
#: :data:`_POSTGRES_TABLE_HASHES_SQL`).
_POSTGRES_COLUMNS_SQL = f"""
SELECT src.table_schema, src.table_name, src.column_name, src.data_type, src.is_nullable, src.ordinal_position,
       {_SELECTABLE} AS selectable
FROM information_schema.columns AS src
{_RELATION_JOIN}
WHERE src.table_schema::text = ANY($1::text[])
ORDER BY src.table_schema, src.table_name, src.ordinal_position
""".strip()


#: per-table MD5 over the column shape (Tier-2 change-probe).
#:
#: byte-for-byte the payload
#: :func:`threetears.datasources.introspection.column_hash_payload`
#: describes and :func:`~threetears.datasources.introspection.compute_column_hash`
#: hashes; ``TestTier2HashEquivalence`` in
#: ``tests/integration/test_asyncpg_driver_live.py`` checks the two
#: against a real engine. swapping the COALESCE for an alternative null
#: handling silently breaks the Tier-2 probe -- DO NOT change without
#: updating the python helper in lockstep.
#: Per-column pre-hash before the aggregate. PostgreSQL's STRING_AGG has no
#: 65535-byte ceiling, so this is not needed HERE -- it is needed for the
#: formula to stay byte-identical to the Redshift driver and to
#: ``column_hash_payload``, which had to change because Redshift's LISTAGG
#: does. All three move together or none of them do.
_POSTGRES_TABLE_HASHES_SQL = """
SELECT table_schema, table_name,
       MD5(STRING_AGG(MD5(column_name || ':' || data_type || ':' || COALESCE(is_nullable, '')), ',' ORDER BY ordinal_position)) AS column_hash
FROM information_schema.columns
WHERE table_schema::text = ANY($1::text[])
GROUP BY table_schema, table_name
ORDER BY table_schema, table_name
""".strip()


#: what :meth:`AsyncpgDriver.table_hashes` runs: :data:`_POSTGRES_TABLE_HASHES_SQL`, unchanged, as a
#: subquery, each hashed table joined to its snapshot ``pg_class`` row and answered with
#: :data:`_SELECTABLE`. the privilege check composes AROUND the formula's one owner rather than
#: restating it (``tests/enforcement/test_hash_formula_has_two_owners.py``), so the hash stays
#: whatever that constant says, over the same rows. one statement, so the formula and the check
#: read one snapshot.
_POSTGRES_SELECTABLE_TABLE_HASHES_SQL = f"""
SELECT src.table_schema, src.table_name, src.column_hash, {_SELECTABLE} AS selectable
FROM (
{_POSTGRES_TABLE_HASHES_SQL}
) AS src
{_RELATION_JOIN}
ORDER BY src.table_schema, src.table_name
""".strip()


#: cheapest possible round-trip for :meth:`AsyncpgDriver.test_connection`.
_PING_SQL = "SELECT 1"


# ---------------------------------------------------------------------------
# Exception types (DS-10-11)
# ---------------------------------------------------------------------------


class DriverQueryError(Exception):
    """raised when a query fails for non-cancellation reasons.

    cancellation propagates via :class:`asyncio.CancelledError`
    (subclassed by :class:`DriverCancellationError`); all other
    backend failures are wrapped in this type. the message MUST NOT
    carry credentials -- if a future contributor wants to include
    SQL in the message, scrub bind-parameter values first.
    """


class DriverCancellationError(asyncio.CancelledError):
    """asyncpg-specific cancellation marker.

    subclass of :class:`asyncio.CancelledError` so existing
    ``except asyncio.CancelledError`` handlers still catch it. lets
    callers that want to distinguish driver-initiated cancellation
    from generic asyncio cancellation do so via ``isinstance(exc,
    DriverCancellationError)`` without breaking the propagation
    contract.
    """


# pgwire-config carriers: postgres + yugabyte share the same shape, so
# the driver accepts either. agent-internal uses a different shape
# entirely (no host/port/credentials) and is handled separately.
_PgConfig = PostgresConnectionConfig | YugabyteConnectionConfig
_AnyConfig = _PgConfig | BorrowedPoolConnectionConfig


@dataclasses.dataclass
class _Checkout:
    """one pooled connection pinned for a transaction's lifetime.

    the transaction path acquires WITHOUT the ``async with`` form, so
    the release is this driver's responsibility rather than the
    context manager's. carrying the connection, its asyncpg
    transaction handle, and whether a per-statement timeout was
    applied on one object keeps the finish path from drifting.

    :param conn: the pinned pooled connection
    :ptype conn: asyncpg.Connection
    :param transaction: the live asyncpg transaction on that connection
    :ptype transaction: Any
    :param timeout_overridden: True once a ``SET LOCAL
        statement_timeout`` has run on this checkout, so the finish
        path resets it before the connection returns to the pool
    :ptype timeout_overridden: bool
    """

    conn: Any
    transaction: Any
    timeout_overridden: bool = False


# ---------------------------------------------------------------------------
# Per-driver-type cancellation-fired counter (DS-10-12)
# ---------------------------------------------------------------------------


def _get_cancellation_fired_counter() -> Any:
    """fetch or create the ``datasource.driver.cancellation.fired`` counter.

    backend-specific counter (not auto-emitted by :func:`observed`).
    bumped from :meth:`AsyncpgDriver._observe_cancellation`, so it ticks
    only when the cancel callback actually fires -- i.e. the awaiting
    coroutine was cancelled while a backend call was in flight -- and
    not on every method invocation.

    :return: OTel Counter instrument (or None if OTel not available)
    :rtype: Any
    """
    result: Any = None
    if _OTEL_METRICS:
        key = ("asyncpg", "datasource.driver.cancellation.fired")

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


# ---------------------------------------------------------------------------
# AsyncpgDriver
# ---------------------------------------------------------------------------


#: how long a query waits for a connection of a pool it borrows from its host (the hub's L3 pool, for
#: an ``agent_internal`` datasource) before it gives up with a timeout: well under a datasource
#: client's deadline, so nothing runs after its caller stopped waiting
BORROWED_POOL_ACQUIRE_TIMEOUT_SECONDS: Final = 5.0


#: the declared Postgres types whose text a datasource rail carries for a value JSON cannot (a timestamp, a date,
#: a UUID, a decimal), and which asyncpg refuses as text: a page's last key comes back as a parameter in that form.
#: Postgres casts each from text itself (``$n::text::type``), so a value means what Postgres's own text cast makes
#: of it, the session's time zone included
_CAST_FROM_TEXT: Final[frozenset[str]] = frozenset(
    {
        "timestamp",
        "timestamptz",
        "date",
        "time",
        "timetz",
        "interval",
        "uuid",
        "numeric",
        "int2",
        "int4",
        "int8",
        "float4",
        "float8",
        "bool",
    }
)

#: the statements whose refused text parameters were bound as their declared types, most recent last: each is
#: logged once while it is among the last :data:`_RETRIED_SHAPES_KEPT`, so the record stays bounded. A read-only map in
#: least-recently-used order, replaced whole (frozen_state.with_newest), never changed in place
_RETRIED_SHAPES: Mapping[str, None] = EMPTY
_RETRIED_SHAPES_KEPT: Final = 1024

_BoundT = TypeVar("_BoundT")


def _refused_bind(exc: BaseException) -> bool:
    """whether ``exc`` is asyncpg's own refusal to encode a parameter, raised before the statement is sent.

    asyncpg raises that refusal as a bare ``DataError`` caused by its codec's error. A server's data error -- a
    division by zero, a bad value the server parsed -- is a subclass, or carries the server's own fields, and is
    never one: the statement ran, and running it again could run it twice.

    :param exc: what a statement raised
    :ptype exc: BaseException
    :return: True only for the client-side bind refusal
    :rtype: bool
    """
    return (
        type(exc) is asyncpg.exceptions.DataError
        and exc.__cause__ is not None
        and getattr(exc, "server_source_function", None) is None
    )


async def _as_declared(conn: Any, sql: str, params: Sequence[Any]) -> tuple[Any, ...] | None:
    """``params`` with each text value cast by Postgres to the type it declares for its placeholder.

    The casts run in one statement inside a savepoint (or a transaction of their own), so text that is no value
    of its type rolls back cleanly and leaves a caller's transaction as it was.

    :param conn: the connection the statement runs on
    :ptype conn: Any
    :param sql: the statement, ``$N`` placeholders
    :ptype sql: str
    :param params: its parameters
    :ptype params: Sequence[Any]
    :return: the converted parameters; ``None`` when no text value has a type to convert to, or one is no value
        of its type (the caller's own refusal then stands)
    :rtype: tuple[Any, ...] | None
    """
    statement = await conn.prepare(sql)
    casts = [
        (index, declared.name)
        for index, (value, declared) in enumerate(zip(params, statement.get_parameters(), strict=False))
        if isinstance(value, str) and declared.name in _CAST_FROM_TEXT
    ]
    if not casts:
        return None
    # the type names are this module's own allowlist, so the cast list is no caller's text
    select = ", ".join(f"${position}::text::{name}" for position, (_, name) in enumerate(casts, start=1))
    try:
        async with conn.transaction():
            row = await conn.fetchrow(f"SELECT {select}", *(params[index] for index, _ in casts))
    except asyncpg.exceptions.DataError:
        # NOSILENT: not this type's text; the caller re-raises the driver's own refusal of it
        return None
    converted = list(params)
    for position, (index, _) in enumerate(casts):
        converted[index] = row[position]
    return tuple(converted)


def _note_typed_retry(sql: str) -> None:
    """say, once per statement, that its refused text parameters were bound as their declared types.

    :param sql: the statement
    :ptype sql: str
    :return: nothing
    :rtype: None
    """
    global _RETRIED_SHAPES
    seen = sql in _RETRIED_SHAPES
    _RETRIED_SHAPES = with_newest(_RETRIED_SHAPES, sql, None, limit=_RETRIED_SHAPES_KEPT)
    if seen:
        return
    log.info(
        "a statement's text parameters were refused and bound as their declared types; each such call pays "
        "a prepare and a cast round trip",
        extra={"extra_data": {"statement": sql[:200]}},
    )


async def bind_as_declared(
    conn: Any,
    sql: str,
    params: Sequence[Any],
    run: Callable[[Sequence[Any]], Awaitable[_BoundT]],
) -> _BoundT:
    """run a statement; when asyncpg refuses a text parameter, once more with each cast to its declared type.

    The one place a text value meets a typed placeholder on asyncpg: every :class:`AsyncpgDriver` path binds through
    it, and so may a caller holding a raw connection (a test's rail, say) that hands a page's last key back as text --
    ``2026-11-04 05:33:12`` for a timestamp, ``7`` for an integer -- rather than rewriting placeholders to ``::text``.
    The statement's own declared parameter types decide (``prepare().get_parameters()``), never the caller.

    Only asyncpg's own bind refusal is retried (:func:`_refused_bind`): it is raised before the statement is
    sent, so a transaction it runs in is unharmed and the statement has not run. A server's error is raised
    as it is, and the statement never runs twice. Only a refused bind pays the extra round trips.

    :param conn: the connection
    :ptype conn: Any
    :param sql: the statement
    :ptype sql: str
    :param params: its parameters
    :ptype params: Sequence[Any]
    :param run: runs the statement with the parameters it is given
    :ptype run: Callable[[Sequence[Any]], Awaitable[_BoundT]]
    :return: what ``run`` returns
    :rtype: _BoundT
    :raises asyncpg.exceptions.DataError: when the parameters do not bind even as their declared types
    """
    try:
        return await run(params)
    except asyncpg.exceptions.DataError as exc:
        if not _refused_bind(exc):
            raise
        declared = await _as_declared(conn, sql, params)
        if declared is None:
            raise
        _note_typed_retry(sql)
        return await run(declared)


class AsyncpgDriver(Driver):
    """concrete :class:`Driver` backed by ``asyncpg.Pool``.

    construct via :func:`threetears.datasources.drivers.create_driver`
    rather than directly -- the factory wires the borrowed-pool kwarg
    for the agent-internal case.

    pool lifecycle:

    - ``__init__`` stores the config + optional ``external_pool``;
      does NOT create a pool eagerly. lazy creation lets the test
      suite construct + immediately :meth:`close` drivers without a
      backend round-trip.
    - first call to any query-emitting method calls
      :meth:`_ensure_pool` which creates the asyncpg pool (and the
      driver owns it). when ``external_pool`` is set, ``_ensure_pool``
      is a no-op and ``self._pool = self._external_pool``.
    - :meth:`close` calls ``self._pool.close()`` only when
      ``self._owns_pool`` is True (the non-borrowed path).

    :param config: per-driver connection config; postgres / yugabyte
        carry connection identity + pool sizing; agent-internal
        carries only the schema name (the pool is borrowed)
    :ptype config: PostgresConnectionConfig | YugabyteConnectionConfig | BorrowedPoolConnectionConfig
    :param external_pool: pre-existing :class:`asyncpg.Pool` to borrow.
        ONLY supplied for the AGENT_INTERNAL branch by the factory;
        external (postgres / yugabyte) callers pass None and the
        driver creates its own pool on first use
    :ptype external_pool: asyncpg.Pool | None
    :param datasource_name: human-readable name of the datasource this
        driver instance serves (``DatasourceConfig.name`` from
        agent.yaml or :class:`CapabilitySourceEntity.name` from the Hub
        admin row). surfaced as the ``datasource_name`` attribute on
        every OTel metric emitted by :func:`observed`. defaults to
        ``"unknown"`` when callers can't supply one; the Hub broker /
        tool-pod / introspector (shards 13-14) thread the name through
    :ptype datasource_name: str
    """

    def __init__(
        self,
        config: _AnyConfig,
        *,
        external_pool: asyncpg.Pool[Any] | None = None,
        datasource_name: str = "unknown",
        connect_guard: ConnectGuard | None = None,
    ) -> None:
        """capture config + optional borrowed pool. no I/O.

        :param config: per-driver connection config
        :ptype config: PostgresConnectionConfig | YugabyteConnectionConfig | BorrowedPoolConnectionConfig
        :param external_pool: pre-existing pool to borrow (agent-internal)
        :ptype external_pool: asyncpg.Pool | None
        :param datasource_name: name of the datasource this driver serves;
            surfaces on every OTel metric
        :ptype datasource_name: str
        :param connect_guard: asked before every login the owned pool makes and
            told of every refusal; ``None`` for an unguarded driver. a borrowed
            pool logs into no warehouse, so it is never consulted there
        :ptype connect_guard: ConnectGuard | None
        :return: nothing
        :rtype: None
        """
        if isinstance(config, BorrowedPoolConnectionConfig) and external_pool is None:
            raise ValueError(
                "a BorrowedPoolConnectionConfig names a pool lent by the host; pass that pool as external_pool"
            )
        self._config = config
        self._connect_guard = connect_guard
        # the one attribute that says borrowed (lent by the host) or owned; everything else derives from it
        self._external_pool = external_pool
        # a borrowed pool is the host's own, busy with its work too: wait on it a bounded time
        self._acquire_options: dict[str, Any] = (
            {} if external_pool is None else {"timeout": BORROWED_POOL_ACQUIRE_TIMEOUT_SECONDS}
        )
        # the pool is None until first use OR a borrowed pool is
        # supplied; ``_owns_pool`` distinguishes the lifecycle paths
        # so :meth:`close` knows whether to call ``pool.close()``.
        self._pool: asyncpg.Pool[Any] | None = external_pool
        self._owns_pool = external_pool is None
        # held while the owned pool is created, so concurrent first callers share one pool:
        # without it each built its own -- one login apiece with the same credential -- and
        # every pool but the last was never closed.
        self._pool_lock = asyncio.Lock()
        self._closed = False
        # read by :func:`observed` as the ``datasource_name`` attribute
        # on every emitted metric. the Hub-side caller (shards 13/14)
        # passes the name through ``create_driver``; tests pass an
        # explicit value or accept the ``"unknown"`` default.
        self._datasource_name = datasource_name

    # -------------------------------------------------------------------
    # pool lifecycle helpers
    # -------------------------------------------------------------------

    @property
    def concurrent_queries(self) -> int:
        """its own pool's ceiling; 1 for a lent pool, which the host bounds with its other borrowers.

        :return: the cap
        :rtype: int
        """
        config = self._config
        result = 1
        if self._external_pool is None and not isinstance(config, BorrowedPoolConnectionConfig):
            result = config.pool_max_size
        return result

    @property
    def borrowed_pool(self) -> Any | None:
        """the host's pool this driver borrows (agent_internal), or None when it owns its pool.

        :return: the borrowed pool
        :rtype: Any | None
        """
        return self._external_pool

    @asynccontextmanager
    async def _pool_connection(self, pool: Any) -> AsyncIterator[Any]:
        """a connection of ``pool`` for one call; a borrowed pool with none to spare is busy, not timed out.

        :param pool: the pool
        :ptype pool: asyncpg.Pool
        :return: an async context manager yielding the connection
        :rtype: AsyncIterator[Any]
        :raises DriverPoolBusyError: when a borrowed pool had no connection within the bound
        """
        async with AsyncExitStack() as stack:
            try:
                conn = await stack.enter_async_context(pool.acquire(**self._acquire_options))
            except TimeoutError as exc:
                busy = self._busy(exc)
                if busy is exc:
                    raise
                raise busy from exc
            yield conn

    def _busy(self, exc: TimeoutError) -> BaseException:
        """what a wait for a pool connection that ran out of time raises.

        :param exc: the timeout
        :ptype exc: TimeoutError
        :return: :class:`DriverPoolBusyError` for a borrowed pool, and for the driver's own pool when the pool
            names the wait as run out (nothing ran either way); any other timeout itself
        :rtype: BaseException
        """
        result: BaseException = exc
        if self._external_pool is not None:
            result = DriverPoolBusyError(
                f"the host's pool had no connection to spare within {BORROWED_POOL_ACQUIRE_TIMEOUT_SECONDS} s; "
                "nothing ran"
            )
        elif isinstance(exc, PoolAcquireTimeoutError):
            # the driver's own pool was used up: no statement ran, so a host must answer "busy, send it again" and
            # never the statement-deadline answer it gives a bare TimeoutError (a connect's own bound stays one)
            result = DriverPoolBusyError(
                f"the datasource's own pool {exc.pool_name!r} had no connection to spare within "
                f"{exc.limit_seconds:g} s ({exc.in_use} of {exc.max_size} in use); nothing ran"
            )
        return result

    async def _ensure_pool(self) -> asyncpg.Pool[Any]:
        """lazily create the asyncpg pool on first use; reject calls after close.

        borrowed-pool path (agent-internal): ``self._pool`` is already
        set in ``__init__``; this method is a no-op except for the
        closed-check.

        owned-pool path (postgres / yugabyte): the first call creates
        the asyncpg pool sized from the config's documented defaults
        via :func:`threetears.core.utils.pg_pool_kwargs.get_pg_pool_kwargs`.
        concurrent first callers wait on one creation rather than each
        building a pool.

        :return: the live :class:`asyncpg.Pool` (owned or borrowed)
        :rtype: asyncpg.Pool
        :raises RuntimeError: if the driver was previously closed
        :raises DriverConnectError: if pool creation fails (auth /
            network / DNS); message carries host/port/database but
            never the password value
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        pool = self._pool
        if pool is None:
            async with self._pool_lock:
                pool = self._pool
                if pool is None:
                    pool = await self._create_owned_pool()
                    self._pool = pool
        return pool

    async def _create_owned_pool(self) -> asyncpg.Pool[Any]:
        """build a new :class:`asyncpg.Pool` from the config.

        passes ``min_size``, ``max_size``, ``command_timeout`` read
        from the config (NOT inline literals; see DS-10-02). splats
        :func:`get_pg_pool_kwargs` for the platform-default
        ``max_inactive_connection_lifetime`` (carries the Yugabyte
        pgwire stale-connection guard).

        the pool starts through
        :func:`threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout`
        with :meth:`_connect_one` as its connect hook: each login is
        bounded at the config's ``connect_timeout_seconds``, the start at
        the budget :func:`_pool_start_budget_seconds` sizes from the
        config, and a start that fails on one of its ``min_size``
        connects closes the connections the others opened.

        the password is resolved through
        :meth:`config.resolve_password` which returns
        :class:`SecretStr`; ``.get_secret_value()`` is unwrapped at
        the LAST moment when handed to the pool start. no
        intermediate ``str`` variable holds the value -- the whole
        point of :class:`SecretStr` is the value never lives in a
        plain string that could leak via logging.

        :return: live owned pool
        :rtype: asyncpg.Pool
        :raises DriverMissingCredentialError: before any network attempt,
            when a configured ``password_ref`` resolves to nothing
        :raises DriverCredentialPausedError: before any network attempt,
            when the connect guard holds this credential refused
        :raises DriverAuthError: when the server refuses the login;
            carries its SQLSTATE and message
        :raises DriverConnectError: on any other connect failure; the
            wrapper carries host/port/database (safe to log) but never
            the password
        """
        # agent-internal MUST not reach here -- the factory passes
        # external_pool= for that case. defending against a future
        # caller that constructs the driver directly with mismatched
        # args.
        if isinstance(self._config, BorrowedPoolConnectionConfig):
            raise DriverConnectError(
                "AsyncpgDriver: AGENT_INTERNAL config requires external_pool="
                " (Hub's L3 pool); cannot open a fresh pool from agent_internal"
            )
        cfg: _PgConfig = self._config
        # SecretStr round-trip: a config with no password_ref connects with
        # none (local dev / trust-auth setups legitimately have no password);
        # one whose reference resolves to nothing is refused here, before any
        # network attempt. the value stays a SecretStr and
        # ``.get_secret_value()`` is called inside the ``create_pool`` call
        # site, so no intermediate ``str`` holds it (see DS-10-10).
        password = optional_password(cfg, datasource_name=self._datasource_name)
        #
        # search_path: when ``allowed_schemas`` is non-empty, pass the
        # value through asyncpg's ``server_settings`` connect kwarg.
        # this sends ``search_path=...`` in the pgwire STARTUP packet
        # so the value is the connection's "session default" -- which
        # means ``DISCARD ALL`` / ``RESET ALL`` (asyncpg's default
        # pool-release reset) leaves it intact instead of wiping it
        # back to ``"$user", public``. an ``init=`` cursor.execute
        # would lose the value between acquires; a ``setup=`` would
        # add a round trip on every acquire. STARTUP is the only path
        # that's both correct and zero-cost.
        search_path_value = build_search_path_value(cfg.allowed_schemas)
        server_settings = {"search_path": search_path_value} if search_path_value is not None else None
        try:
            # ``server_settings`` is accepted by asyncpg.connect (and
            # forwarded by create_pool via **connect_kwargs). only set
            # it when non-empty to avoid sending an empty dict that
            # would still trigger the startup-parameter code path.
            connect_kwargs: dict[str, Any] = {}
            if server_settings is not None:
                connect_kwargs["server_settings"] = server_settings
            # every login the pool makes -- the first ``min_size`` and each one it
            # opens later to replace a closed connection -- goes through
            # ``_connect_one``, so a credential refused mid-life is paused too.
            # the pool starts through the platform wrapper, which runs ``_connect_one``
            # inside its own hook: each login is bounded, and a start that fails on one
            # of its ``min_size`` connects closes the others instead of dropping a
            # half-built pool with their server connections still open. a
            # ``DriverConnectError`` from ``_connect_one`` is neither retried nor wrapped.
            pool = await create_pool_with_startup_timeout(
                pool_name=f"datasource_{self._datasource_name}",
                startup_timeout=_pool_start_budget_seconds(cfg),
                connect_timeout=cfg.connect_timeout_seconds,
                host=cfg.host,
                port=cfg.port,
                database=cfg.database,
                user=cfg.username,
                password=(password.get_secret_value() if password is not None else None),
                min_size=cfg.pool_min_size,
                max_size=cfg.pool_max_size,
                command_timeout=cfg.command_timeout_seconds,
                connect=self._connect_one,
                # a datasource's database is not the platform's: it gets only the settings its config names
                platform_settings=False,
                **connect_kwargs,
                **get_pg_pool_kwargs(),
            )
        except DriverConnectError:
            # ``_connect_one`` already classified it (and a guard already heard
            # of a refusal); re-wrapping would read the server's reason off our
            # own exception and lose it.
            raise
        except PoolStartupTimeoutError as exc:
            # the pool start gave up: classify by what it met, so a refused
            # login still reads as an auth error carrying the server's reason.
            # ``from None`` for the same reason as below.
            raise connect_error_from(
                f"connection failed for {cfg.host}:{cfg.port}/{cfg.database}",
                exc.__cause__ if isinstance(exc.__cause__, Exception) else exc,
                password=password,
            ) from None
        except Exception as exc:
            # break the cause chain (``from None``) so the original
            # asyncpg error -- which sometimes embeds the password
            # value in nested context -- does NOT reach loggers /
            # tracebacks via ``__cause__``. its type, and when the
            # server answered, its SQLSTATE and message, are read off
            # it first: a refused login must not read like an
            # unreachable host to a caller deciding whether to retry.
            raise connect_error_from(
                f"connection failed for {cfg.host}:{cfg.port}/{cfg.database}",
                exc,
                password=password,
            ) from None
        # the pool start can return None on edge cases; guard
        # against the typing.
        if pool is None:
            raise DriverConnectError(f"connection returned no pool for {cfg.host}:{cfg.port}/{cfg.database}")
        return pool

    async def _connect_one(self, *args: Any, **kwargs: Any) -> asyncpg.Connection[Any]:
        """open ONE pooled connection, under this datasource's connect guard.

        the pool calls this instead of :func:`asyncpg.connect` for every
        connection it makes, with the arguments it would have passed there, so
        each login is admitted by the guard first and a refusal is classified
        and recorded before it reaches the pool.

        :param args: positional connect arguments, forwarded unchanged
        :ptype args: Any
        :param kwargs: keyword connect arguments, forwarded unchanged; its
            ``password`` is read only to mask it out of a server message
        :ptype kwargs: Any
        :return: the new connection
        :rtype: asyncpg.Connection
        :raises DriverCredentialPausedError: when the guard holds this
            credential refused; no login is attempted
        :raises DriverAuthError: when the server refuses the login
        :raises DriverConnectError: on any other connect failure
        """
        raw_password = kwargs.get("password")
        password = SecretStr(raw_password) if isinstance(raw_password, str) else None
        host, port, database = kwargs.get("host"), kwargs.get("port"), kwargs.get("database")

        async def _login() -> asyncpg.Connection[Any]:
            try:
                connection: asyncpg.Connection[Any] = await asyncpg.connect(*args, **kwargs)
            except Exception as exc:
                # classified here, inside the pool, because the pool would
                # otherwise hand the raw backend exception -- which can carry the
                # password in nested context -- to whichever caller it reaches.
                raise connect_error_from(
                    f"connection failed for {host}:{port}/{database}",
                    exc,
                    password=password,
                ) from None
            return connection

        return await guarded_connect(self._connect_guard, _login)

    async def _reset_statement_timeout(self, conn: asyncpg.Connection[Any]) -> None:
        """restore the connection's session-default ``statement_timeout``.

        the per-statement override is issued as ``SET LOCAL`` inside a
        transaction, so it already unwinds when that transaction ends
        -- this is the second line of defence, for the case where the
        engine (or a future asyncpg change) degrades the scoping. it
        runs from a ``finally`` because a reset skipped on the error
        path is exactly the leak.

        the search path is unaffected: it is sent in the pgwire STARTUP
        packet, so it IS the session default that ``RESET`` restores.

        :param conn: connection whose timeout is being restored
        :ptype conn: asyncpg.Connection
        :return: nothing
        :rtype: None
        """
        try:
            await conn.execute(build_reset_statement_timeout_sql())
        except Exception as exc:  # noqa: BLE001 -- release path must not raise over the caller's result
            # asyncpg's own pool release runs ``RESET ALL``, so a failure
            # here degrades to that rather than leaking; log it anyway,
            # because a reset that keeps failing is how a leak starts.
            contain(
                exc,
                log=log,
                what="asyncpg statement_timeout reset failed on release",
                extra={"error": str(exc), "error_type": type(exc).__name__},
            )

    async def _scope_borrowed_connection(self, conn: "asyncpg.Connection[Any]") -> None:
        """scope a BORROWED connection to this datasource's schema.

        A driver that opens its own pool sends ``search_path`` in the pgwire
        STARTUP packet, which is why it survives the ``RESET ALL`` asyncpg issues
        on release. A driver that BORROWS a pool -- the ``agent_internal`` case,
        which shares the Hub's L3 pool -- never sends a startup packet, so it
        inherited the pool owner's ``search_path`` and had no scoping at all.

        The effect was that an ``agent_internal`` datasource did not route to the
        schema its own name advertises: an unqualified ``FROM users`` resolved
        against the Hub's own ``search_path`` and raised ``UndefinedTableError``,
        while the identical query fully qualified returned rows. The module
        docstring on the Hub side asserted a "per-query SET search_path" that did
        not exist anywhere in this driver; ``schema_name`` was read in exactly one
        place, to build a display string.

        ``SET`` rather than ``SET LOCAL``: ``SET LOCAL`` outside a transaction is
        a no-op with a warning, and this runs before the optional transaction the
        timeout path opens. Session-level ``SET`` is safe on a shared pool because
        ``Pool.release`` runs ``RESET ALL``, restoring the owner's startup default
        -- the same property the statement_timeout path above relies on.

        No-op when the driver owns its pool, where the startup packet already did
        this and re-issuing it every acquire would be a wasted round trip.

        :param conn: the freshly acquired connection
        :ptype conn: asyncpg.Connection
        :return: nothing
        :rtype: None
        """
        if self._external_pool is None:
            return
        schema_name = getattr(self._config, "schema_name", None)
        if not schema_name:
            return
        value = build_search_path_value([schema_name])
        if value is None:
            return
        await conn.execute(f"SET search_path TO {value}")

    async def _acquire_and_run(
        self,
        coro_fn: Callable[[asyncpg.Connection[Any]], Awaitable[Any]],
        *,
        timeout_seconds: int | None = None,
    ) -> Any:
        """acquire a connection from the pool + route the call through cancellation.


        canonical wrapper every single-statement method routes through.

        when ``timeout_seconds`` is supplied the statement runs inside
        an explicit transaction carrying ``SET LOCAL
        statement_timeout``. the transaction is not optional: ``SET
        LOCAL`` outside a transaction block is a no-op with a warning,
        so without it the override would silently do nothing and the
        statement would run on the pool's ceiling.

        the cancel callback is :meth:`_observe_cancellation`, which
        RECORDS the cancellation and stops there -- this driver issues
        no backend cancel of its own. see the module docstring's
        cancellation section for why, and for what asyncpg does instead.

        :param coro_fn: callable that takes the acquired :class:`asyncpg.Connection`
            and returns the awaitable to run
        :ptype coro_fn: Callable[[asyncpg.Connection], Awaitable[Any]]
        :param timeout_seconds: per-statement timeout override in
            seconds, or None to run on the connection's ceiling
        :ptype timeout_seconds: int | None
        :return: whatever ``coro_fn(conn)`` resolved to
        :rtype: Any
        :raises asyncio.CancelledError: propagated to the caller. the
            backend statement is NOT guaranteed to have stopped
        :raises RuntimeError: if the driver was previously closed
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        # every single-statement method routes through here, which is why the
        # borrowed-pool search_path is applied at this one point rather than at
        # each call site.
        pool = await self._ensure_pool()
        async with self._pool_connection(pool) as conn:
            await self._scope_borrowed_connection(conn)
            if timeout_seconds is None:
                result = await self._with_cancellation(
                    lambda: coro_fn(conn),
                    cancel_callback=self._observe_cancellation,
                )
            else:
                set_local_sql = build_set_local_statement_timeout_sql(timeout_seconds)
                try:
                    async with conn.transaction():
                        await conn.execute(set_local_sql)
                        result = await self._with_cancellation(
                            lambda: coro_fn(conn),
                            cancel_callback=self._observe_cancellation,
                        )
                finally:
                    await self._reset_statement_timeout(conn)
        return result

    def _observe_cancellation(self) -> None:
        """record that a cancellation reached an in-flight statement.

        this is the driver's WHOLE participation in cancellation, and
        the name says so: it observes, it does not cancel. it bumps
        :data:`datasource.driver.cancellation.fired` and returns. the
        counter is honest under that name because asyncpg's protocol
        requests the backend cancel in exactly this circumstance -- the
        query waiter being cancelled is what triggers its
        ``_request_cancel`` -- so the count is the count of
        CancelRequests fired on this driver's behalf. it is NOT a count
        of statements proven to have stopped; a postgres CancelRequest
        is advisory. full reasoning in the module docstring.

        manual emission per DS-10-12: :func:`observed` does not bump it
        for us because the per-driver semantics differ.

        :return: nothing
        :rtype: None
        """
        cancel_counter = _get_cancellation_fired_counter()
        if cancel_counter is not None:
            cancel_counter.add(1, attributes={"driver_type": "asyncpg"})

    # -------------------------------------------------------------------
    # Driver ABC: query surface
    # -------------------------------------------------------------------

    @traced
    @observed(driver_type="asyncpg")
    async def fetch(self, sql: str, *params: Any, timeout_seconds: int | None = None) -> list[dict[str, Any]]:
        """run a SELECT statement; materialize all rows in memory.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param timeout_seconds: per-statement timeout override in
            seconds, applied as ``SET LOCAL statement_timeout`` inside
            a transaction so it cannot leak to the next borrower of
            this pooled connection. None leaves the pool's
            ``command_timeout`` ceiling in force
        :ptype timeout_seconds: int | None
        :return: list of column-name -> value dicts in row order
        :rtype: list[dict[str, Any]]
        :raises asyncio.CancelledError: propagated to the caller. the
            backend statement is NOT guaranteed to have stopped
        :raises RuntimeError: if the driver was previously closed
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        :raises DriverConnectError: if the lazy pool creation fails
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        # validate BEFORE a connection leaves the pool: a bad override
        # is a caller bug, not a reason to burn a checkout.
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        # placeholder translation is a no-op for asyncpg (it uses $N
        # natively); calling the helper anyway keeps the contract
        # consistent across drivers.
        translated = translate_placeholders(sql, "asyncpg")
        records = await self._acquire_and_run(
            lambda conn: bind_as_declared(conn, translated, params, lambda bound: conn.fetch(translated, *bound)),
            timeout_seconds=timeout_seconds,
        )
        result: list[dict[str, Any]] = [dict(r) for r in records]
        return result

    @traced
    @observed(driver_type="asyncpg")
    async def fetch_at_most(
        self, sql: str, *params: Any, max_rows: int, timeout_seconds: int | None = None
    ) -> list[dict[str, Any]]:
        """run a SELECT through a server-side cursor and fetch at most ``max_rows`` rows .

        The rows past the bound are never sent: the cursor (a portal, in its own transaction) is
        asked for ``max_rows`` and closed with the transaction.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param max_rows: the most rows to fetch, at least 1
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
            raise RuntimeError("AsyncpgDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "asyncpg")

        async def _bounded(conn: Any) -> Any:
            # a cursor lives in a transaction; nested in the timeout's own one, this is a savepoint
            async with conn.transaction():
                cursor = await bind_as_declared(conn, translated, params, lambda bound: conn.cursor(translated, *bound))
                return await cursor.fetch(max_rows)

        records = await self._acquire_and_run(_bounded, timeout_seconds=timeout_seconds)
        result: list[dict[str, Any]] = [dict(r) for r in records]
        return result

    @traced
    @observed(driver_type="asyncpg")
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
        """run a SELECT through a server-side cursor, a page at a time, until its rows pass ``max_bytes``.

        The cursor (a portal in its own transaction, as :meth:`fetch_at_most` opens it) is asked for
        ``page_rows`` rows at a time; each page is turned into rows and encoded in a worker thread, never on
        the event loop, and the first row that does not fit ends the read. The rows past that page are never
        sent; the cursor closes with the transaction and the connection goes back to the pool.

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
        :raises ValueError: if a bound is out of range, or ``timeout_seconds`` is not a positive int
        :raises RuntimeError: if the driver was previously closed
        """
        budget = start_budget(max_bytes=max_bytes, encode=encode, max_rows=max_rows, page_rows=page_rows)
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "asyncpg")

        async def _paged(conn: Any) -> None:
            async with conn.transaction():
                cursor = await bind_as_declared(conn, translated, params, lambda bound: conn.cursor(translated, *bound))
                going = True
                while going:
                    wanted = budget.wanted(page_rows)
                    page = await cursor.fetch(wanted)
                    going = await asyncio.to_thread(_take_records, budget, page) and len(page) == wanted

        await self._acquire_and_run(_paged, timeout_seconds=timeout_seconds)
        return budget.result()

    @traced
    @observed(driver_type="asyncpg")
    async def fetch_arrow_at_most(
        self, sql: str, *params: Any, schema: Any, max_rows: int, timeout_seconds: int | None = None
    ) -> Any:
        """:meth:`fetch_at_most`, its records made one Arrow table on a thread, a column at a time
        (:func:`~threetears.datasources.reply_arrow.records_table`): never a dict a row, never on the event loop.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param schema: each column asked for and its Arrow type, in order
        :ptype schema: pyarrow.Schema
        :param max_rows: the most rows to fetch, at least 1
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
            raise RuntimeError("AsyncpgDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "asyncpg")

        async def _bounded(conn: Any) -> Any:
            async with conn.transaction():
                cursor = await bind_as_declared(conn, translated, params, lambda bound: conn.cursor(translated, *bound))
                return await cursor.fetch(max_rows)

        records = await self._acquire_and_run(_bounded, timeout_seconds=timeout_seconds)
        return await asyncio.to_thread(records_table, records, schema)

    @traced
    @observed(driver_type="asyncpg")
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
        """:meth:`fetch_within` as Arrow: the same cursor and pages, each page's records made Arrow on a thread and kept
        while the kept rows' buffers fit ``max_bytes`` (:class:`~threetears.datasources.reply_arrow.ArrowBudget`).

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
        :raises ValueError: if a bound is out of range, or ``timeout_seconds`` is not a positive int
        :raises RuntimeError: if the driver was previously closed
        :raises ReplyNotArrowError: when a column's values are not of its type
        """
        budget = start_arrow_budget(schema=schema, max_bytes=max_bytes, max_rows=max_rows, page_rows=page_rows)
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "asyncpg")

        async def _paged(conn: Any) -> None:
            async with conn.transaction():
                cursor = await bind_as_declared(conn, translated, params, lambda bound: conn.cursor(translated, *bound))
                going = True
                while going:
                    wanted = budget.wanted(page_rows)
                    page = await cursor.fetch(wanted)
                    going = await asyncio.to_thread(_take_arrow_records, budget, page) and len(page) == wanted

        await self._acquire_and_run(_paged, timeout_seconds=timeout_seconds)
        return budget.result()

    @traced
    @observed(driver_type="asyncpg")
    async def execute(self, sql: str, *params: Any, timeout_seconds: int | None = None) -> int | None:
        """run a DML / DDL statement; discard any returned rows.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :param timeout_seconds: per-statement timeout override in
            seconds; see :meth:`fetch`
        :ptype timeout_seconds: int | None
        :return: the rows the statement's command tag reports (``INSERT 0 5``, ``SELECT 120`` for a ``CREATE TABLE
            AS``), or ``None`` for one that reports none
        :rtype: int | None
        :raises asyncio.CancelledError: propagated to the caller. the
            backend statement is NOT guaranteed to have stopped
        :raises RuntimeError: if the driver was previously closed
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        if timeout_seconds is not None:
            build_set_local_statement_timeout_sql(timeout_seconds)
        translated = translate_placeholders(sql, "asyncpg")
        status = await self._acquire_and_run(
            lambda conn: bind_as_declared(conn, translated, params, lambda bound: conn.execute(translated, *bound)),
            timeout_seconds=timeout_seconds,
        )
        return rows_from_command_tag(status)

    # -------------------------------------------------------------------
    # Driver ABC: transaction surface (DSD-01-01 / DSD-01-02)
    # -------------------------------------------------------------------

    @traced
    async def begin(self) -> Transaction:
        """open a transaction pinned to one pooled connection.

        acquires WITHOUT the ``async with`` form, because the
        connection must stay checked out across statements until the
        caller commits or rolls back. that makes the release this
        driver's job -- :meth:`_transaction_finish` owns it, and every
        exit path routes through there.

        :return: a live transaction handle over the pinned connection
        :rtype: Transaction
        :raises RuntimeError: if the driver was previously closed
        :raises DriverConnectError: if the lazy pool creation fails
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        pool = await self._ensure_pool()
        try:
            conn = await pool.acquire(**self._acquire_options)
        except TimeoutError as exc:
            busy = self._busy(exc)
            if busy is exc:
                raise
            raise busy from exc
        try:
            # before the transaction opens: a borrowed connection carries the
            # pool owner's search_path until scoped, and SET inside the
            # transaction would roll back with it on any abort.
            await self._scope_borrowed_connection(conn)
            transaction = conn.transaction()
            await transaction.start()
        except BaseException:
            await pool.release(conn)
            raise
        checkout = _Checkout(conn=conn, transaction=transaction)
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
        """run a SELECT on the transaction's pinned connection.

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
        :raises asyncio.CancelledError: propagated to the caller. the
            backend statement is NOT guaranteed to have stopped
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        translated = translate_placeholders(sql, "asyncpg")
        await self._apply_transaction_timeout(checkout, timeout_seconds)
        records = await self._with_cancellation(
            lambda: bind_as_declared(
                checkout.conn, translated, params, lambda bound: checkout.conn.fetch(translated, *bound)
            ),
            cancel_callback=self._observe_cancellation,
        )
        result: list[dict[str, Any]] = [dict(r) for r in records]
        return result

    async def _transaction_execute(
        self,
        checkout: _Checkout,
        sql: str,
        params: tuple[Any, ...],
        timeout_seconds: int | None,
    ) -> int | None:
        """run a DML / DDL statement on the transaction's pinned connection.

        :param checkout: the pinned checkout
        :ptype checkout: _Checkout
        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional bind values
        :ptype params: tuple[Any, ...]
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | None
        :return: the rows the statement's command tag reports, or ``None``
        :rtype: int | None
        :raises asyncio.CancelledError: propagated to the caller. the
            backend statement is NOT guaranteed to have stopped
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        translated = translate_placeholders(sql, "asyncpg")
        await self._apply_transaction_timeout(checkout, timeout_seconds)
        status = await self._with_cancellation(
            lambda: bind_as_declared(
                checkout.conn, translated, params, lambda bound: checkout.conn.execute(translated, *bound)
            ),
            cancel_callback=self._observe_cancellation,
        )
        return rows_from_command_tag(status)

    async def _apply_transaction_timeout(
        self,
        checkout: _Checkout,
        timeout_seconds: int | None,
    ) -> None:
        """issue the transaction-local timeout for the next statement.

        a transaction block is already open, so ``SET LOCAL`` scopes
        correctly and unwinds with the caller's commit or rollback.

        :param checkout: the pinned checkout
        :ptype checkout: _Checkout
        :param timeout_seconds: per-statement override, or None
        :ptype timeout_seconds: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: if ``timeout_seconds`` is not a positive int
        """
        if timeout_seconds is not None:
            set_local_sql = build_set_local_statement_timeout_sql(timeout_seconds)
            checkout.timeout_overridden = True
            await checkout.conn.execute(set_local_sql)

    async def _transaction_finish(self, checkout: _Checkout, commit: bool) -> None:
        """end the transaction, reset the timeout, release the connection.

        the reset and the pool release are both in ``finally`` blocks:
        a reset skipped on the error path is the leak, and a
        connection not returned on the error path starves the pool.

        :param checkout: the pinned checkout
        :ptype checkout: _Checkout
        :param commit: True to commit, False to roll back
        :ptype commit: bool
        :return: nothing
        :rtype: None
        :raises Exception: a failing commit propagates; the connection
            is still released
        """
        pool = self._pool
        try:
            if commit:
                await checkout.transaction.commit()
            else:
                await checkout.transaction.rollback()
        finally:
            try:
                if checkout.timeout_overridden:
                    await self._reset_statement_timeout(checkout.conn)
            finally:
                if pool is not None:
                    await pool.release(checkout.conn)

    @traced
    async def fetch_iter(self, sql: str, *params: Any) -> AsyncIterator[dict[str, Any]]:
        """stream rows via asyncpg's server-side cursor.

        overrides the ABC default (which materializes via :meth:`fetch`
        then yields). server-side cursors require a transaction
        wrapper in asyncpg, hence the ``async with conn.transaction()``
        block.

        cancellation propagates naturally through the generator: if
        the caller cancels the outer task, the ``async for`` raises
        :class:`asyncio.CancelledError` inside this generator, the
        ``async with`` blocks unwind, and asyncpg closes the cursor
        + releases the connection back to the pool.

        :param sql: SQL text with ``$1``-style placeholders
        :ptype sql: str
        :param params: positional placeholder values
        :ptype params: Any
        :return: async iterator over column-name -> value dicts
        :rtype: AsyncIterator[dict[str, Any]]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        translated = translate_placeholders(sql, "asyncpg")
        pool = await self._ensure_pool()
        async with self._pool_connection(pool) as conn:
            await self._scope_borrowed_connection(conn)
            async with conn.transaction():
                # ``Connection.cursor`` returns a server-side cursor;
                # this is the WHOLE reason we override the ABC default.
                # a stream binds inside its first step: a refused bind is retried there, as the other paths
                # retry theirs, before any row was yielded
                bound: Sequence[Any] = params
                for attempt in range(2):
                    yielded = False
                    try:
                        async for record in conn.cursor(translated, *bound):
                            yielded = True
                            yield dict(record)
                        break
                    except asyncpg.exceptions.DataError as exc:
                        if yielded or attempt or not _refused_bind(exc):
                            raise
                        declared = await _as_declared(conn, translated, params)
                        if declared is None:
                            raise
                        _note_typed_retry(translated)
                        bound = declared

    # -------------------------------------------------------------------
    # Driver ABC: introspection surface
    # -------------------------------------------------------------------

    @traced
    @observed(driver_type="asyncpg")
    async def list_tables(self, schemas: list[str]) -> list[TableRow]:
        """list tables in the schema allow-list using postgres-flavored SQL.

        :param schemas: schema-name allow-list; empty list returns no rows
        :ptype schemas: list[str]
        :return: :class:`TableRow` dicts
        :rtype: list[TableRow]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        records = await self._acquire_and_run(
            lambda conn: conn.fetch(_POSTGRES_TABLES_SQL, schemas),
        )
        result: list[TableRow] = [
            TableRow(
                table_schema=r["table_schema"],
                table_name=r["table_name"],
            )
            for r in records
            if r["selectable"]
        ]
        self._log_left_out("list_tables", records)
        return result

    def _log_left_out(self, method: str, records: Any) -> None:
        """report the relations a catalog query answered ``selectable = false`` for.

        ``NULL`` is a relation dropped while the query ran, which is gone rather than ungranted.

        :param method: the catalog method that read ``records``
        :ptype method: str
        :param records: the catalog rows, each carrying ``selectable``
        :ptype records: Any
        """
        log_unselectable_relations(
            datasource_name=self._datasource_name,
            method=method,
            left_out=((r["table_schema"], r["table_name"]) for r in records if r["selectable"] is False),
        )

    @traced
    @observed(driver_type="asyncpg")
    async def list_columns(self, schemas: list[str]) -> list[ColumnRow]:
        """list columns for every table in the schema allow-list.

        ``is_nullable`` is preserved as the raw warehouse string
        (``'YES'`` / ``'NO'``) -- never normalized to bool. the
        Tier-2 hash depends on byte-equality with the warehouse-side
        MD5 (see :data:`_POSTGRES_TABLE_HASHES_SQL`).

        :param schemas: schema-name allow-list
        :ptype schemas: list[str]
        :return: :class:`ColumnRow` dicts
        :rtype: list[ColumnRow]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        records = await self._acquire_and_run(
            lambda conn: conn.fetch(_POSTGRES_COLUMNS_SQL, schemas),
        )
        result: list[ColumnRow] = [
            ColumnRow(
                table_schema=r["table_schema"],
                table_name=r["table_name"],
                column_name=r["column_name"],
                data_type=r["data_type"],
                is_nullable=r["is_nullable"],
                ordinal_position=r["ordinal_position"],
            )
            for r in records
            if r["selectable"]
        ]
        self._log_left_out("list_columns", records)
        return result

    @traced
    @observed(driver_type="asyncpg")
    async def relation_fingerprint(
        self, relation: str, key: list[str], where: Mapping[str, FilterValue] | None = None
    ) -> RelationFingerprint:
        """count and fingerprint ``relation`` over ``key``, in one statement.

        Postgres turns a hash into a summable number by casting the leading hex
        digits through ``bit(32)``: ``('x' || <8 hex chars>)::bit(32)::bigint``.
        That is the spelling this engine has, and it is why the fingerprint is a
        driver method rather than SQL a portable caller writes.

        ``SUM`` over ``bigint`` widens to ``numeric`` here, so a large relation
        cannot silently wrap -- an overflow would fingerprint two different
        relations identically, which is the one failure a change-probe must not
        have.

        :param relation: schema-qualified relation name, a TRUSTED identifier
        :ptype relation: str
        :param key: the ordering columns, TRUSTED identifiers
        :ptype key: list[str]
        :return: the relation's current row count and key digest
        :rtype: RelationFingerprint
        :raises ValueError: when ``key`` is empty
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        filters, values = build_equality_filter(where)
        # the warehouse reads the relation whole and answers one row: the fingerprint is that aggregate, by design
        sql = translate_placeholders(
            whole_read(
                postgres_fingerprint_sql(relation, key, filters),
                kind="unbounded_by_warehouse",
                reason="a client's warehouse relation fingerprinted for a change probe: it keeps no change record of ours, and the count and key digest are one aggregate the warehouse answers in one row",
                ruling="Pace 2026-11-12: unbounded_by_warehouse; coordinator 2026-11-14: a driver's fingerprint of a datasource relation takes it (our speed bar is our side, not the warehouse's)",
                proof="packages/datasources/tests/unit/test_fingerprint_reach.py::test_a_fingerprint_is_read_only_by_a_driver_over_its_datasources_warehouse_relation",
            ),
            "asyncpg",
        )
        record = await self._acquire_and_run(lambda conn: conn.fetchrow(sql, *values))
        return RelationFingerprint(row_count=int(record["row_count"]), digest=str(record["digest"]))

    @traced
    @observed(driver_type="asyncpg")
    async def relation_fingerprint_groups(
        self,
        relation: str,
        key: list[str],
        group_by: str,
        where: Mapping[str, FilterValue] | None = None,
        where_in: Mapping[str, Sequence[FilterValue]] | None = None,
    ) -> dict[str | None, RelationFingerprint]:
        """count and fingerprint every value of ``group_by`` in ``relation``, in one statement.

        Each group's digest is exactly what :meth:`relation_fingerprint` answers for its rows.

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
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        filters, values = build_filter(where, where_in)
        # the warehouse reads the relation whole and answers a row a group: the fingerprints are that aggregate
        sql = translate_placeholders(
            whole_read(
                postgres_fingerprint_sql(relation, key, filters, group_by=group_by),
                kind="unbounded_by_warehouse",
                reason="a client's warehouse relation fingerprinted for a change probe: it keeps no change record of ours, and the count and key digest are one aggregate the warehouse answers in one row",
                ruling="Pace 2026-11-12: unbounded_by_warehouse; coordinator 2026-11-14: a driver's fingerprint of a datasource relation takes it (our speed bar is our side, not the warehouse's)",
                proof="packages/datasources/tests/unit/test_fingerprint_reach.py::test_a_fingerprint_is_read_only_by_a_driver_over_its_datasources_warehouse_relation",
            ),
            "asyncpg",
        )
        records = await self._acquire_and_run(lambda conn: conn.fetch(sql, *values))
        return {
            (None if r["g"] is None else str(r["g"])): RelationFingerprint(
                row_count=int(r["row_count"]), digest=str(r["digest"])
            )
            for r in records
        }

    @traced
    @observed(driver_type="asyncpg")
    async def table_hashes(self, schemas: list[str]) -> dict[tuple[str, str], str]:
        """compute per-table MD5 over the column shape (Tier-2 change-probe).

        the warehouse-side MD5 formula in :data:`_POSTGRES_TABLE_HASHES_SQL`
        is byte-equivalent to the python-side
        :func:`~threetears.datasources.introspection.compute_column_hash`
        over the same rows. equality is the
        cross-language invariant that makes the Tier-2 probe work --
        see ``tests/integration/test_asyncpg_driver_live.py`` for the
        cross-check.

        :param schemas: schema-name allow-list
        :ptype schemas: list[str]
        :return: mapping of ``(schema, table)`` -> column-shape hex digest
        :rtype: dict[tuple[str, str], str]
        :raises RuntimeError: if the driver was previously closed
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        records = await self._acquire_and_run(
            lambda conn: conn.fetch(_POSTGRES_SELECTABLE_TABLE_HASHES_SQL, schemas),
        )
        result: dict[tuple[str, str], str] = {
            (r["table_schema"], r["table_name"]): r["column_hash"] for r in records if r["selectable"]
        }
        self._log_left_out("table_hashes", records)
        return result

    # -------------------------------------------------------------------
    # Driver ABC: lifecycle
    # -------------------------------------------------------------------

    @traced
    @observed(driver_type="asyncpg")
    async def test_connection(self) -> None:
        """cheapest possible round-trip; verifies credentials + reachability.

        wrapped in :class:`DriverConnectError` on any failure so the
        original asyncpg exception (which sometimes carries the
        password value in nested context) does not reach the caller.

        note: ``except asyncio.CancelledError`` is intentionally absent
        here. :class:`CancelledError` is rooted at :class:`BaseException`
        (Python 3.8+), so the ``except Exception`` below does not catch
        it -- cancellation propagates unchanged, by design.

        :return: nothing; raises on failure
        :rtype: None
        :raises RuntimeError: if the driver was previously closed
        :raises DriverConnectError: on any backend failure (auth /
            network / timeout); message carries host/port/database
            but never the password value
        """
        if self._closed:
            raise RuntimeError("AsyncpgDriver is closed")
        try:
            await self._acquire_and_run(
                lambda conn: conn.fetchval(_PING_SQL),
            )
        except DriverConnectError:
            # already sanitized by the pool open, and it may be the auth type a
            # caller stops retrying on: re-wrapping it would drop both that type
            # and the server's reason.
            raise
        except Exception:
            # sanitize: the wrapper carries the connection identity
            # (safe to log) but never the password. ``from None``
            # breaks the cause chain so the original asyncpg
            # exception's message can't surface via ``__cause__``.
            identity = self._connection_identity()
            raise DriverConnectError(f"connection failed for {identity}") from None

    @traced
    async def close(self) -> None:
        """release driver resources; idempotent.

        sets :attr:`_closed` first so any in-flight method that
        re-enters during close raises :class:`RuntimeError`. for the
        owned-pool path, awaits ``self._pool.close()`` once. for the
        borrowed-pool path (agent-internal), the pool is NOT closed
        -- Hub's L3 lifecycle owns it.

        idempotent: a second call returns immediately without
        re-closing the pool.

        :return: nothing
        :rtype: None
        """
        if self._closed:
            return
        self._closed = True
        if self._owns_pool and self._pool is not None:
            await self._pool.close()

    # -------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------

    def _connection_identity(self) -> str:
        """credential-free identity string for error messages.

        ``host:port/database`` for the postgres / yugabyte variants;
        ``agent_internal://<schema>`` for the borrowed-pool path
        (no host/port to surface). NEVER includes the password.

        :return: safe-to-log identity string
        :rtype: str
        """
        if isinstance(self._config, BorrowedPoolConnectionConfig):
            return f"agent_internal://{self._config.schema_name}"
        cfg: _PgConfig = self._config
        return f"{cfg.host}:{cfg.port}/{cfg.database}"


# log a module-level marker so operators can confirm from the log
# alone which driver module is loaded. DEBUG so production logging
# configurations stay quiet by default.
log.debug("threetears.datasources.drivers.asyncpg_driver module loaded")


def _take_arrow_records(budget: ArrowBudget, records: Sequence[Any]) -> bool:
    """one page of asyncpg records, made Arrow a column at a time, into the budget (run in a worker thread).

    :param budget: the read's budget
    :ptype budget: ArrowBudget
    :param records: the page's records
    :ptype records: Sequence[Any]
    :return: whether the read may go on
    :rtype: bool
    """
    return budget.take(records_table(records, budget.schema))


def _take_records(budget: RowBudget, records: Sequence[Any]) -> bool:
    """one page of asyncpg records into the budget (run in a worker thread: it encodes every row).

    :param budget: the read's budget
    :ptype budget: RowBudget
    :param records: the page's records
    :ptype records: Sequence[Any]
    :return: whether the read may go on
    :rtype: bool
    """
    return budget.take(dict(record) for record in records)
