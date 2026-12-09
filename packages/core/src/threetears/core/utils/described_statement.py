"""a statement's parameter types from the database's own Describe, then the statement run as the connection runs it.

**Why.** A caller that binds a value by what the database will make of it (the hub binds a json or jsonb parameter as
the text it was sent, never re-typed) must ask the database each parameter's type for this statement. asyncpg answers
with ``Connection.prepare(query).get_parameters()``, but running the ``PreparedStatement`` it returns goes straight to
the protocol (``prepared_stmt.py`` 254-272 in asyncpg 0.32.0), past the connection class's own ``execute`` and
``fetch``. On 3tears' connection classes that skips the write ledger
(:func:`~threetears.core.utils.write_ledger.write_ledger_connection_class`: a write outside a transaction goes
unrecorded) and the session-settings tracker
(:func:`~threetears.core.utils.session_settings.session_settings_connection_class`: a statement naming
``search_path`` leaves it holding a value the session may not), and on every connection it skips asyncpg's own query
loggers (the Yugabyte pool recycler's watch) and statement-cache recovery. Owner's ruling 2026-12-03: 3tears gives a
tracked way, for writes and reads with no transaction too.

**How.** :func:`describe_statement` takes the one step asyncpg's ``execute`` takes before it runs a statement with
arguments: its ``_get_statement`` (``connection.py`` 426-526), the Parse and Describe whose ParameterDescription is the
parameters' types (:attr:`DescribedStatement.parameter_type_ids`, their OIDs in one array; :attr:`~
DescribedStatement.parameter_types`, one ``asyncpg.types.Type`` each, built only when read). :meth:`DescribedStatement.execute`, :meth:`~
DescribedStatement.fetch` and :meth:`~DescribedStatement.fetchrow` then call the connection's own ``execute``,
``fetch`` and ``fetchrow`` with the same text, the described statement handed to that call's ``_get_statement``
(:class:`~threetears.core.utils._asyncpg_internals.StatementHandover`), so it is not described again. A statement run
this way therefore passes through every wrapper on the connection class -- the ledger's tracking, the settings
tracker's forgetting, asyncpg's query loggers, its exclusive section and its retry of a stale cached statement -- in
the same order and with the same behaviour on failure and cancellation as the same statement run through those
methods directly: it IS run through them. There is no second implementation of any hook.

**Round trips.** The same as ``conn.execute(query, *args)``. With ``statement_cache_size=0`` (the hub's pools) asyncpg
sends a statement with arguments as two: ``_get_statement`` prepares the unnamed statement (``connection.py`` 460-464:
``stmt_name = ''``) with a Parse, Describe and Flush (``protocol.pyx`` 139-161, ``coreproto.pyx`` 979-997), then marks
it unprepared (``connection.py`` 506-515); ``bind_execute`` sends Parse again with Bind, Execute and Sync
(``protocol.pyx`` 163-195, the Parse at 180-181; ``coreproto.pyx`` 999-1014). Described, the first is
:func:`describe_statement` and the second the run: two. No named statement is made, so none is left on the server
(behind a pooler or on YugabyteDB). With the cache on, :func:`describe_statement` finds or puts the statement in the
cache exactly as ``execute`` would (a named statement the cache owns and closes on eviction, as for ``execute``) and the
run finds it there: two round trips the first time, one after, as ``execute``. A statement past
``max_cacheable_statement_size`` is unnamed with the cache on too, and is handed over and parsed again like the
cache-off one. Proven without a database by ``tests/unit/utils/test_described_statement.py``.

**Where the hooks see it.** The Parse and Describe alone neither write nor change a session setting, so they are not
tracked: a statement that fails to parse records nothing in the ledger and forgets nothing (``execute`` would record a
write that ended at once and forget, both only conservative). Everything from the run on is the connection's own.

**What it needs.** A connection of a class built on
:class:`~threetears.core.utils._asyncpg_internals.StatementHandover`: every 3tears connection class
(``write_ledger_connection_class()``, over any base, and ``session_settings_connection_class(...)``) is. A connection
of another class is refused before anything is sent (:class:`TypeError`), never run at the cost of describing twice.
A pool's connection proxy is taken as it is: the run goes through the proxy, so a released connection refuses it.
"""

from __future__ import annotations

from array import array
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import asyncpg
from asyncpg.types import Type

from threetears.core.utils._asyncpg_internals import describe, parameter_type_ids, parameter_types

__all__ = ["DescribedStatement", "describe_statement"]

_T = TypeVar("_T")


class DescribedStatement:
    """a statement the database has described on one connection, run through that connection's own methods.

    Made by :func:`describe_statement`. Each run calls the connection's own ``execute``, ``fetch`` or ``fetchrow`` with
    the statement's text, so it is tracked, logged and bounded exactly as that call would be; the description is
    handed to the call so it is not asked again. Run it on the connection it was described on, while that connection
    is held.
    """

    __slots__ = ("_conn", "_query", "_state")

    def __init__(self, conn: Any, query: str, state: Any) -> None:
        """
        :param conn: the connection (or a pool's proxy of one) it was described on
        :ptype conn: Any
        :param query: the statement's text
        :ptype query: str
        :param state: asyncpg's statement state for it
        :ptype state: Any
        """
        self._conn = conn
        self._query = query
        self._state = state

    @property
    def parameter_type_ids(self) -> array[int]:
        """the type OID the database's Describe reported for each parameter, in order (``$1`` first), as one array.

        jsonb 3802, json 114, text 25, timestamptz 1184. Nothing is built per parameter: asyncpg's own list of OIDs is
        copied into one ``array('I')`` in C (0.10 to 0.16 ms at asyncpg's 32,767-parameter ceiling, against 7.4 to 10.7 ms
        for :attr:`parameter_types`; the numbers and the why at
        :func:`~threetears.core.utils._asyncpg_internals.parameter_type_ids`). A new array on each read.

        :return: one OID per parameter
        :rtype: array[int]
        """
        return parameter_type_ids(self._state)

    @property
    def parameter_types(self) -> tuple[Type, ...]:
        """the type the database's Describe reported for each parameter, in order (``$1`` first).

        Each an :class:`asyncpg.types.Type`, its ``oid`` the type's OID. asyncpg builds one per parameter on each read
        (7.4 to 10.7 ms of event-loop CPU at 32,767 parameters), so describing builds none: a caller that needs only the
        OIDs reads :attr:`parameter_type_ids`.

        :return: one per parameter
        :rtype: tuple[Type, ...]
        """
        return parameter_types(self._state)

    @property
    def query(self) -> str:
        """the statement's text.

        :return: it
        :rtype: str
        """
        return self._query

    async def execute(self, *args: Any, timeout: float | None = None) -> str:
        """the connection's own ``execute(query, *args, timeout=timeout)``, without describing the statement again.

        :param args: the statement's arguments
        :ptype args: Any
        :param timeout: asyncpg's timeout for the run; None for the connection's ``command_timeout``
        :ptype timeout: float | None
        :return: the command tag (``INSERT 0 1``)
        :rtype: str
        """
        status: str = await self._run(lambda: self._conn.execute(self._query, *args, timeout=timeout))
        return status

    async def fetch(self, *args: Any, timeout: float | None = None) -> list[asyncpg.Record]:
        """the connection's own ``fetch(query, *args, timeout=timeout)``, without describing the statement again.

        :param args: the statement's arguments
        :ptype args: Any
        :param timeout: asyncpg's timeout for the run; None for the connection's ``command_timeout``
        :ptype timeout: float | None
        :return: every row
        :rtype: list[asyncpg.Record]
        """
        rows: list[asyncpg.Record] = await self._run(lambda: self._conn.fetch(self._query, *args, timeout=timeout))
        return rows

    async def fetchrow(self, *args: Any, timeout: float | None = None) -> asyncpg.Record | None:
        """the connection's own ``fetchrow(query, *args, timeout=timeout)``, without describing the statement again.

        :param args: the statement's arguments
        :ptype args: Any
        :param timeout: asyncpg's timeout for the run; None for the connection's ``command_timeout``
        :ptype timeout: float | None
        :return: the first row, or None when there is none
        :rtype: asyncpg.Record | None
        """
        row: asyncpg.Record | None = await self._run(lambda: self._conn.fetchrow(self._query, *args, timeout=timeout))
        return row

    async def _run(self, call: Callable[[], Awaitable[_T]]) -> _T:
        """``call``, the described statement handed to its ``_get_statement`` when it is unnamed.

        A named statement is the statement cache's, which the call's own lookup finds. The handover is taken back
        however the call ends, so it never reaches a later statement.

        :param call: the connection's own method, called with this statement's text
        :ptype call: Callable[[], Awaitable[_T]]
        :return: what it returns
        :rtype: _T
        """
        if self._state.name:
            return await call()
        self._conn.hand_statement(self._state)
        try:
            return await call()
        finally:
            self._conn.hand_statement(None)


async def describe_statement(conn: Any, query: str, *, timeout: float | None = None) -> DescribedStatement:
    """``query`` described by the database on ``conn``: its parameters' types, and a run through ``conn``'s own methods.

    One round trip (the Parse and Describe ``conn.execute`` would send first), none when the statement cache holds the
    statement already; the run then costs what the rest of ``conn.execute`` costs, so described-then-run costs exactly
    what ``conn.execute(query, *args)`` does.

    :param conn: a connection whose class is a 3tears connection class (``write_ledger_connection_class()``,
        ``session_settings_connection_class(...)``), or a pool's proxy of one
    :ptype conn: Any
    :param query: the statement, ``$n`` placeholders
    :ptype query: str
    :param timeout: asyncpg's timeout for the Parse and Describe; None for the connection's ``command_timeout``
    :ptype timeout: float | None
    :return: the described statement
    :rtype: DescribedStatement
    :raises TypeError: when ``conn``'s class cannot take a described statement, before anything is sent
    :raises asyncpg.InterfaceError: when ``conn`` is closed
    :raises asyncpg.PostgresError: what the server answered the Parse or Describe (a syntax error, a missing table)
    """
    if not callable(getattr(conn, "hand_statement", None)):
        raise TypeError(
            f"describe_statement needs a 3tears connection class, got {type(conn).__name__}: build the pool or "
            "connection with connection_class=write_ledger_connection_class() (over any base) or "
            "session_settings_connection_class(...) from threetears.core.utils, so the described statement runs "
            "through the connection's own execute/fetch without being described twice"
        )
    if conn.is_closed():
        raise asyncpg.InterfaceError("connection is closed")
    return DescribedStatement(conn, query, await describe(conn, query, timeout))
