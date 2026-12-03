"""the MCP grant cache's read marks: held only while a read they order is in flight, never one a grant ever changed.

:class:`LocalGrantAuthorizer` numbers each read (a grant's keyed read, a fill) as it starts and keeps, per grant, the
number its newest keyed read landed at, so a slower read that started earlier cannot put back what a newer one found.
Before 0.96.6 a mark was kept until the next fill, which comes only at the cold start and a whole-table change: one a
grant ever changed, revoked ones included. These tests count the marks over a sustained run with no fill, and hold
every ordering the marks exist for while marks around a slow read are dropped.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from threetears.core.collections.registry import CollectionRegistry
from threetears.mcp.auth import Identity, LocalGrantAuthorizer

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


async def _started(*, loader: Any, reader: Any) -> tuple[LocalGrantAuthorizer, CollectionRegistry]:
    """construct + start an authorizer that follows the grants on a registry of its own; the caller stops it.

    :param loader: the whole read
    :ptype loader: Any
    :param reader: the keyed read
    :ptype reader: Any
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
    async def test_a_sustained_run_of_changes_holds_marks_only_for_reads_in_flight(self) -> None:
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
                await _until(lambda batch=batch: reads[1] == batch.stop - 1, "every read but the held one to return")
                await _settled()
                most_in_flight = max(most_in_flight, authz.read_marks_held)
                assert authz.read_marks_held <= len(batch), (
                    f"after {batch.stop:,} changes, {authz.read_marks_held:,} marks held while one read of a batch of "
                    f"{len(batch)} is in flight"
                )
                gate.set()
                await _until(lambda batch=batch: reads[1] == batch.stop, "the held read to return")
                await _settled()
                assert authz.read_marks_held == 0, (
                    f"after {batch.stop:,} changes, {authz.read_marks_held:,} marks held with no read in flight"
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
    async def test_a_failed_read_holds_no_marks_back(self) -> None:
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
            assert authz.read_marks_held == 0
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
    async def test_a_slow_keyed_read_lands_after_marks_around_it_were_dropped(self) -> None:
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
            assert authz.read_marks_held >= 1, "the revocation's mark was dropped with the slow read in flight"
            release.set()
            await _settled()
            identity = Identity(principal_type="user", principal_id=principal_id)
            assert await authz.allows(identity, "audit.records.read") is False
            assert authz.read_marks_held == 0
        finally:
            await authz.stop()

    @pytest.mark.asyncio
    async def test_a_slow_fill_lands_after_marks_around_it_were_dropped(self) -> None:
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
            assert authz.read_marks_held == 1 + _AROUND, "a mark the slow fill is ordered against was dropped"
            release.set()
            await _settled()
            identity = Identity(principal_type="user", principal_id=principal_id)
            assert await authz.allows(identity, "audit.records.read") is False
            assert authz.read_marks_held == 0
        finally:
            await authz.stop()

    @pytest.mark.asyncio
    async def test_a_keyed_read_that_started_before_a_fill_lands_after_it_changes_nothing(self) -> None:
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
            assert authz.read_marks_held == 0
        finally:
            await authz.stop()
