"""An ``l3.tx.copy`` request's rows as Arrow, sent only to a hub that announces it reads them.

What the pod sends is the contract the hub's broker implements (its ``test_copy_arrow`` holds the other half: the
``COPY`` bytes of an Arrow request are those of the JSON request of the same rows). Pinned here:

- to a hub whose ``tx.begin`` reply says ``copy_arrow``, the request is the magic, the envelope (the JSON request's
  fields but its rows, the rows' digest and their JSON columns) and the rows' IPC stream, whose values are those
  the JSON request carries, value for value and kind for kind;
- to a hub that does not, and for rows that as Arrow pass the request's budget, the JSON request exactly as before;
- a proof over the envelope verifies at the door and covers the rows through their digest;
- the rows are laid out on a thread, never the event loop.
"""

from __future__ import annotations

import array
import asyncio
import gc
import itertools
import json
import math
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pyarrow as pa
import pytest
from prometheus_client import REGISTRY
from threetears.nats import Subject

from threetears.core.backends import arrow_copy, nats_proxy
from threetears.core.backends.arrow_copy import (
    COPY_ARROW_FIELD,
    JSON_COLUMNS_FIELD,
    ROWS_DIGEST_FIELD,
    copy_rows_arrow,
    rows_digest,
    split_copy_request,
)
from threetears.core.backends.broker_generation import STAMPS_EPOCH_FIELD
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.schema_sql import json_default, transport_param
from threetears.core.loop_turns import LoopTurns
from threetears.core.security import (
    PopKey,
    build_jwks,
    generate_signing_keypair,
    jwk_thumbprint,
    sign_identity_token,
    verify_door_request,
)
from threetears.core.security.identity_token import IdentityClaims
from threetears.core.testing.loop_lateness import (
    MEASURE_ATTEMPTS,
    HostTicker,
    Tick,
    added_lateness,
    hold_the_loop,
    latest,
    quietly,
    ticks_while,
    trusted,
)

_TX_ID = "019d9a00-0000-7000-8000-0000000000aa"
_HUB, _HUB_PUB = generate_signing_keypair()
_JWKS = build_jwks({"hub-1": _HUB_PUB})
_AGENT, _AGENT_PUB = generate_signing_keypair()

_COLUMNS = ["name", "n", "big", "ratio", "flag", "id", "share", "at", "on", "blob", "doc", "tags", "mixed", "none"]


def _slow(site: str) -> int:
    """the times ``site`` took its slow path in this process (``threetears_slow_path_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_total", {"site": site}) or 0)


def _slow_rows(site: str) -> int:
    """the rows ``site`` carried through its slow path in this process (``threetears_slow_path_rows_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_rows_total", {"site": site}) or 0)


def _record(n: int) -> tuple[Any, ...]:
    """one row of the values a pod hands a copy, every kind the rail carries."""
    return (
        f'name {n} ✓ "q" \\',
        n,
        2**63 - 1 if n % 2 else 2**64,
        (-0.0, 0.0, math.nan, math.inf, n / 7)[n % 5],
        n % 2 == 0,
        UUID(int=n + 1),
        Decimal(f"{n}.50"),
        datetime(2026, 11, 4, 4, 41, 7, n, tzinfo=UTC if n % 2 else None),
        date(2026, 11, 1 + n % 8),
        bytes([n % 256, 0]),
        {"k": [1, 2.5, None], "at": datetime(2026, 1, 1, tzinfo=UTC)},
        ["a", None, n],
        (1, 2.5, "x", None)[n % 4],
        None,
    )


_RECORDS = [_record(n) for n in range(40)] + [tuple([None] * len(_COLUMNS))]


def _token() -> str:
    now = int(time.time())
    return sign_identity_token(
        IdentityClaims(
            sub="agent-1",
            customer_id="cust-1",
            sid="sid-1",
            pod_id="pod-a",
            iss="hub",
            iat=now,
            exp=now + 600,
            cnf=jwk_thumbprint(_AGENT_PUB),
        ),
        signing_key=_HUB,
        kid="hub-1",
    )


class _Hub:
    """the bus a proxy sends on: keeps each request's bytes, and answers ``tx.begin`` with ``begin``."""

    def __init__(self, begin: dict[str, Any]) -> None:
        self.raw: list[tuple[str, bytes]] = []
        self._begin = begin

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        self.raw.append((subject.path, payload))
        reply = self._begin if subject.path.endswith("tx.begin") else {"success": True, "row_count": 41}
        return json.dumps(reply).encode("utf-8")

    def proxy(self, *, proven: bool = False) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = self.request_raw
        nats.max_payload = 64 * 1024 * 1024
        token = _token()
        return NatsProxyL3Backend(
            nats_client=nats,
            namespace_prefix="test",
            agent_id="agent-1",
            identity_token=lambda: token,
            pop_key=(lambda: PopKey(_AGENT)) if proven else None,
        )

    def copy(self) -> bytes:
        [data] = [payload for subject, payload in self.raw if subject.endswith("tx.copy")]
        return data


async def _copied(begin: dict[str, Any], records: list[tuple[Any, ...]], *, proven: bool = False) -> bytes:
    hub = _Hub({"success": True, "tx_id": _TX_ID, **begin})
    async with hub.proxy(proven=proven).acquire() as conn, conn.transaction():
        assert await conn.copy_records_to_table("rows", records=records, columns=_COLUMNS) == "COPY 41"
    return hub.copy()


def _arrow_parts(data: bytes) -> tuple[dict[str, Any], bytes]:
    split = split_copy_request(data)
    assert split is not None
    envelope, offset = split
    return json.loads(bytes(envelope)), data[offset:]


def _json_rows(records: list[tuple[Any, ...]]) -> str:
    """the rows as the JSON request carries them, read back and written again: every kind and value it holds."""
    sent = json.dumps([[transport_param(value) for value in record] for record in records], default=json_default)
    return json.dumps(json.loads(sent))


async def test_a_hub_that_reads_arrow_is_sent_the_rows_the_json_request_carries_as_arrow() -> None:
    data = await _copied({COPY_ARROW_FIELD: True}, _RECORDS)
    assert split_copy_request(data) is not None
    envelope, ipc = _arrow_parts(data)
    assert set(envelope) == {
        "correlation_id", "identity_token", "tx_id", "table", "columns", ROWS_DIGEST_FIELD, JSON_COLUMNS_FIELD,
        STAMPS_EPOCH_FIELD,
    }  # fmt: skip
    assert (envelope["tx_id"], envelope["table"], envelope["columns"]) == (_TX_ID, "rows", _COLUMNS)
    assert envelope[ROWS_DIGEST_FIELD] == rows_digest(ipc)
    table = pa.ipc.open_stream(ipc).read_all()
    as_json = set(envelope[JSON_COLUMNS_FIELD])
    # an integer past 64 bits, a date, an object, an array and a mix of kinds go as their JSON text
    assert as_json == {_COLUMNS.index(name) for name in ("big", "on", "doc", "tags", "mixed")}
    assert table.schema.field("ratio").type == pa.float64()
    assert table.schema.field("n").type == pa.int64()
    columns = [
        [None if text is None else json.loads(text) for text in table.column(index).to_pylist()]
        if index in as_json
        else table.column(index).to_pylist()
        for index in range(len(_COLUMNS))
    ]
    # value for value and kind for kind (1 and 1.0, 0.0 and -0.0, NaN), as JSON writes them
    assert json.dumps([list(row) for row in zip(*columns, strict=True)]) == _json_rows(_RECORDS)


async def test_a_hub_that_does_not_announce_it_is_sent_json_as_before() -> None:
    for begin in ({}, {COPY_ARROW_FIELD: False}, {COPY_ARROW_FIELD: "yes"}):
        body = json.loads(await _copied(begin, _RECORDS))
        assert json.dumps(body["rows"]) == _json_rows(_RECORDS)


async def test_rows_that_as_arrow_pass_the_requests_budget_go_as_json() -> None:
    # nulls and small integers take more bytes as Arrow than as JSON
    records = [(None, 1) + (None,) * (len(_COLUMNS) - 2)] * 41
    budget = len(copy_rows_arrow(_COLUMNS, records).ipc) + 64 * 1024 - 1
    data = await _copied({COPY_ARROW_FIELD: True, "max_request_bytes": budget}, records)
    assert data.startswith(b"{")
    data = await _copied({COPY_ARROW_FIELD: True, "max_request_bytes": budget + 1}, records)
    assert split_copy_request(data) is not None


async def test_a_proof_over_the_envelope_verifies_at_the_door_and_names_the_rows() -> None:
    data = await _copied({COPY_ARROW_FIELD: True}, _RECORDS, proven=True)
    envelope, ipc = _arrow_parts(data)
    caller = verify_door_request(envelope, jwks=_JWKS, hub_issuer="hub", door="l3", op="tx.copy")
    assert caller.agent_id == "agent-1"
    assert envelope[ROWS_DIGEST_FIELD] == rows_digest(ipc)


async def test_the_rows_are_laid_out_on_a_thread_never_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[threading.Thread] = []

    def laid_out(columns: Any, records: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread())
        return copy_rows_arrow(columns, records, **kwargs)

    monkeypatch.setattr(nats_proxy, "copy_rows_arrow", laid_out)
    await _copied({COPY_ARROW_FIELD: True}, _RECORDS)
    assert threads and threads[0] is not threading.main_thread()


async def test_a_copy_starts_no_thread_on_the_callers_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a copy (a process's first, or the first on a new loop) starts a thread from the caller's loop: a
    thread's start waits for it to run (1-2 ms on a loaded host), so its build and framing run on the copy thread
    started at import."""
    started: list[str] = []
    start = threading.Thread.start

    def recorded(thread: threading.Thread) -> None:
        if threading.current_thread() is threading.main_thread():
            started.append(thread.name)
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", recorded)
    await _copied({COPY_ARROW_FIELD: True}, _RECORDS)
    await _copied({}, _RECORDS)
    assert started == []


class _HandingLoop:
    """the caller's loop as a build sees it, counting the turns handed to it and the turns it ran."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.handed = 0
        self.ran = 0
        self.waited: list[float] = []
        self.first_handed = threading.Event()

    def is_closed(self) -> bool:
        return self.loop.is_closed()

    def call_soon_threadsafe(self, callback: Any) -> Any:
        self.handed += 1
        posted = time.perf_counter()

        def run() -> None:
            self.ran += 1
            self.waited.append(time.perf_counter() - posted)
            callback()

        handle = self.loop.call_soon_threadsafe(run)
        self.first_handed.set()
        return handle


async def test_a_build_hands_its_turns_to_the_callers_loop_and_waits_for_each() -> None:
    """a turn is handed, not offered: the build schedules each turn on the caller's loop and goes on only once the loop
    ran it. A sleep-only turn let a build on a loaded host take the lock back before the loop's thread was scheduled,
    and the loop waited out the 5 ms switch interval turn after turn.

    The loop stays busy from the moment the build hands its first turn, not from the build's start: how long a build
    on a loaded host takes to reach that first turn is the host's, and a busy stretch timed from the start could end
    before the turn was handed (pool, brooks-nas: the first turn waited 7 ms of a 30 ms busy loop). The busy stretch
    stays well inside the build's bounded wait for a turn (50 ms), so a slow sleep cannot let the build go on."""
    loop = _HandingLoop(asyncio.get_running_loop())

    def build() -> Any:
        return copy_rows_arrow([f"c{n}" for n in range(42)], _wide_records(4_000), loop=loop)  # type: ignore[arg-type]

    building = loop.loop.run_in_executor(None, build)
    assert loop.first_handed.wait(5), "the build handed the loop no turn"
    time.sleep(0.02)  # the loop busy past the first turn's handing: the build waits for it
    handed_while_busy = loop.handed
    rows = await building
    assert rows.ipc
    assert loop.handed > 1 and loop.ran == loop.handed
    assert handed_while_busy == 1, "the build went on while its handed turn waited for the loop"
    assert loop.waited[0] >= 0.02, loop.waited


class _UnitClock:
    """times each unit of a build's work: what it runs between two looks at its turn (a slice of 128 values read or
    converted, a column's join), on the build thread's own CPU clock, in order. The units are where the code looks, so
    every build of the same rows has the same units in the same order, wherever its wall-clock turns fall. Kept in an
    ``array``, never a Python object a unit: a list of tuples here was itself enough tracked objects for the collector
    to run inside the build.

    Every collection the collector starts on the build's thread is kept as the unit it ran in (``collected``): the
    build's own garbage is its own work, and a unit holding a collection is judged at its cost in that build, never
    its floor over the builds (:func:`_own_holds`).

    :param slow_unit: a red case's unit (by position) that spends :data:`_SLOW_UNIT_SECONDS` more of the build's CPU
    :param collect_unit: a red case's unit (by position) that runs a whole collection, as a build making enough
        garbage would set one off
    """

    def __init__(self, slow_unit: int | None = None, collect_unit: int | None = None) -> None:
        self.units = array.array("d")
        self.collected = array.array("q")
        self.slow_unit = slow_unit
        self.collect_unit = collect_unit
        self.handing = False
        self.thread = threading.get_ident()
        self.began = time.thread_time()

    def collection(self, phase: str, info: dict[str, int]) -> None:
        """a :data:`gc.callbacks` entry: a collection starting on the build's thread is kept as the unit it ran in."""
        if phase == "start" and threading.get_ident() == self.thread:
            self.collected.append(len(self.units))

    def install(self, monkeypatch: pytest.MonkeyPatch, looked: Any, handed: Any) -> None:
        """time every build's turns on this clock from here on: :class:`~threetears.core.loop_turns.LoopTurns`'s
        ``take`` and ``hand`` (``looked``, ``handed``: the class's own, never an earlier clock's) wrapped."""
        clock = self

        def take(turns: LoopTurns) -> None:
            if len(clock.units) == clock.slow_unit:
                _spin(_SLOW_UNIT_SECONDS)
            if len(clock.units) == clock.collect_unit:
                gc.collect()
            clock.units.append(time.thread_time() - clock.began)
            clock.handing = True
            try:
                looked(turns)
            finally:
                clock.handing = False
            clock.began = time.thread_time()

        def hand(turns: LoopTurns) -> None:
            if not clock.handing:  # a turn the build hands itself (after the IPC write) ends a unit of its own
                clock.units.append(time.thread_time() - clock.began)
            handed(turns)
            clock.began = time.thread_time()

        monkeypatch.setattr(LoopTurns, "take", take)
        monkeypatch.setattr(LoopTurns, "hand", hand)
        self.thread = threading.get_ident()
        self.began = time.thread_time()


class _TimedLoop:
    """the caller's loop as a build sees it: each handed turn runs after the lock is let go for a moment (the loop's
    turn), and the stretch the build ran before handing it is kept as the units of ``clock`` it spans, with the build's
    step that handed it."""

    def __init__(self, clock: _UnitClock) -> None:
        self.stretches: list[tuple[int, int, str]] = []
        self.clock = clock
        self._first = 0

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, callback: Any) -> None:
        ended = len(self.clock.units)
        step = next(
            frame.name for frame in reversed(traceback.extract_stack(limit=6)) if frame.name not in _TURN_FRAMES
        )
        self.stretches.append((self._first, ended, step))
        self._first = ended
        time.sleep(0.0002)  # the loop's turn: the lock let go, as a real loop's turn lets it go
        callback()


#: the frames of the turn itself and of the fake loop, not the build's step that took it
_TURN_FRAMES = frozenset({"call_soon_threadsafe", "hand", "take"})

#: the builds of the same rows whose units' floor is each unit's own cost (:func:`_own_holds`)
_BUILDS = 3

#: the CPU a red case spends in one unit of a build, past the 1 ms a stretch may hold
_SLOW_UNIT_SECONDS = 0.0015

#: the unit a red case slows: one in the second column's read, well inside the build
_SLOW_UNIT = 600


def _spin(seconds: float) -> None:
    """spend ``seconds`` of this thread's CPU holding the interpreter lock."""
    until = time.thread_time() + seconds
    while time.thread_time() < until:
        pass


def _own_holds(
    records: list[tuple[Any, ...]],
    monkeypatch: pytest.MonkeyPatch,
    *,
    slow_in: frozenset[int] = frozenset(),
    collect_in: frozenset[int] = frozenset(),
) -> list[list[tuple[float, str]]]:
    """each of :data:`_BUILDS` builds of ``records``' stretches but the IPC write's, each as the build's own work: the
    sum of its units, each unit's cost its least over the builds (:class:`_UnitClock`), sorted. A unit a collection
    ran in, on the build's thread, is that build's own garbage work: in that build it costs what it cost there, never
    the floor, so a collection the build sets off is judged whichever build it lands in. Judged only when a spin on
    one thread ran at the host's best around the builds.

    :param slow_in: the builds (by index) that spend :data:`_SLOW_UNIT_SECONDS` more in one unit
        (:data:`_SLOW_UNIT`): a red case
    :param collect_in: the builds (by index) that run a whole collection in one unit (:data:`_SLOW_UNIT`): a red case
    """

    looked, handed = LoopTurns.take, LoopTurns.hand

    def measure() -> list[_TimedLoop]:
        builds = []
        for index in range(_BUILDS):
            clock = _UnitClock(
                _SLOW_UNIT if index in slow_in else None, _SLOW_UNIT if index in collect_in else None
            )
            clock.install(monkeypatch, looked, handed)
            loop = _TimedLoop(clock)
            gc.callbacks.append(clock.collection)
            try:
                rows = copy_rows_arrow([f"c{n}" for n in range(42)], records, loop=loop)  # type: ignore[arg-type]
            finally:
                gc.callbacks.remove(clock.collection)
            assert len(rows.ipc) > 10_000_000
            builds.append(loop)
        return builds

    # thread CPU time is still stretched by a busy sibling core or a throttled one: judged only when a spin on one
    # thread ran at the host's best around it
    builds = quietly(measure, host_may_be_late=0.020, threads=1)
    units = [loop.clock.units for loop in builds]
    assert len(units) == _BUILDS and len({len(each) for each in units}) == 1, "the builds' units differ"
    floor = array.array("d", map(min, *units))
    judged = []
    for loop in builds:
        own = array.array("d", floor)
        for unit in loop.clock.collected:
            if unit < len(own):  # a collection after the last look is in no stretch the loop waits on
                own[unit] = loop.clock.units[unit]
        written = [step for _, _, step in loop.stretches if step == "_ipc_stream"]
        holds = sorted(
            (math.fsum(own[first:ended]), step) for first, ended, step in loop.stretches if step != "_ipc_stream"
        )
        assert len(written) == 1 and len(holds) > 20
        judged.append(holds)
    return judged


@pytest.mark.loop_timing
def test_the_build_holds_the_lock_under_1_ms_between_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    """every stretch the build runs holding the interpreter lock, between two of its turns, costs its thread under
    1 ms of CPU over a 12 MB copy. On a loaded host the OS can stop the build mid-stretch, and the caller's loop is
    late by that stop only when its tick falls inside a stretch: 1 ms stretches left it 47.5 ms late at worst on a
    Linux container with every CPU busy. The one stretch ending in the IPC write is Arrow's, with the lock released
    (it hands a turn the moment it returns), and is not a hold.

    A stretch is judged by the build's own work: the sum of its units, each unit's cost its least over three
    builds of the same rows (:func:`_own_holds`), but a unit a collection ran in on the build's thread at its cost in
    that build: the build's garbage is its own work. WHY: the build thread's CPU clock is not the build's work alone.
    On brooks-nas (Linux, 12 CPUs, quiet by every probe), 100 builds: a unit converting 128 values took 0.029 ms
    at the median, 0.097 ms at p999, and once 1.100 ms, with no garbage collection and no page fault in it: the
    host's time charged to the thread, not the code's (2026-12-17; CI run 50182324992 failed this test on three
    such stretches of 1.2-1.8 ms in one build, 1 of 87 runs). The work is the same each build, so a unit the code
    makes slow is slow in all three and its floor holds it (the red case below); an interruption lands on one
    build's unit, and the others' floor leaves it out. Every stretch of every build is judged."""
    for holds in _own_holds(_wide_records(16_000), monkeypatch):
        assert holds[-1][0] < 0.001, holds[-5:]


@pytest.mark.loop_timing
def test_a_unit_slow_in_every_build_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """the red case: one unit spending 1.5 ms of the build's CPU, as the code would in every build, is a stretch
    past 1 ms in every build."""
    judged = _own_holds(_wide_records(16_000), monkeypatch, slow_in=frozenset(range(_BUILDS)))
    assert all(holds[-1][0] >= _SLOW_UNIT_SECONDS for holds in judged), [holds[-1] for holds in judged]


#: tracked objects a red case keeps alive so its whole collection costs well past 1 ms (600,000 empty lists: ~6 ms
#: on an M-series Mac, 2026-12-17)
_BALLAST = 600_000


@pytest.mark.loop_timing
def test_a_collection_the_build_sets_off_in_one_build_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """the red case for the floor: a collection on the build's thread lands in one build's unit, as the build's own
    garbage sets one off wherever the collector's count runs out, and the other builds' floor must not excuse it. The
    collection's unit is judged at its cost in that build, a stretch past 1 ms."""
    ballast: list[list[int]] = [[] for _ in range(_BALLAST)]
    judged = _own_holds(_wide_records(16_000), monkeypatch, collect_in=frozenset({1}))
    assert len(ballast) == _BALLAST
    assert judged[1][-1][0] >= 0.001, judged[1][-5:]


@pytest.mark.loop_timing
def test_one_builds_interruption_is_not_the_builds_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """the host's case: 1.5 ms charged to one unit of one build only, as the host's interruption was on
    brooks-nas, leaves every stretch of every build under 1 ms."""
    for holds in _own_holds(_wide_records(16_000), monkeypatch, slow_in=frozenset({1})):
        assert holds[-1][0] < 0.001, holds[-5:]


def test_a_request_that_is_not_one_is_not_split() -> None:
    assert split_copy_request(b'{"rows": []}') is None
    with pytest.raises(ValueError, match="past its end"):
        split_copy_request(b"L3COPYA1" + (100).to_bytes(4, "big") + b"{}")


def _wide_records(count: int) -> list[tuple[Any, ...]]:
    """rows shaped as the reports pod's candidates (42 columns: text, integers, floats, booleans, nulls), ~490 bytes."""
    return [
        tuple(
            [f"text {n % 97} of the row {column}" for column in range(26)]
            + [n * column for column in range(6)]
            + [n / 7, float(n % 11)]
            + [n % 2 == 0, None]
            + [None] * 6
        )
        for n in range(count)
    ]


#: rounds of idle, copy, idle each run: the copy judged against the idle windows either side of it, so load arriving or
#: leaving the host mid-run is seen in the windows it falls in
_ROUNDS = 4

#: how long each idle window ticks
_IDLE_SECONDS = 0.1


@dataclass
class _Round:
    """one round's measurements: the test loop's worst idle lateness either side, and its ticks during the copy."""

    before: float
    during: list[Tick]
    after: float


def _held_too_long(rounds: list[_Round], host: list[Tick]) -> str | None:
    """the first round whose copy held the caller's loop past its own idle jitter and a turn: 5 ms (CPython's switch
    interval, the most a thread waiting for the lock waits once the holder yields it) plus twice the worse of the idle
    windows either side of it -- counting only lateness the host's idle loop, ticking in its own process at the same
    moments, did not share.

    :param rounds: each round's idle lateness before and after, and its ticks during the copy
    :ptype rounds: list[_Round]
    :param host: the host loop's ticks over the whole run
    :ptype host: list[Tick]
    :return: what held too long, or None
    :rtype: str | None
    """
    for index, measured in enumerate(rounds):
        idle = max(measured.before, measured.after)
        added = added_lateness(measured.during, host)
        if added >= 0.005 + 2 * idle:
            return (
                f"round {index + 1}: a 12 MB copy's build held the caller's loop {added * 1000:.1f} ms past the "
                f"host's own idle loop ({latest(measured.during) * 1000:.1f} ms late in all; idle "
                f"{measured.before * 1000:.1f} ms before, {measured.after * 1000:.1f} ms after)"
            )
    return None


async def _copy_rounds(records: list[tuple[Any, ...]], *, during_copy: Any = None) -> tuple[list[_Round], list[Tick]]:
    """each round's idle lateness, the ticks during a copy of ``records`` (sent as Arrow), and the idle lateness
    after; with the host's idle loop ticking beside the whole run.

    :param during_copy: called on the loop as each copy starts (a red case plants its blocking here)
    """
    rounds: list[_Round] = []
    with HostTicker() as host:
        after = latest(await ticks_while(lambda: asyncio.sleep(_IDLE_SECONDS)))
        for _ in range(_ROUNDS):
            hub = _Hub({"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True})
            proxy = hub.proxy()

            async def copy(proxy: Any = proxy) -> None:
                if during_copy is not None:
                    asyncio.get_running_loop().call_soon(during_copy)
                async with proxy.acquire() as conn, conn.transaction():
                    await conn.copy_records_to_table("rows", records=records, columns=[f"c{n}" for n in range(42)])

            before = after
            during = await ticks_while(copy)
            after = latest(await ticks_while(lambda: asyncio.sleep(_IDLE_SECONDS)))
            assert split_copy_request(hub.copy()) is not None
            rounds.append(_Round(before, during, after))
    return rounds, host.ticks


#: the most the host's own idle loop may be late over a run of copies for the run to judge the code: the least a copy
#: may hold the loop (:func:`_held_too_long`'s turn, before any idle jitter)
_HOST_MAY_BE_LATE = 0.005


async def _trusted_rounds(
    records: list[tuple[Any, ...]], *, during_copy: Any = None
) -> tuple[list[_Round], list[Tick]]:
    """:func:`_copy_rounds`, retaken while the host's own idle loop was later over the copies than a copy may hold
    the loop (:func:`~threetears.core.testing.loop_lateness.trusted`: such a run says nothing about the code)."""

    def window(measured: tuple[list[_Round], list[Tick]]) -> tuple[list[Tick], list[Tick]]:
        rounds, host = measured
        return [rounds[0].during[0], rounds[-1].during[-1]], host

    return await trusted(
        lambda: _copy_rounds(records, during_copy=during_copy), window, host_may_be_late=_HOST_MAY_BE_LATE
    )


def test_a_load_spike_at_another_moment_hides_no_stall() -> None:
    """the host loop 30 ms late before the copy credits none of a 20 ms stall after it: the round is held too long."""
    host = [(0.0, 0.031), *((0.031 + n * 0.001, 0.032 + n * 0.001) for n in range(100))]
    stall = [(0.050, 0.071)]
    assert added_lateness(stall, host) == pytest.approx(0.020, abs=1e-9)
    assert _held_too_long([_Round(0.0005, stall, 0.0005)], host) is not None


@pytest.mark.loop_timing
class TestTheCallersLoopRunsWhileACopyIsBuilt:
    async def test_a_12_mb_copy_holds_the_callers_loop_no_longer_than_a_ticker_idles(self) -> None:
        """the build reads the caller's rows (Python objects) on a thread and takes turns with the loop: each 12 MB
        copy holds the loop no longer than its own idle jitter and a turn, the idle measured either side of it, past
        what the host's own idle loop was late at the same moments."""
        rounds, host = await _trusted_rounds(_wide_records(16_000))
        problem = _held_too_long(rounds, host)
        assert problem is None, problem

    async def test_the_host_baseline_ticks_through_every_copy(self) -> None:
        """the host loop's ticks span each copy with no gap past its own lateness: the baseline is taken at the
        copy's moments, never minutes away."""
        rounds, host = await _trusted_rounds(_wide_records(16_000))
        for measured in rounds:
            assert host[0][0] <= measured.during[0][0] and measured.during[-1][1] <= host[-1][1]
        assert all(later[0] - earlier[1] < 0.001 for earlier, later in itertools.pairwise(host))

    async def test_a_build_holding_the_lock_without_turns_is_caught(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """the measurement's red case: a build stretch holding the interpreter lock with no turn (one C call) fails
        the same judgement."""
        original = arrow_copy.rows_digest
        held: list[bool] = []

        def holding(ipc: Any) -> str:
            held.append(True)
            # one C call: no turn, and no switch of the lock until it returns
            sum(range(4_000_000))
            return original(ipc)

        monkeypatch.setattr(arrow_copy, "rows_digest", holding)
        rounds, host = await _trusted_rounds(_wide_records(16_000))
        # every copy of every measurement taken (a retake runs its rounds again) went through the holding build
        assert len(held) in {_ROUNDS * taken for taken in range(1, MEASURE_ATTEMPTS + 1)}, len(held)
        assert _held_too_long(rounds, host) is not None, rounds

    async def test_blocking_planted_on_the_loop_is_caught(self) -> None:
        """the second red case: 30 ms of blocking on the caller's loop itself during each copy fails the judgement;
        the host loop, in its own process, is not late for it, so it credits none of it."""
        rounds, host = await _trusted_rounds(_wide_records(16_000), during_copy=lambda: hold_the_loop(0.03))
        assert _held_too_long(rounds, host) is not None, rounds


# -- slow paths are counted (threetears.observe.slow_path) ------------------------------------------------------------


def test_a_column_arrow_lays_out_counts_no_slow_path() -> None:
    before = (_slow("arrow_copy.converted_column"), _slow("arrow_copy.json_column"))
    copy_rows_arrow(["n", "name"], [(n, f"row {n}") for n in range(10)])
    assert (_slow("arrow_copy.converted_column"), _slow("arrow_copy.json_column")) == before


def test_a_column_converted_value_by_value_or_sent_as_json_text_is_counted() -> None:
    converted, as_json = _slow("arrow_copy.converted_column"), _slow("arrow_copy.json_column")
    copy_rows_arrow(["id"], [(UUID(int=n + 1),) for n in range(10)])
    assert _slow("arrow_copy.converted_column") == converted + 1
    copy_rows_arrow(["big"], [(2**64,), (1,)])
    assert _slow("arrow_copy.json_column") == as_json + 1


async def test_a_copy_sent_as_json_is_counted_and_one_sent_as_arrow_is_not() -> None:
    site = "nats_proxy.copy_json"
    records = [(None, 1) + (None,) * (len(_COLUMNS) - 2)] * 41
    before, rows = _slow(site), _slow_rows(site)
    await _copied({COPY_ARROW_FIELD: True}, records)
    assert _slow(site) == before
    await _copied({}, records)
    assert (_slow(site), _slow_rows(site)) == (before + 1, rows + 41)
    budget = len(copy_rows_arrow(_COLUMNS, records).ipc) + 64 * 1024 - 1
    await _copied({COPY_ARROW_FIELD: True, "max_request_bytes": budget}, records)
    assert _slow(site) == before + 2


#: the copy's own slow-path sites, a column converted value by value or sent as JSON text
_COLUMN_SITES = ("arrow_copy.converted_column", "arrow_copy.json_column")

_AT = datetime(2026, 12, 10, 8, 44, 7, 123456, tzinfo=UTC)


def _fresh(value: Any) -> Any:
    """a new object equal to ``value``, never ``value`` itself: a row's own value, as a caller builds one per row."""
    if isinstance(value, datetime):
        copied: Any = datetime.fromisoformat(value.isoformat())
    elif isinstance(value, (dict, list)):
        copied = json.loads(json.dumps(value))
    else:
        copied = type(value)(str(value))
    assert copied == value and copied is not value
    return copied


@pytest.mark.parametrize(
    "value",
    [
        _AT,
        _AT.replace(tzinfo=None),
        UUID(int=7),
        Decimal("12.50"),
        {"k": [1, 2.5, None]},
        ["a", None, 3],
    ],
    ids=["aware", "naive", "uuid", "decimal", "object", "array"],
)
def test_a_column_holding_one_object_in_every_row_is_the_column_its_values_give_and_counts_no_slow_path(
    value: Any,
) -> None:
    """``save_rows`` stamps every row with one datetime object (its ``date_created`` / ``date_updated``). Converted
    once and laid out as one value repeated, the column is the one its rows converted value by value give: the same
    Arrow type, the same values, the same JSON columns. Cobalt dev: one 4-row ``save_rows`` a writer holding took the
    slow path for its two stamp columns."""
    columns = ["key", "stamp"]
    shared = [(f"k{n}", value) for n in range(300)]
    apart = [(f"k{n}", _fresh(value)) for n in range(300)]
    before = tuple(_slow(site) for site in _COLUMN_SITES)
    once = copy_rows_arrow(columns, shared)
    assert tuple(_slow(site) for site in _COLUMN_SITES) == before
    each = copy_rows_arrow(columns, apart)
    assert tuple(_slow(site) for site in _COLUMN_SITES) != before, "rows of their own values are still converted"
    assert once.json_columns == each.json_columns
    assert pa.ipc.open_stream(once.ipc).read_all().equals(pa.ipc.open_stream(each.ipc).read_all())


def test_one_object_beside_nulls_or_another_object_is_converted_as_before() -> None:
    before = _slow("arrow_copy.converted_column")
    copy_rows_arrow(["stamp"], [(_AT,), (None,), (_AT,)])
    copy_rows_arrow(["stamp"], [(_AT,), (_fresh(_AT),)])
    assert _slow("arrow_copy.converted_column") == before + 2


def test_the_slow_path_names_the_table_the_column_and_the_kinds_it_saw(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int, dict[str, str] | None]] = []

    def recorded(site: str, rows: int, why: str, *, detail: dict[str, str] | None = None) -> None:
        del why
        calls.append((site, rows, detail))

    monkeypatch.setattr(arrow_copy, "slow_path", recorded)
    copy_rows_arrow(["id", "mixed"], [(UUID(int=n + 1), (1, "a")[n % 2]) for n in range(4)], table="results")
    copy_rows_arrow(["big"], [(2**64,), (1,)])
    assert calls == [
        ("arrow_copy.converted_column", 4, {"table": "results", "column": "id", "kinds": "UUID"}),
        ("arrow_copy.converted_column", 4, {"table": "results", "column": "mixed", "kinds": "int,str"}),
        ("arrow_copy.json_column", 4, {"table": "results", "column": "mixed", "kinds": "int,str"}),
        ("arrow_copy.json_column", 2, {"table": "", "column": "big", "kinds": "int"}),
    ]


async def test_a_copy_on_the_rail_names_its_table_in_each_slow_path(monkeypatch: pytest.MonkeyPatch) -> None:
    tables: set[str] = set()

    def recorded(site: str, rows: int, why: str, *, detail: dict[str, str] | None = None) -> None:
        del site, rows, why
        assert detail is not None
        tables.add(detail["table"])

    monkeypatch.setattr(arrow_copy, "slow_path", recorded)
    await _copied({COPY_ARROW_FIELD: True}, _RECORDS)
    assert tables == {"rows"}
