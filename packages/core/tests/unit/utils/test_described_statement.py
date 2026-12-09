"""a described statement runs exactly as the connection's own ``execute`` / ``fetch`` / ``fetchrow`` would run it.

What these hold, with no database: asyncpg's own ``Connection`` (the hub L3 pool's class: the write ledger over the
session-settings class) over a protocol that answers at once and counts round trips. Everything above the wire is
asyncpg's and 3tears' own code; only the protocol (asyncpg's Cython ``protocol.pyx``) is stood in for, and it counts
the calls that are each one round trip: ``prepare`` (Parse, Describe, Flush), ``bind_execute`` (Parse when the
statement is unprepared, Bind, Execute, Sync) and ``query`` (a simple Query). It reports each statement's parameter
types from a table the test gives it, as the server's ParameterDescription would.

- a write described then run outside a transaction is in the writer ledger with the same record as through
  ``execute``; inside a transaction too;
- a statement naming ``search_path``, ``statement_timeout``, ``RESET`` or ``DISCARD`` leaves the session-settings
  tracker as ``execute`` leaves it, and one naming none keeps what it holds;
- a run that fails, or is cancelled, leaves both trackers as ``execute`` leaves them, and the handover never reaches a
  later statement;
- ``parameter_types`` is the Describe's answer, built only when read (describing and running build none);
- described-then-run costs ``execute``'s round trips, cache off and on, and makes no named statement with the cache
  off;
- a connection of a class that cannot take the handover is refused before anything is sent.

The same against PostgreSQL and YugabyteDB: ``tests/integration/test_described_statement_live.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import asyncpg
import pytest
from asyncpg.pool import PoolConnectionProxy
from asyncpg.types import Type

from threetears.core.utils import (
    DescribedStatement,
    WriteLedger,
    describe_statement,
    session_settings_connection_class,
    write_ledger_connection_class,
)

#: the built-in types the tests name, by OID: (name, kind)
_TYPE_NAMES: Mapping[int, tuple[str, str]] = {
    25: ("text", "scalar"),
    114: ("json", "scalar"),
    1184: ("timestamptz", "scalar"),
    3802: ("jsonb", "scalar"),
}

_INSERT = "INSERT INTO docs (id, doc) VALUES ($1, $2)"


class _State:
    """a prepared statement's state, as asyncpg's ``PreparedStatementState`` presents it to ``Connection``."""

    def __init__(self, name: str, query: str, oids: Sequence[int], record_class: type) -> None:
        self.name = name
        self.query = query
        self.oids = tuple(oids)
        self.record_class = record_class
        self.ignore_custom_codec = False
        self.closed = False
        self.prepared = True
        self.refs = 0
        #: how many times ``_get_parameters`` built the types (asyncpg builds one ``Type`` per parameter each time)
        self.types_built = 0

    def _init_types(self) -> set[int]:
        return set()

    def _init_codecs(self) -> None:
        return None

    def mark_unprepared(self) -> None:
        self.prepared = False

    def mark_closed(self) -> None:
        self.closed = True

    def attach(self) -> None:
        self.refs += 1

    def detach(self) -> None:
        self.refs -= 1

    def _get_parameters(self) -> tuple[Type, ...]:
        self.types_built += 1
        return tuple(Type(oid, *_TYPE_NAMES[oid], "pg_catalog") for oid in self.oids)


@dataclass
class _Settings:
    server_version: str = "16.4"


@dataclass
class _Protocol:
    """answers at once; counts each round trip; records each statement it prepares and runs.

    :ivar types: each statement's parameter OIDs, as the server would describe them; one not named has every
        parameter ``text``
    :ivar fail: raised by the next ``bind_execute``, once
    :ivar hold: when set, ``bind_execute`` waits on it (a statement the server has not answered)
    """

    types: Mapping[str, Sequence[int]] = field(default_factory=dict)
    status: str = "INSERT 0 1"
    rows: list[Any] = field(default_factory=list)
    fail: BaseException | None = None
    hold: asyncio.Event | None = None
    round_trips: int = 0
    prepared_names: list[str] = field(default_factory=list)
    states: list[_State] = field(default_factory=list)
    parses_at_run: int = 0
    runs: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    in_transaction: bool = False
    connected: bool = True
    running: asyncio.Event = field(default_factory=asyncio.Event)

    def get_settings(self) -> _Settings:
        return _Settings()

    def get_record_class(self) -> type:
        record: type = asyncpg.Record
        return record

    def is_connected(self) -> bool:
        return self.connected

    def is_in_transaction(self) -> bool:
        return self.in_transaction

    def _get_timeout(self, timeout: float | None) -> float | None:
        return timeout

    async def query(self, query: str, timeout: float | None) -> str:
        self.round_trips += 1
        word = query.split()[0].upper()
        if word == "BEGIN":
            self.in_transaction = True
        elif word in {"COMMIT", "ROLLBACK"}:
            self.in_transaction = False
        return word

    async def prepare(
        self, stmt_name: str, query: str, timeout: float | None, *, record_class: type, ignore_custom_codec: bool
    ) -> _State:
        self.round_trips += 1
        self.prepared_names.append(stmt_name)
        oids = self.types.get(query)
        if oids is None:
            oids = [25] * query.count("$")
        state = _State(stmt_name, query, oids, record_class)
        self.states.append(state)
        return state

    async def bind_execute(
        self, state: _State, args: Sequence[Any], portal_name: str, limit: int, return_extra: bool, timeout: Any
    ) -> Any:
        self.round_trips += 1
        if not state.prepared:
            self.parses_at_run += 1
        self.runs.append((state.query, tuple(args)))
        self.running.set()
        if self.hold is not None:
            await self.hold.wait()
        failure, self.fail = self.fail, None
        if failure is not None:
            raise failure
        rows = list(self.rows)
        return (rows, self.status.encode(), False) if return_extra else rows


class _Config(NamedTuple):
    """the four settings asyncpg's ``Connection`` reads from its client configuration."""

    command_timeout: float | None
    statement_cache_size: int
    max_cached_statement_lifetime: int
    max_cacheable_statement_size: int


class _RecordingLedger(WriteLedger):
    """the writer ledger, recording each begin and end it is asked."""

    def __init__(self) -> None:
        super().__init__(clock=lambda: 1_800_000_000.0)
        self.calls: list[tuple[str, int]] = []

    def begin(self) -> int:
        token = super().begin()
        self.calls.append(("begin", token))
        return token

    def end(self, token: int) -> None:
        self.calls.append(("end", token))
        super().end(token)


@dataclass
class _Hub:
    """one hub-pool connection over a counting protocol, and its ledger."""

    conn: asyncpg.Connection
    protocol: _Protocol
    ledger: _RecordingLedger


def _hub_connection(
    protocol: _Protocol, *, statement_cache_size: int = 0, max_cacheable_statement_size: int = 1024 * 15
) -> _Hub:
    """the hub L3 pool's connection class (write ledger over session settings) over ``protocol``.

    :param protocol: the protocol
    :ptype protocol: _Protocol
    :param statement_cache_size: asyncpg's statement cache size (the hub's is 0)
    :ptype statement_cache_size: int
    :param max_cacheable_statement_size: asyncpg's longest cacheable statement
    :ptype max_cacheable_statement_size: int
    :return: the connection and its ledger
    :rtype: _Hub
    """
    ledger = _RecordingLedger()
    connection_class = write_ledger_connection_class(
        session_settings_connection_class(search_path="platform"), ledger=ledger
    )
    config = _Config(
        command_timeout=30,
        statement_cache_size=statement_cache_size,
        max_cached_statement_lifetime=0,
        max_cacheable_statement_size=max_cacheable_statement_size,
    )
    conn: asyncpg.Connection = connection_class(
        protocol, None, asyncio.get_running_loop(), ("localhost", 5432), config, None
    )
    return _Hub(conn=conn, protocol=protocol, ledger=ledger)


@pytest.fixture
async def hubs() -> AsyncIterator[Callable[..., _Hub]]:
    """makes hub connections, each closed (its protocol disconnected) after the test."""
    made: list[_Hub] = []

    def make(protocol: _Protocol | None = None, **kwargs: int) -> _Hub:
        hub = _hub_connection(protocol if protocol is not None else _Protocol(), **kwargs)
        made.append(hub)
        return hub

    yield make
    for hub in made:
        hub.protocol.connected = False


Run = Callable[[asyncpg.Connection, str, tuple[Any, ...]], Awaitable[Any]]


async def _direct(conn: asyncpg.Connection, query: str, args: tuple[Any, ...]) -> Any:
    return await conn.execute(query, *args)


async def _described(conn: asyncpg.Connection, query: str, args: tuple[Any, ...]) -> Any:
    described = await describe_statement(conn, query)
    return await described.execute(*args)


_PATHS = pytest.mark.parametrize("run", [_direct, _described], ids=["execute", "described"])


class TestTheWriteLedger:
    """the ledger records a described write as it records the same write through ``execute``."""

    async def test_a_write_outside_a_transaction_is_recorded_as_through_execute(
        self, hubs: Callable[..., _Hub]
    ) -> None:
        """Flips if a described write outside a transaction goes unrecorded (the hub's bare jsonb insert with no
        transaction): a writer dying before its epoch advance would then be recovered from too late a window."""
        direct, described = hubs(), hubs()
        assert await _direct(direct.conn, _INSERT, ("a", "{}")) == "INSERT 0 1"
        assert await _described(described.conn, _INSERT, ("a", "{}")) == "INSERT 0 1"
        assert described.ledger.calls == direct.ledger.calls == [("begin", 1), ("end", 1)]
        assert described.ledger.watermark() == direct.ledger.watermark()
        assert described.ledger.open_writes == direct.ledger.open_writes == 0

    async def test_a_write_inside_a_transaction_is_held_by_its_begin_as_through_execute(
        self, hubs: Callable[..., _Hub]
    ) -> None:
        records = []
        for run in (_direct, _described):
            hub = hubs()
            await hub.conn.execute("BEGIN")
            await run(hub.conn, _INSERT, ("a", "{}"))
            held = hub.ledger.open_writes
            await hub.conn.execute("COMMIT")
            await hub.conn.execute("SELECT 1")
            records.append((held, list(hub.ledger.calls), hub.ledger.open_writes))
        assert records[0] == records[1]
        assert records[0][0] == 1


#: statements that name a tracked setting, or reset session state; each makes the tracker forget what it holds
_FORGETTING = [
    ("SELECT set_config('search_path', $1, false)", ("pg_catalog",)),
    ("SELECT set_config('statement_timeout', $1, false)", ("9000",)),
    ("RESET search_path", ()),
    ("DISCARD ALL", ()),
]


async def _tracker_after(hub: _Hub, run: Run, query: str, args: tuple[Any, ...]) -> tuple[str, int]:
    """what the session-settings tracker holds after ``query``: the reset it would send, and whether setting the
    ``statement_timeout`` it held costs a round trip.

    :param hub: a fresh connection
    :ptype hub: _Hub
    :param run: how ``query`` is run
    :ptype run: Run
    :param query: the statement
    :ptype query: str
    :param args: its arguments
    :ptype args: tuple[Any, ...]
    :return: the reset query, and the round trips the repeated SET cost
    :rtype: tuple[str, int]
    """
    await hub.conn.execute("SET search_path TO platform")
    await hub.conn.execute("SET statement_timeout TO 5000")
    assert hub.conn.get_reset_query() == ""
    await run(hub.conn, query, args)
    reset = hub.conn.get_reset_query()
    before = hub.protocol.round_trips
    await hub.conn.execute("SET statement_timeout TO 5000")
    return reset, hub.protocol.round_trips - before


class TestTheSessionSettingsTracker:
    """the tracker forgets on a described statement exactly when it forgets on ``execute``."""

    @pytest.mark.parametrize(
        ("query", "args"), _FORGETTING, ids=["search_path", "statement_timeout", "reset", "discard"]
    )
    async def test_a_statement_naming_session_state_is_forgotten_as_through_execute(
        self, hubs: Callable[..., _Hub], query: str, args: tuple[Any, ...]
    ) -> None:
        """Flips if a described statement that may move ``search_path`` leaves the tracker holding the old value: the
        connection would go back to the pool on another schema, and the next borrower would read the wrong tables."""
        direct = await _tracker_after(hubs(), _direct, query, args)
        described = await _tracker_after(hubs(), _described, query, args)
        assert described == direct == ("SET search_path TO platform", 1)

    async def test_a_statement_naming_none_keeps_what_the_tracker_holds(self, hubs: Callable[..., _Hub]) -> None:
        direct = await _tracker_after(hubs(), _direct, _INSERT, ("a", "{}"))
        described = await _tracker_after(hubs(), _described, _INSERT, ("a", "{}"))
        assert described == direct == ("", 0)


class TestFailureAndCancellation:
    """a run that fails or is cancelled leaves the trackers as ``execute`` leaves them."""

    @_PATHS
    async def test_a_run_the_server_refuses_ends_its_write_and_forgets(
        self, hubs: Callable[..., _Hub], run: Run
    ) -> None:
        hub = hubs()
        await hub.conn.execute("SET search_path TO platform")
        hub.protocol.fail = asyncpg.exceptions.UniqueViolationError("duplicate key value")
        with pytest.raises(asyncpg.exceptions.UniqueViolationError):
            await run(hub.conn, "SELECT set_config('search_path', $1, false)", ("x",))
        assert hub.ledger.calls == [("begin", 1), ("end", 1), ("begin", 2), ("end", 2)]
        assert hub.ledger.open_writes == 0
        assert hub.conn.get_reset_query() == "SET search_path TO platform"

    @_PATHS
    async def test_a_cancelled_run_ends_its_write_and_hands_nothing_on(
        self, hubs: Callable[..., _Hub], run: Run
    ) -> None:
        """Flips if a cancelled described run leaves its write open in the ledger (the watermark held for ever), or
        leaves its statement handed to the connection's next one."""
        hub = hubs()
        hub.protocol.hold = asyncio.Event()
        task: asyncio.Future[Any] = asyncio.ensure_future(run(hub.conn, _INSERT, ("a", "{}")))
        await hub.protocol.running.wait()
        assert hub.ledger.open_writes == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert hub.ledger.calls == [("begin", 1), ("end", 1)]
        assert hub.ledger.open_writes == 0
        hub.protocol.hold = None
        before = len(hub.protocol.prepared_names)
        await hub.conn.execute(_INSERT, "b", "{}")
        # the next statement of the same text is described again: nothing was handed on
        assert len(hub.protocol.prepared_names) == before + 1

    async def test_a_refused_describe_records_nothing_and_runs_nothing(self, hubs: Callable[..., _Hub]) -> None:
        """the Parse and Describe alone neither write nor change a setting: a statement that fails to parse is no
        write for the ledger and nothing for the tracker to forget."""
        hub = hubs()
        await hub.conn.execute("SET search_path TO platform")

        async def refuse(*args: Any, **kwargs: Any) -> _State:
            raise asyncpg.exceptions.PostgresSyntaxError("syntax error at or near")

        hub.protocol.prepare = refuse  # type: ignore[method-assign]
        with pytest.raises(asyncpg.exceptions.PostgresSyntaxError):
            await describe_statement(hub.conn, "SELECT set_config('search_path', $1, false) FROM")
        assert hub.ledger.calls == [("begin", 1), ("end", 1)]
        assert hub.conn.get_reset_query() == ""
        assert hub.protocol.runs == []


class TestParameterTypes:
    async def test_parameter_types_are_the_describes_answer(self, hubs: Callable[..., _Hub]) -> None:
        query = "INSERT INTO t (a, b, c, d) VALUES ($1, $2, $3, $4)"
        hub = hubs(_Protocol(types={query: [114, 3802, 25, 1184]}))
        described = await describe_statement(hub.conn, query)
        assert isinstance(described, DescribedStatement)
        assert described.query == query
        assert [kind.oid for kind in described.parameter_types] == [114, 3802, 25, 1184]
        assert [kind.name for kind in described.parameter_types] == ["json", "jsonb", "text", "timestamptz"]

    async def test_describing_builds_no_type_per_parameter(self, hubs: Callable[..., _Hub]) -> None:
        """the types are built only when ``parameter_types`` is read: describing a wide statement builds none."""
        query = "INSERT INTO t SELECT * FROM unnest(" + ", ".join(f"${at}" for at in range(1, 32768)) + ")"
        hub = hubs(_Protocol(types={query: [25] * 32767}))
        described = await describe_statement(hub.conn, query)
        await described.execute(*(["x"] * 32767))
        assert [state.types_built for state in hub.protocol.states] == [0]


class TestRoundTrips:
    """described-then-run costs exactly ``conn.execute(query, *args)``'s round trips."""

    @_PATHS
    async def test_with_the_cache_off_two_round_trips_and_no_named_statement(
        self, hubs: Callable[..., _Hub], run: Run
    ) -> None:
        """Flips if the run describes the statement again (three round trips), or a named statement is made (left on
        the server behind a pooler and on YugabyteDB)."""
        hub = hubs()
        for _ in range(2):
            before = hub.protocol.round_trips
            await run(hub.conn, _INSERT, ("a", "{}"))
            assert hub.protocol.round_trips - before == 2
        assert hub.protocol.prepared_names == ["", ""]
        # each run sends its Parse again with the Bind: the unnamed statement is never assumed still there
        assert hub.protocol.parses_at_run == 2

    @_PATHS
    async def test_with_the_cache_on_two_round_trips_then_one(self, hubs: Callable[..., _Hub], run: Run) -> None:
        hub = hubs(statement_cache_size=100)
        counts = []
        for _ in range(2):
            before = hub.protocol.round_trips
            await run(hub.conn, _INSERT, ("a", "{}"))
            counts.append(hub.protocol.round_trips - before)
        assert counts == [2, 1]
        # one named statement, the cache's own, as execute makes
        assert len(hub.protocol.prepared_names) == 1
        assert hub.protocol.prepared_names[0] != ""
        assert hub.protocol.parses_at_run == 0

    @_PATHS
    async def test_with_the_cache_on_a_statement_too_long_to_cache_is_unnamed_and_parsed_again(
        self, hubs: Callable[..., _Hub], run: Run
    ) -> None:
        hub = hubs(statement_cache_size=100, max_cacheable_statement_size=10)
        before = hub.protocol.round_trips
        await run(hub.conn, _INSERT, ("a", "{}"))
        assert hub.protocol.round_trips - before == 2
        assert hub.protocol.prepared_names == [""]

    @pytest.mark.parametrize("method", ["fetch", "fetchrow"])
    async def test_a_described_read_costs_what_the_connections_own_read_costs(
        self, hubs: Callable[..., _Hub], method: str
    ) -> None:
        query = "SELECT doc FROM docs WHERE id = $1"
        direct, described = hubs(_Protocol(rows=["row"])), hubs(_Protocol(rows=["row"]))
        answered = await getattr(direct.conn, method)(query, "a")
        statement = await describe_statement(described.conn, query)
        assert await getattr(statement, method)("a") == answered
        assert described.protocol.round_trips == direct.protocol.round_trips == 2
        assert described.ledger.calls == direct.ledger.calls


class TestWhatItRuns:
    async def test_a_pool_proxy_is_described_and_run_through(self, hubs: Callable[..., _Hub]) -> None:
        hub = hubs()
        proxy = PoolConnectionProxy(None, hub.conn)
        described = await describe_statement(proxy, _INSERT)
        assert await described.execute("a", "{}") == "INSERT 0 1"
        assert hub.ledger.calls == [("begin", 1), ("end", 1)]
        assert hub.protocol.round_trips == 2

    async def test_a_plain_asyncpg_connection_is_refused_before_anything_is_sent(self) -> None:
        protocol = _Protocol()
        config = _Config(30, 0, 0, 1024)
        conn = asyncpg.Connection(protocol, None, asyncio.get_running_loop(), ("localhost", 5432), config, None)
        try:
            with pytest.raises(TypeError, match="write_ledger_connection_class"):
                await describe_statement(conn, _INSERT)
            assert protocol.round_trips == 0
        finally:
            protocol.connected = False

    async def test_a_closed_connection_is_refused(self, hubs: Callable[..., _Hub]) -> None:
        hub = hubs()
        hub.protocol.connected = False
        with pytest.raises(asyncpg.InterfaceError):
            await describe_statement(hub.conn, _INSERT)
        assert hub.protocol.round_trips == 0
