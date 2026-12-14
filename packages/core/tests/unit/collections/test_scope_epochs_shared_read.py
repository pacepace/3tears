"""``ScopeEpochs.snapshot`` shares one L3 read among the callers that queue behind a read in flight.

WHY (2026-11-28 local replay): every caller took ``_reading`` and sent its own read, so during a write the copy
follower's ``settled()``, the pod's replica checks and per-state readers finished one L3 round trip after another.

The ordering rule: a caller only ever takes the answer of a read that STARTED after it called. A read already in
flight when it arrives may predate a commit the caller made or heard of (its own, or a peer's it learned of by any
road), so it is never reused; every caller arriving while one read is in flight shares the one read that starts next.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from threetears.core.collections.scope_epochs import WHOLE, ScopeEpochs

_CREATED = datetime(2026, 11, 28, tzinfo=UTC)


def _record(version: int) -> dict[str, Any]:
    return {
        "scope": WHOLE,
        "epoch": version,
        "previous_epoch": None,
        "writing": None,
        "pending": None,
        "date_created": _CREATED,
        "date_updated": _CREATED,
    }


class _Pool:
    """an L3 pool whose read of the changes counts each statement, holds it until let go, and answers the version
    L3 holds at the moment the statement is sent (``version``); ``fail`` makes the next statement raise. The first,
    whole read (its every statement) answers the record alone at once, uncounted."""

    def __init__(self) -> None:
        self.statements = 0
        self.version = 1
        self.fail: BaseException | None = None
        self.gate = asyncio.Event()
        self.sent = asyncio.Event()

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if "UNION ALL" not in sql:
            return [_record(self.version)]
        self.statements += 1
        seen = self.version
        error, self.fail = self.fail, None
        self.sent.set()
        await self.gate.wait()
        if error is not None:
            raise error
        return [{"later": 0, **_record(seen)}]


async def _epochs(pool: _Pool) -> ScopeEpochs:
    """a reader already holding version 1 (its first, whole read done): each snapshot after is one read of the changes."""
    epochs = ScopeEpochs(SimpleNamespace(table_name="scope_epochs", required_l3_pool=pool))  # type: ignore[arg-type]
    assert (await epochs.snapshot()).version == 1
    assert pool.statements == 0
    return epochs


async def _until_sent(pool: _Pool) -> None:
    await asyncio.wait_for(pool.sent.wait(), 1)
    pool.sent.clear()


async def test_callers_queued_behind_a_read_in_flight_share_one_read() -> None:
    pool = _Pool()
    epochs = await _epochs(pool)
    first = asyncio.create_task(epochs.snapshot())
    await _until_sent(pool)
    queued = [asyncio.create_task(epochs.snapshot()) for _ in range(8)]
    await asyncio.sleep(0)
    pool.gate.set()
    answers = await asyncio.wait_for(asyncio.gather(first, *queued), 1)
    # the read in flight, and one read for all eight that queued behind it (each its own read before)
    assert pool.statements == 2
    assert all(answer is answers[1] for answer in answers[1:])


async def test_a_read_begun_before_a_commit_is_never_the_answer_of_a_caller_after_it() -> None:
    pool = _Pool()
    epochs = await _epochs(pool)
    before = asyncio.create_task(epochs.snapshot())
    await _until_sent(pool)
    # a commit lands while that read is in flight, and a caller who knows of it asks
    pool.version = 2
    after = asyncio.create_task(epochs.snapshot())
    await asyncio.sleep(0)
    pool.gate.set()
    assert (await asyncio.wait_for(before, 1)).version == 1
    assert (await asyncio.wait_for(after, 1)).version == 2
    assert pool.statements == 2


async def test_an_error_reaches_every_caller_sharing_the_read_and_the_next_call_reads_again() -> None:
    pool = _Pool()
    epochs = await _epochs(pool)
    first = asyncio.create_task(epochs.snapshot())
    await _until_sent(pool)
    pool.fail = ConnectionError("L3 gone")
    queued = [asyncio.create_task(epochs.snapshot()) for _ in range(3)]
    pool.gate.set()
    assert (await asyncio.wait_for(first, 1)).version == 1
    for task in queued:
        with pytest.raises(ConnectionError, match="L3 gone"):
            await asyncio.wait_for(task, 1)
    assert pool.statements == 2
    pool.version = 3
    assert (await asyncio.wait_for(epochs.snapshot(), 1)).version == 3
    assert pool.statements == 3


async def test_a_caller_cancelled_while_sharing_leaves_the_read_to_the_others() -> None:
    pool = _Pool()
    epochs = await _epochs(pool)
    first = asyncio.create_task(epochs.snapshot())
    await _until_sent(pool)
    gone, stays = asyncio.create_task(epochs.snapshot()), asyncio.create_task(epochs.snapshot())
    await asyncio.sleep(0)
    gone.cancel()
    pool.version = 4
    pool.gate.set()
    await asyncio.wait_for(first, 1)
    assert (await asyncio.wait_for(stays, 1)).version == 4
    assert gone.cancelled()


async def test_settled_and_snapshot_in_turn_never_deadlock() -> None:
    pool = _Pool()
    epochs = await _epochs(pool)
    pool.gate.set()
    for _ in range(3):
        assert (await asyncio.wait_for(epochs.snapshot(), 1)).version == 1
        assert not isinstance(await asyncio.wait_for(epochs.settled(), 1), type(None))
    burst = await asyncio.wait_for(asyncio.gather(*(epochs.settled() for _ in range(5))), 1)
    assert len(burst) == 5
    # the burst arrives before its read starts: one read answers all five
    assert pool.statements == 6 + 1
