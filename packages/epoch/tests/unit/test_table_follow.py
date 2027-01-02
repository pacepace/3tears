"""the table follower keeps one watch per table running for as long as it is started.

A watch ends when its connection closes and fails when the bucket cannot be reached; a table left
followed with no watch has nothing to judge its mark, so a missed broadcast would never be caught.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from threetears.core.collections import CollectionRegistry
from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.epoch import (
    EpochGenerationReader,
    EpochGenerationSource,
    TableFollower,
    follow_tables,
    table_follow,
)
from threetears.nats import KvError

#: any tables: the follower knows nothing about what they hold
_TABLES = ("concepts", "playbook_entries", "groups")


async def _listening_registry() -> CollectionRegistry:
    """a registry whose invalidation listener runs, as a follower requires."""
    bus = FakeNatsClient()
    registry = CollectionRegistry()
    registry.configure(l2_client=bus, kv_key_scope="pod")
    await registry.start_invalidation_listener(bus)
    return registry


def test_a_follower_refuses_to_start_before_the_listener_runs() -> None:
    follower = TableFollower(CollectionRegistry(), object(), _TABLES)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="invalidation listener"):
        follower.start()
    assert not follower.running


class _Watches:
    """stands in for ``follow_generation_key``: each table's first watch fails, the next one ends, the third runs."""

    def __init__(self) -> None:
        self.started: dict[str, int] = {}

    async def __call__(self, registry: Any, reader: Any, table: str, *, grace: timedelta) -> None:
        count = self.started[table] = self.started.get(table, 0) + 1
        if count == 1:
            raise ConnectionError("the bucket could not be reached")
        if count == 2:
            return
        await asyncio.Event().wait()


async def test_every_table_is_followed_and_a_failed_or_ended_watch_is_started_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watches = _Watches()
    monkeypatch.setattr(table_follow, "follow_generation_key", watches)
    registry = await _listening_registry()
    follower = TableFollower(registry, object(), _TABLES, restart_delay=timedelta(milliseconds=1))  # type: ignore[arg-type]
    follower.start()
    try:
        for table in _TABLES:
            assert registry.generation_marks.follows(table)
        for _ in range(200):
            if all(watches.started.get(table) == 3 for table in _TABLES):
                break
            await asyncio.sleep(0.005)
        assert {table: watches.started.get(table) for table in _TABLES} == dict.fromkeys(_TABLES, 3)
        follower.start()  # a no-op while running
        assert all(count == 3 for count in watches.started.values())
    finally:
        await follower.stop()
    assert not follower.running
    await follower.stop()  # idempotent


class _FailingWatches:
    """every watch fails at once; records when each attempt started."""

    def __init__(self) -> None:
        self.started: list[float] = []

    async def __call__(self, registry: Any, reader: Any, table: str, *, grace: timedelta) -> None:
        self.started.append(asyncio.get_running_loop().time())
        raise ConnectionError("no grant on the epoch bucket")


async def test_a_watch_that_keeps_failing_backs_off_to_a_cap_and_reports_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watches = _FailingWatches()
    monkeypatch.setattr(table_follow, "follow_generation_key", watches)
    follower = TableFollower(
        await _listening_registry(),
        object(),  # type: ignore[arg-type]
        ("groups",),
        restart_delay=timedelta(milliseconds=10),
        max_restart_delay=timedelta(milliseconds=40),
    )
    follower.start()
    try:
        while len(watches.started) < 6:
            await asyncio.sleep(0.005)
    finally:
        await follower.stop()
    gaps = [later - earlier for earlier, later in zip(watches.started, watches.started[1:], strict=False)]
    # 10ms, 20ms, 40ms, then held at the 40ms cap. Each gap is held to its own floor rather than to a ratio of two
    # measured gaps: the first failure's logging (a cold traceback) can outlast a 10ms backoff, and a floor is exact
    # where a ratio is noise. A sleep ends early by at most one tick of the loop's clock: the loop runs a timer once it
    # is due within that resolution, which is 1 ms on some hosts (a 40 ms sleep measured 39.9 ms there, #1008).
    early = time.get_clock_info("monotonic").resolution
    assert gaps[0] >= 0.010 - early and gaps[1] >= 0.020 - early and all(gap >= 0.040 - early for gap in gaps[2:]), (
        gaps,
        early,
    )
    assert all(gap < 0.04 * 3 for gap in gaps)
    health = follower.health["groups"]
    assert health.consecutive_failures >= 5
    assert health.last_error is not None and "no grant" in health.last_error
    assert not follower.healthy
    assert not follower.watching


class _Silent:
    """a watcher on keys never written: running, pushed nothing."""

    async def watch(self, table_name: str) -> Any:
        await asyncio.Event().wait()
        yield "never"


async def test_a_watch_on_a_key_never_written_is_watching_but_not_yet_healthy() -> None:
    follower = TableFollower(await _listening_registry(), _Silent(), _TABLES)
    assert not follower.watching
    follower.start()
    try:
        await asyncio.sleep(0.02)
        assert follower.watching
        assert not follower.healthy
    finally:
        await follower.stop()
    assert not follower.watching


async def test_a_watch_on_a_change_log_not_yet_declared_is_watching_and_does_not_fail() -> None:
    """a pod starts before any write declares the log: that is a table with no epoch yet, not a failed watch."""
    reader = EpochGenerationReader(FakeNatsClient(), absent_log_poll=timedelta(milliseconds=10))
    follower = follow_tables(await _listening_registry(), reader, _TABLES)
    try:
        await asyncio.sleep(0.1)
        assert follower.watching
        assert all(health.consecutive_failures == 0 for health in follower.health.values())
    finally:
        await follower.stop()


class _OneLog(FakeNatsClient):
    """a client whose change log is the one a test holds."""

    def __init__(self, log: FakeChangeLog) -> None:
        super().__init__()
        self.log = log

    def change_log(self, name: str) -> FakeChangeLog:
        return self.log


async def _within(held: Callable[[], bool], seconds: float = 2) -> None:
    async with asyncio.timeout(seconds):
        while not held():
            await asyncio.sleep(0.005)


async def test_a_table_nobody_ever_wrote_is_followed_once_the_log_says_so_and_its_first_change_is_not_missed() -> None:
    """an empty log is a place to follow from: the first epoch after it, whose broadcast nobody heard, is applied."""
    client = _OneLog(FakeChangeLog("epoch-changes"))
    written = EpochGenerationSource(client)
    await written.start_log()
    registry = await _listening_registry()
    follower = TableFollower(
        registry,
        EpochGenerationReader(client),
        _TABLES,
        grace=timedelta(milliseconds=5),
        restart_delay=timedelta(milliseconds=5),
    )
    follower.start()
    try:
        await _within(lambda: follower.healthy)
        assert all(health.pushes == 0 for health in follower.health.values())
        first = await written.advance(_TABLES[0])
        await _within(lambda: follower.health[_TABLES[0]].pushes == 1)
        # nobody named its rows, so it cannot be applied: that it is known to be missed is what counts
        await _within(lambda: registry.behind_on(_TABLES[0]))
        assert registry.generation_marks.recorded(_TABLES[0]) != first
    finally:
        await follower.stop()


async def test_a_quiet_table_is_not_followed_while_nats_refuses_its_consumer() -> None:
    """the log can be read and the watch does not fail, and yet nothing written later would be pushed."""
    log = FakeChangeLog("epoch-changes")
    log.takes_consumers.clear()
    client = _OneLog(log)
    await EpochGenerationSource(client).start_log()
    follower = TableFollower(
        await _listening_registry(), EpochGenerationReader(client), _TABLES, restart_delay=timedelta(milliseconds=5)
    )
    follower.start()
    try:
        await asyncio.sleep(0.1)
        assert not follower.healthy
        log.takes_consumers.set()
        await _within(lambda: follower.healthy)
    finally:
        await follower.stop()


async def test_a_log_that_could_not_be_read_at_first_is_read_again_soon() -> None:
    """a pod that starts while NATS recovers does not wait out the quiet interval, which is hours."""
    log = FakeChangeLog("epoch-changes")
    client = _OneLog(log)
    await EpochGenerationSource(client).start_log()
    log.unreachable = KvError("no leader")
    follower = TableFollower(
        await _listening_registry(), EpochGenerationReader(client), _TABLES, restart_delay=timedelta(milliseconds=5)
    )
    follower.start()
    try:
        await _within(lambda: all(health.consecutive_failures for health in follower.health.values()))
        assert not follower.watching
        log.unreachable = None
        # the log stays empty, so no push ever ends the failures
        await _within(lambda: follower.healthy)
        assert follower.watching
    finally:
        await follower.stop()


async def _stale(registry: CollectionRegistry, table: str) -> list[str]:
    """what a cache derived from ``table`` holds: one answer, gone once the table is dropped."""
    held = ["an answer from before"]
    registry.register_derived_cache(
        table, on_row=lambda _message: None, on_partition=lambda _reach: None, on_table_dropped=held.clear
    )
    return held


def _following(client: _OneLog, registry: CollectionRegistry) -> TableFollower:
    """one process's follower, started."""
    follower = TableFollower(
        registry,
        EpochGenerationReader(client, absent_log_poll=timedelta(milliseconds=5)),
        _TABLES,
        grace=timedelta(milliseconds=5),
        restart_delay=timedelta(milliseconds=5),
    )
    follower.start()
    return follower


@pytest.mark.parametrize("written_after", [0, 1, 9])
@pytest.mark.parametrize("gone", ["emptied", "vanished"])
async def test_a_lost_log_needs_a_restart_which_ends_it_and_nothing_is_dropped(gone: str, written_after: int) -> None:
    """the new log's numbers pass the old mark, stay below it, or there are none yet: what was missed is unknown each
    time. The tables are kept as they are, and a process that starts again begins from the log's head."""
    log = FakeChangeLog("epoch-changes")
    client = _OneLog(log)
    written = EpochGenerationSource(client)
    await written.start_log()
    for _ in range(5):
        await written.advance_with_change(_TABLES[0], [ChangedRow(ids=["x"])])
    registry = await _listening_registry()
    held = {table: await _stale(registry, table) for table in _TABLES}
    follower = _following(client, registry)
    try:
        await _within(lambda: follower.healthy)
        assert follower.needs_restart is None
        if gone == "emptied":
            log.empty_as_it_was()
        else:
            log.vanish()
        # the broadcasts of these are heard by nobody here
        for _ in range(written_after):
            await written.advance_with_change(_TABLES[0], [ChangedRow(ids=["x"])])
        log.lose_consumers()
        await _within(lambda: follower.needs_restart is not None)
        assert all(held.values()), "a missed epoch never drops a table"
    finally:
        await follower.stop()
    assert follower.needs_restart is None, "it follows nothing any more"

    await EpochGenerationSource(client).start_log()
    again = _following(client, await _listening_registry())
    try:
        await _within(lambda: again.healthy)
        await written.advance_with_change(_TABLES[1], [ChangedRow(ids=["y"])])
        await _within(lambda: again.health[_TABLES[1]].pushes > 0)
        log.lose_consumers()
        await asyncio.sleep(0.05)
        assert again.needs_restart is None and again.healthy
    finally:
        await again.stop()


async def test_a_lost_log_is_seen_when_the_watch_loses_its_consumer_and_never_has_one_again() -> None:
    """a log that is gone takes no consumer, so waiting for one would leave the loss unseen for hours."""
    log = FakeChangeLog("epoch-changes")
    client = _OneLog(log)
    await EpochGenerationSource(client).start_log()
    follower = _following(client, await _listening_registry())
    try:
        await _within(lambda: follower.healthy)
        log.takes_consumers.clear()
        log.vanish()
        log.lose_consumers()
        await _within(lambda: follower.needs_restart is not None)
    finally:
        await follower.stop()


async def test_a_server_that_is_only_away_needs_no_restart() -> None:
    """nothing was lost: the log is read again once it answers."""
    log = FakeChangeLog("epoch-changes")
    client = _OneLog(log)
    written = EpochGenerationSource(client)
    await written.advance_with_change(_TABLES[0], [ChangedRow(ids=["x"])])
    follower = _following(client, await _listening_registry())
    try:
        await _within(lambda: follower.healthy)
        log.unreachable = KvError("no leader")
        log.lose_consumers()
        await asyncio.sleep(0.05)
        assert follower.needs_restart is None
        log.unreachable = None
        await _within(lambda: follower.healthy)
        assert follower.needs_restart is None
    finally:
        await follower.stop()


async def test_a_watch_that_lost_its_consumer_is_not_open_until_it_has_one_again() -> None:
    log = FakeChangeLog("epoch-changes")
    client = _OneLog(log)
    await EpochGenerationSource(client).start_log()
    reader = EpochGenerationReader(client)
    follower = TableFollower(await _listening_registry(), reader, _TABLES, restart_delay=timedelta(milliseconds=5))
    follower.start()
    try:
        await _within(lambda: follower.healthy)
        log.takes_consumers.clear()
        log.lose_consumers()
        await _within(lambda: not any(reader.watch_open(table) for table in _TABLES))
        log.takes_consumers.set()
        await _within(lambda: all(reader.watch_open(table) for table in _TABLES))
    finally:
        await follower.stop()


async def test_a_reader_that_cannot_say_how_far_the_log_goes_is_named_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a table nobody writes never counts as followed through one, and nothing else would say why."""
    follower = TableFollower(await _listening_registry(), _Silent(), _TABLES)
    with caplog.at_level("INFO"):
        follower.start()
    await follower.stop()
    assert any("counts as followed only once" in record.getMessage() for record in caplog.records)


class _FailsWhenTold:
    """stands in for ``follow_generation_key``: watches until told to fail, then fails every time."""

    def __init__(self) -> None:
        self.fail = asyncio.Event()

    async def __call__(self, registry: Any, reader: Any, table: str, *, grace: timedelta) -> None:
        await self.fail.wait()
        raise ConnectionError("the bucket could not be reached")


class _ClosedConnection:
    """a watcher whose connection is closed: every watch fails at once, as on a drained client."""

    closed = True

    def __init__(self) -> None:
        self.attempts = 0

    async def watch(self, table_name: str) -> Any:
        self.attempts += 1
        raise ConnectionError(f"cannot watch {table_name}: the NATS connection is closed")
        yield "never"  # pragma: no cover


async def test_a_watch_whose_connection_closed_stops_instead_of_retrying() -> None:
    """a pod's shutdown drains its client; a retry loop against it kept the process alive."""
    reader = _ClosedConnection()
    follower = TableFollower(
        await _listening_registry(),
        reader,
        ("groups",),
        restart_delay=timedelta(milliseconds=1),
    )
    follower.start()
    for _ in range(100):
        if follower.health["groups"].consecutive_failures:
            break
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.05)
    assert reader.attempts == 1
    assert not follower.watching
    await follower.stop()


class _IgnoresCancellation:
    """stands in for ``follow_generation_key`` stuck in a call that swallows cancellation, until released."""

    def __init__(self) -> None:
        self.released = asyncio.Event()

    async def __call__(self, registry: Any, reader: Any, table: str, *, grace: timedelta) -> None:
        while not self.released.is_set():
            try:
                await self.released.wait()
            except asyncio.CancelledError:
                continue
        raise asyncio.CancelledError


async def _a_stop_beside_a_watch_that_will_not_end(monkeypatch: pytest.MonkeyPatch) -> float:
    """``stop()`` (a 50 ms ``stop_timeout``) while a watch ignores its cancellation, under the test's 2 s cap: the
    follower stopped; the seconds the stop took."""
    stubborn = _IgnoresCancellation()
    monkeypatch.setattr(table_follow, "follow_generation_key", stubborn)
    follower = TableFollower(
        await _listening_registry(),
        object(),  # type: ignore[arg-type]
        ("groups",),
        stop_timeout=timedelta(milliseconds=50),
    )
    follower.start()
    await asyncio.sleep(0.01)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(follower.stop(), timeout=2)
    took = asyncio.get_running_loop().time() - started
    assert not follower.running
    stubborn.released.set()
    await asyncio.sleep(0.01)
    return took


async def test_stop_returns_within_its_bound_even_when_a_watch_will_not_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a watch that will not end holds ``stop()`` past the test's 2 s cap or leaves the follower running.
    How soon the stop returns is bounded apart, in ``test_stop_beside_a_watch_that_will_not_end_takes_under_a_second``.
    """
    await _a_stop_beside_a_watch_that_will_not_end(monkeypatch)


@pytest.mark.loop_timing
async def test_stop_beside_a_watch_that_will_not_end_takes_under_a_second(monkeypatch: pytest.MonkeyPatch) -> None:
    """the speed bound of the test above: a 50 ms ``stop_timeout`` ends the stop under 1 s. A timing, so it runs
    apart; that the stop returns at all is the test above, which every suite runs."""
    assert await _a_stop_beside_a_watch_that_will_not_end(monkeypatch) < 1


async def test_the_epoch_reader_says_when_its_client_is_closed() -> None:
    from unittest.mock import MagicMock

    from threetears.epoch import EpochGenerationReader

    client = MagicMock()
    client.is_closed = False
    reader = EpochGenerationReader(client)
    assert reader.closed is False
    client.is_closed = True
    assert reader.closed is True


async def test_the_registry_trusts_a_followed_table_only_while_its_watch_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """the scan cache has no age: it may hold a scan only while every table it read is watched."""
    scanned = ("concepts", "playbook_entries")
    watches = _FailsWhenTold()
    monkeypatch.setattr(table_follow, "follow_generation_key", watches)
    registry = await _listening_registry()
    assert not registry.tables_trusted(scanned)
    following = follow_tables(
        registry,
        object(),  # type: ignore[arg-type]
        scanned,
        restart_delay=timedelta(milliseconds=1),
    )
    try:
        assert following.running
        assert registry.tables_trusted(scanned)
        assert not registry.tables_trusted((*scanned, "role_assignments")), "not followed here"
        watches.fail.set()
        for _ in range(200):
            if not registry.tables_trusted(scanned):
                break
            await asyncio.sleep(0.005)
        assert not registry.tables_trusted(scanned)
    finally:
        await following.stop()
    assert not registry.tables_trusted(scanned)


async def test_a_second_follower_of_a_table_neither_hides_nor_withdraws_the_first() -> None:
    watches = _Silent()
    registry = await _listening_registry()
    first = follow_tables(registry, watches, ("concepts",))
    second = follow_tables(registry, watches, ("concepts",))
    try:
        assert registry.tables_trusted(("concepts",))
        await second.stop()
        assert registry.tables_trusted(("concepts",)), "the first follower still watches"
    finally:
        await first.stop()
    assert not registry.tables_trusted(("concepts",))


async def test_why_not_watching_names_each_failing_table_and_is_none_while_watching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cobalt dev, 2026-12-16: a cache withheld for a watch not running must say which table's."""
    follower = TableFollower(await _listening_registry(), _Silent(), _TABLES)
    why = follower.why_not_watching()
    assert why is not None and "not running" in why and all(table in why for table in _TABLES)
    follower.start()
    try:
        await asyncio.sleep(0.02)
        assert follower.watching
        assert follower.why_not_watching() is None
    finally:
        await follower.stop()
    watches = _FailingWatches()
    monkeypatch.setattr(table_follow, "follow_generation_key", watches)
    failing = TableFollower(
        await _listening_registry(),
        object(),  # type: ignore[arg-type]
        ("groups",),
        restart_delay=timedelta(milliseconds=10),
    )
    failing.start()
    try:
        while not watches.started:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.005)
        why = failing.why_not_watching()
        assert why is not None and why.startswith("watch of groups not running") and "no grant" in why
    finally:
        await failing.stop()
