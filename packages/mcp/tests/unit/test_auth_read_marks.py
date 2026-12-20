"""the MCP grant cache's read marks: held only while a read they order is in flight, never one a grant ever changed.

:class:`LocalGrantAuthorizer` numbers each read (a grant's keyed read, a fill) as it starts and keeps, per grant, the
number its newest keyed read landed at, so a slower read that started earlier cannot put back what a newer one found.
Before 0.96.6 a mark was kept until the next fill, which comes only at the cold start and a whole-table change: one a
grant ever changed, revoked ones included. These tests count the marks over a sustained run with no fill, and hold
every ordering the marks exist for while marks around a slow read are dropped.
"""

from __future__ import annotations

import asyncio
import tracemalloc
from collections.abc import AsyncGenerator, Callable
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from prometheus_client import REGISTRY
from threetears.core.collections.registry import CollectionRegistry
from threetears.mcp.auth import GrantCacheUnavailableError, Identity, LocalGrantAuthorizer

#: the table the grant cache is derived from
_GRANTS = "mcp_tool_grants"

#: how long a test waits for something to happen; a bound on a hang, never a pacing sleep
_DEADLINE_SECONDS = 30.0

#: the sustained run: grant changes read by key, over this many grants, a batch at a time, with no fill
_CHANGES = 50_000
_GRANT_IDS = 3_000
_BATCH = 500

#: the other grants read and landed around a slow read, each landing dropping what marks it may
_AROUND = 100

#: the grant cache's gauges: the read marks it holds, and its reads in flight
_MARKS_HELD = "threetears_mcp_grant_read_marks_held"
_READS_IN_FLIGHT = "threetears_mcp_grant_reads_in_flight"

#: a read bound short enough to wait out in a test
_SHORT_READ_TIMEOUT_SECONDS = 0.05

#: the burst of reads started at once, each held open, and the most bytes one more of them may make anew while they
#: are. A read's task and its coroutine are about 2 KB; the hashed map's leaf (at most 64 keys) and the tuples above it
#: a few KB more, split 32 ways at 65 keys. The frozenset copied whole made every task's slot anew each time: 512 KB
#: and more by the burst's end
_BURST = 10_000
_SPAWN_BYTES_BOUND = 32 * 1024


def _sample(name: str) -> int:
    """a gauge's value in this process, every authorizer's share added.

    :param name: the gauge
    :ptype name: str
    :return: its value
    :rtype: int
    """
    return int(REGISTRY.get_sample_value(name) or 0)


class _Gauges:
    """the grant cache's gauges as they changed since the test began: each authorizer in the process adds its own
    share, and those of earlier tests stay where their tests left them."""

    def __init__(self) -> None:
        self.marks_at_start = _sample(_MARKS_HELD)
        self.reads_at_start = _sample(_READS_IN_FLIGHT)

    def marks_held(self) -> int:
        """the read marks the test's authorizer holds.

        :return: the count
        :rtype: int
        """
        return _sample(_MARKS_HELD) - self.marks_at_start

    def reads_in_flight(self) -> int:
        """the reads the test's authorizer has in flight.

        :return: the count
        :rtype: int
        """
        return _sample(_READS_IN_FLIGHT) - self.reads_at_start


@pytest.fixture
def gauges() -> _Gauges:
    """the grant cache's gauges, from where they stand as the test begins.

    :return: the reader
    :rtype: _Gauges
    """
    return _Gauges()


class _Watcher:
    """a generation reader whose table stands at no generation: read as that, watched as one push of it."""

    async def read(self, table_name: str) -> str | None:
        return None

    async def watch(self, table_name: str) -> AsyncGenerator[str | None]:
        yield None
        await asyncio.Event().wait()


def _row(principal_id: UUID, permission: str, grant_id: UUID) -> dict[str, Any]:
    """one ``mcp_tool_grants`` row as the loader and the reader return it.

    :param principal_id: the principal the grant gives to
    :ptype principal_id: UUID
    :param permission: what it gives
    :ptype permission: str
    :param grant_id: its key
    :ptype grant_id: UUID
    :return: the row
    :rtype: dict[str, Any]
    """
    return {"grant_id": grant_id, "principal_id": principal_id, "permission": permission}


async def _until(check: Callable[[], bool], what: str) -> None:
    """wait, bounded by :data:`_DEADLINE_SECONDS`, until ``check()`` answers True, letting every ready task run.

    :param check: the condition
    :ptype check: Callable[[], bool]
    :param what: what is waited for, for the failure
    :ptype what: str
    :return: nothing
    :rtype: None
    """
    deadline = asyncio.get_running_loop().time() + _DEADLINE_SECONDS
    await asyncio.sleep(0)
    while not check():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0)


async def _settled() -> None:
    """let every ready task run on: a read whose reader returned lands in the same step.

    :return: nothing
    :rtype: None
    """
    for _ in range(3):
        await asyncio.sleep(0)


async def _started(
    *, loader: Any, reader: Any, read_timeout_seconds: float = 60.0
) -> tuple[LocalGrantAuthorizer, CollectionRegistry]:
    """construct + start an authorizer that follows the grants on a registry of its own; the caller stops it.

    :param loader: the whole read
    :ptype loader: Any
    :param reader: the keyed read
    :ptype reader: Any
    :param read_timeout_seconds: how long one read may run; the authorizer's own default unless a test waits it out
    :ptype read_timeout_seconds: float
    :return: the authorizer and its registry
    :rtype: tuple[LocalGrantAuthorizer, CollectionRegistry]
    """
    registry = CollectionRegistry()
    authz = LocalGrantAuthorizer(
        grant_loader=loader,
        grant_reader=reader,
        registry=registry,
        generation_reader=_Watcher(),
        retry_interval_seconds=3600.0,
        read_timeout_seconds=read_timeout_seconds,
    )
    await authz.start()
    return authz, registry


def _changed(registry: CollectionRegistry, grant_id: UUID) -> None:
    """what a row broadcast of one grant write does on the registry: tell the caches derived from the table.

    :param registry: the registry
    :ptype registry: CollectionRegistry
    :param grant_id: the grant written
    :ptype grant_id: UUID
    :return: nothing
    :rtype: None
    """
    registry.tell_derived_caches(registry.row_message(_GRANTS, grant_id))


class TestReadMarksAreHeldOnlyForReadsInFlight:
    """what the marks cost: the reads in flight, never how long grants have changed."""

    @pytest.mark.asyncio
    async def test_a_sustained_run_of_changes_holds_marks_only_for_reads_in_flight(self, gauges: _Gauges) -> None:
        """Flips if a grant's read mark outlives every read it orders: 50,000 keyed changes (grant, change, revoke,
        interleaved over 3,000 grants) and no fill must hold at most one mark a read landed since the oldest read in
        flight (each batch's first read is held open while the rest land), and none once nothing is in flight. Before
        0.96.6 the marks were kept to the next fill: 3,000 here, one a grant ever changed, growing with new grants.
        Counted, not timed; the cache answers every grant as its last change left it."""
        principals = {grant_id: uuid4() for grant_id in (uuid4() for _ in range(_GRANT_IDS))}
        grant_ids = tuple(principals)
        truth: dict[UUID, str | None] = {}
        held_open: list[UUID] = []
        gate = asyncio.Event()
        reads: list[int] = [0, 0]  # started, returned

        async def _read(grant_id: UUID) -> dict[str, Any] | None:
            reads[0] += 1
            if held_open and grant_id == held_open[0]:
                await gate.wait()
            reads[1] += 1
            permission = truth[grant_id]
            return None if permission is None else _row(principals[grant_id], permission, grant_id)

        def _returned(count: int) -> Callable[[], bool]:
            return lambda: reads[1] == count

        loader = AsyncMock(return_value=[])
        authz, registry = await _started(loader=loader, reader=_read)
        try:
            most_in_flight = 0
            for start in range(0, _CHANGES, _BATCH):
                batch = range(start, min(start + _BATCH, _CHANGES))
                held_open[:] = [grant_ids[start % _GRANT_IDS]]
                gate.clear()
                for change in batch:
                    grant_id = grant_ids[change % _GRANT_IDS]
                    truth[grant_id] = ("tool.read", "tool.write", None)[(change // _GRANT_IDS + change) % 3]
                    _changed(registry, grant_id)
                await _until(_returned(batch.stop - 1), "every read but the held one to return")
                await _settled()
                most_in_flight = max(most_in_flight, gauges.marks_held())
                assert gauges.marks_held() <= len(batch), (
                    f"after {batch.stop:,} changes, {gauges.marks_held():,} marks held while one read of a batch of "
                    f"{len(batch)} is in flight"
                )
                gate.set()
                await _until(_returned(batch.stop), "the held read to return")
                await _settled()
                assert gauges.marks_held() == 0, (
                    f"after {batch.stop:,} changes, {gauges.marks_held():,} marks held with no read in flight"
                )
            assert reads == [_CHANGES, _CHANGES]
            assert loader.await_count == 1, "the cold fill alone: the run must hold its marks down without a fill"
            assert most_in_flight > 0, "no mark was ever held while a read was in flight: the bound was never tested"
            for grant_id, permission in truth.items():
                asker = Identity(principal_type="user", principal_id=principals[grant_id])
                for each in ("tool.read", "tool.write"):
                    assert await authz.allows(asker, each) is (each == permission), (grant_id, each, permission)
        finally:
            await authz.stop()

    @pytest.mark.asyncio
    async def test_a_failed_read_holds_no_marks_back(self, gauges: _Gauges) -> None:
        """Flips if a read that fails keeps its place among the reads in flight: the marks of every read that landed
        after it would then be held for as long as the process runs."""
        failing = uuid4()
        others = [uuid4() for _ in range(_AROUND)]

        async def _read(grant_id: UUID) -> dict[str, Any] | None:
            if grant_id == failing:
                raise RuntimeError("L3 down")
            return None

        authz, registry = await _started(loader=AsyncMock(return_value=[]), reader=_read)
        try:
            _changed(registry, failing)
            for grant_id in others:
                _changed(registry, grant_id)
            await _settled()
            assert gauges.marks_held() == 0
        finally:
            await authz.stop()


class TestEveryOrderingHoldsWhileMarksAreDropped:
    """the orderings the marks exist for, with other grants' reads landing (and dropping marks) around a slow read.

    test_auth covers each ordering with nothing else in flight: a slow keyed read after a later one revoked
    (test_a_slow_read_cannot_put_back_a_grant_a_later_read_revoked), a keyed read that started during a fill
    (test_a_keyed_read_that_started_during_a_fill_outlives_it), and what is owed across overlapping reads
    (test_a_slow_read_that_started_before_a_failing_one_does_not_clear_what_is_owed,
    test_a_failure_that_started_before_a_landed_read_owes_nothing).
    """

    @pytest.mark.asyncio
    async def test_a_slow_keyed_read_lands_after_marks_around_it_were_dropped(self, gauges: _Gauges) -> None:
        """Flips if the mark of the revocation that landed after a slow read started is dropped while that read is in
        flight: the slow read would then land the grant it read before the revocation."""
        principal_id, grant_id = uuid4(), uuid4()
        others = [uuid4() for _ in range(_AROUND)]
        release = asyncio.Event()
        calls = 0

        async def _read(key: UUID) -> dict[str, Any] | None:
            nonlocal calls
            found = None
            if key == grant_id:
                calls += 1
                if calls == 1:
                    await release.wait()
                    found = _row(principal_id, "audit.records.read", grant_id)
            return found

        authz, registry = await _started(loader=AsyncMock(return_value=[]), reader=_read)
        try:
            _changed(registry, grant_id)
            await _settled()
            _changed(registry, grant_id)  # the revocation, read gone at once
            await _settled()
            for other in others:
                _changed(registry, other)
            await _settled()
            assert gauges.marks_held() >= 1, "the revocation's mark was dropped with the slow read in flight"
            release.set()
            await _settled()
            identity = Identity(principal_type="user", principal_id=principal_id)
            assert await authz.allows(identity, "audit.records.read") is False
            assert gauges.marks_held() == 0
        finally:
            await authz.stop()

    @pytest.mark.asyncio
    async def test_a_slow_fill_lands_after_marks_around_it_were_dropped(self, gauges: _Gauges) -> None:
        """Flips if a revocation read by key after a whole-table change's fill started loses its mark while the fill
        is in flight: the fill, holding rows read before the revocation, would put the grant back."""
        principal_id, grant_id = uuid4(), uuid4()
        others = [uuid4() for _ in range(_AROUND)]
        release = asyncio.Event()
        fills = 0

        async def _load() -> list[dict[str, Any]]:
            nonlocal fills
            fills += 1
            if fills == 2:
                await release.wait()
            return [_row(principal_id, "audit.records.read", grant_id)]

        authz, registry = await _started(loader=AsyncMock(side_effect=_load), reader=AsyncMock(return_value=None))
        try:
            registry.drop_table(_GRANTS, reason="a load")
            await _until(lambda: fills == 2, "the slow fill")
            _changed(registry, grant_id)
            for other in others:
                _changed(registry, other)
            await _settled()
            assert gauges.marks_held() == 1 + _AROUND, "a mark the slow fill is ordered against was dropped"
            release.set()
            await _settled()
            identity = Identity(principal_type="user", principal_id=principal_id)
            assert await authz.allows(identity, "audit.records.read") is False
            assert gauges.marks_held() == 0
        finally:
            await authz.stop()

    @pytest.mark.asyncio
    async def test_a_keyed_read_that_started_before_a_fill_lands_after_it_changes_nothing(
        self, gauges: _Gauges
    ) -> None:
        """Flips if a keyed read that started before a whole-table change's fill, and lands after it, puts back the
        row it read: the fill read newer rows (here, without the grant)."""
        principal_id, grant_id = uuid4(), uuid4()
        release = asyncio.Event()

        async def _read(_key: UUID) -> dict[str, Any] | None:
            await release.wait()
            return _row(principal_id, "audit.records.read", grant_id)

        loader = AsyncMock(return_value=[])
        authz, registry = await _started(loader=loader, reader=_read)
        try:
            _changed(registry, grant_id)
            await _settled()
            registry.drop_table(_GRANTS, reason="a truncate")
            await _until(lambda: loader.await_count == 2, "the fill")
            await _settled()
            release.set()
            await _settled()
            identity = Identity(principal_type="user", principal_id=principal_id)
            assert await authz.allows(identity, "audit.records.read") is False
            assert gauges.marks_held() == 0
        finally:
            await authz.stop()


class TestEveryReadIsBounded:
    """a read that never ends would hold every mark landed after it for as long as the process ran: each read the
    authorizer makes ends at its bound, failed and owed as any failed read is."""

    @pytest.mark.asyncio
    async def test_a_keyed_read_that_never_ends_fails_at_its_bound_and_lets_the_marks_go(self, gauges: _Gauges) -> None:
        """Flips if a keyed read whose reader never returns (a pool waiting for a connection with no bound) runs past
        the read bound: its number would stay in flight and keep the marks of every grant read after it. Ended at the
        bound, it is owed (non-admin checks refused until it lands) and the marks of the reads around it are gone."""
        stuck = uuid4()
        others = [uuid4() for _ in range(_AROUND)]
        ended: list[UUID] = []

        async def _read(grant_id: UUID) -> dict[str, Any] | None:
            if grant_id == stuck:
                try:
                    await asyncio.Event().wait()
                finally:
                    ended.append(grant_id)
            return None

        authz, registry = await _started(
            loader=AsyncMock(return_value=[]), reader=_read, read_timeout_seconds=_SHORT_READ_TIMEOUT_SECONDS
        )
        try:
            _changed(registry, stuck)
            await _settled()
            for grant_id in others:
                _changed(registry, grant_id)
            await _settled()
            assert gauges.marks_held() == _AROUND, "the reads landed after the stuck one keep their marks while it runs"
            await _until(lambda: ended == [stuck], "the stuck read to be ended at its bound")
            await _settled()
            assert gauges.reads_in_flight() == 0
            assert gauges.marks_held() == 0
            with pytest.raises(GrantCacheUnavailableError, match="changed grant"):
                await authz.allows(Identity(principal_type="user", principal_id=uuid4()), "tool.read")
        finally:
            await authz.stop()

    @pytest.mark.asyncio
    async def test_a_fill_that_never_ends_fails_at_its_bound_and_is_owed(self, gauges: _Gauges) -> None:
        """Flips if a whole-table change's fill whose loader never returns runs past the read bound: it would hold
        every keyed read's mark landed after it started. Ended at the bound, the fill is owed and refuses non-admin
        checks until one lands."""
        fills = 0
        ended = asyncio.Event()

        async def _load() -> list[dict[str, Any]]:
            nonlocal fills
            fills += 1
            if fills == 2:
                try:
                    await asyncio.Event().wait()
                finally:
                    ended.set()
            return []

        authz, registry = await _started(
            loader=AsyncMock(side_effect=_load),
            reader=AsyncMock(return_value=None),
            read_timeout_seconds=_SHORT_READ_TIMEOUT_SECONDS,
        )
        try:
            registry.drop_table(_GRANTS, reason="a load")
            await _until(lambda: fills == 2, "the stuck fill")
            for _ in range(_AROUND):
                _changed(registry, uuid4())
            await _settled()
            assert gauges.marks_held() == _AROUND, (
                "the reads landed after the stuck fill keep their marks while it runs"
            )
            await _until(ended.is_set, "the stuck fill to be ended at its bound")
            await _settled()
            assert gauges.reads_in_flight() == 0
            assert gauges.marks_held() == 0
            with pytest.raises(GrantCacheUnavailableError, match="last load"):
                await authz.allows(Identity(principal_type="user", principal_id=uuid4()), "tool.read")
        finally:
            await authz.stop()

    @pytest.mark.parametrize("bound", [0.0, -1.0, float("inf"), float("nan")])
    def test_a_read_bound_that_is_no_bound_is_refused(self, bound: float) -> None:
        """Flips if an authorizer is built with a read bound that bounds nothing: a read could then hang for ever."""
        with pytest.raises(ValueError, match="read_timeout_seconds"):
            LocalGrantAuthorizer(grant_loader=AsyncMock(return_value=[]), read_timeout_seconds=bound)


class TestReadsHeldForStopAreChangedAKeyAtATime:
    """the reads held so stop() can end them: one more started (or one ended) makes anew its share, not the set."""

    @pytest.mark.asyncio
    async def test_a_burst_of_reads_started_makes_a_bounded_share_of_their_set_anew_each(self, gauges: _Gauges) -> None:
        """Flips if starting one more read, with up to 10,000 in flight, allocates more than a bounded number of bytes:
        a set of the reads rebuilt whole on every read started (and ended) is O(n) each, O(n^2) over a burst of n
        changes. Counted (the bytes traced at the peak of each start), not timed."""
        grant_ids = [uuid4() for _ in range(_BURST)]
        gate = asyncio.Event()
        returned: list[int] = [0]

        async def _read(_grant_id: UUID) -> dict[str, Any] | None:
            await gate.wait()
            returned[0] += 1
            return None

        authz, registry = await _started(loader=AsyncMock(return_value=[]), reader=_read)
        worst = 0
        try:
            tracemalloc.start()
            try:
                for grant_id in grant_ids:
                    tracemalloc.reset_peak()
                    before = tracemalloc.get_traced_memory()[0]
                    _changed(registry, grant_id)
                    worst = max(worst, tracemalloc.get_traced_memory()[1] - before)
                    # a turn of the loop a read: the burst traced is no stall of the loop (the reads started wait on
                    # the gate, held in flight as before)
                    await asyncio.sleep(0)
            finally:
                tracemalloc.stop()
            await _until(lambda: gauges.reads_in_flight() == _BURST, "every read of the burst to start")
            gate.set()
            await _until(lambda: returned[0] == _BURST, "every read of the burst to return")
            await _settled()
            assert gauges.reads_in_flight() == 0
            assert worst <= _SPAWN_BYTES_BOUND, (
                f"one read started with up to {_BURST:,} in flight allocated {worst:,} bytes at its peak; "
                f"bound {_SPAWN_BYTES_BOUND:,}"
            )
        finally:
            await authz.stop()
