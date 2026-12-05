"""a reset replaces its table's older records on the change log, and a full log always has room for one.

Design: ``docs/design-change-log-stays-under-its-bound.md``, "How the log stays under its bound". A reset voids every
older record of its table (every follower reloads on it), so it is appended with ``Nats-Rollup: sub`` and frees them;
nothing else rolls up. An ordinary append is refused once the log is inside the reset reserve, so a reset lands on a log
that refuses every other write, and frees room. A log whose owner has not permitted rollups takes a reset plainly.
"""

from __future__ import annotations

import pytest

from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochChangeRetention, EpochGenerationSource
from threetears.nats import KvRollupRefusedError

_TABLE = "group_members"
_OTHER = "role_assignments"
_MIB = 1024 * 1024


def _log(bus: FakeNatsClient) -> FakeChangeLog:
    return bus.change_log(EPOCH_CHANGES_BUCKET)


async def _seqs(bus: FakeNatsClient, table: str) -> list[int]:
    return [entry.seq for entry in await _log(bus).records_after(f"_all.{table}.e", 0, 1_000_000)]


async def _fill(source: EpochGenerationSource, table: str) -> int:
    """advance ``table`` with ordinary rows until the source refuses one; say how many landed."""
    for index in range(10_000):
        try:
            await source.advance_with_change(table, [ChangedRow(ids=[f"row-{index:05d}" * 4])])
        except GenerationUnavailableError:
            return index
    raise AssertionError("the log never refused an ordinary append")


@pytest.mark.asyncio
async def test_a_reset_replaces_its_tables_older_records_and_leaves_other_tables_alone() -> None:
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    for index in range(3):
        await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"m{index}"])])
    for index in range(2):
        await source.advance_with_change(_OTHER, [ChangedRow(ids=[f"r{index}"])])
    await source.raise_bound(rollups=True)
    others = await _seqs(bus, _OTHER)

    token = await source.advance_with_change(_TABLE, None, reason="reset")

    reset_seq = int(token.rpartition(":")[2])
    assert await _seqs(bus, _TABLE) == [reset_seq]
    assert await _seqs(bus, _OTHER) == others
    state = await _log(bus).state()
    assert state is not None and state.first_seq == others[0], "the table held the log's oldest record"


@pytest.mark.asyncio
async def test_keyed_and_whole_table_records_that_are_no_reset_never_roll_up() -> None:
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.advance_with_change(_TABLE, [ChangedRow(ids=["m1"])])
    await source.raise_bound(rollups=True)
    await source.advance_with_change(_TABLE, None, prefixes=[{"state": "PA"}])
    await source.advance_with_change(_TABLE, None, keys_unknown=True)
    await source.advance_with_change(_TABLE, [ChangedRow(ids=["m2"])])

    assert len(await _seqs(bus, _TABLE)) == 4


@pytest.mark.asyncio
async def test_an_ordinary_append_is_refused_inside_the_reserve() -> None:
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_bytes=64 * 1024))

    await _fill(source, _TABLE)

    state = await _log(bus).state()
    assert state is not None and state.max_bytes == 64 * 1024
    # the log itself had room for several more such records: the source kept the top for resets
    assert state.max_bytes - state.bytes > 1024
    assert state.bytes > state.max_bytes - 64 * 1024 // 16


@pytest.mark.asyncio
async def test_a_full_log_still_takes_a_reset_which_leaves_it_room() -> None:
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_bytes=64 * 1024))
    await source.advance_with_change(_OTHER, [ChangedRow(ids=["kept"])])
    await source.raise_bound(rollups=True)
    await _fill(source, _TABLE)
    full = await _log(bus).state()
    assert full is not None

    await source.advance_with_change(_TABLE, None, reason="reset")

    after = await _log(bus).state()
    assert after is not None and after.bytes < full.bytes // 4
    assert len(await _seqs(bus, _TABLE)) == 1
    assert len(await _seqs(bus, _OTHER)) == 1
    await source.advance_with_change(_TABLE, [ChangedRow(ids=["after-the-reset"])])


@pytest.mark.asyncio
async def test_a_reset_on_a_log_without_rollups_is_appended_plainly() -> None:
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    for index in range(3):
        await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"m{index}"])])

    token = await source.advance_with_change(_TABLE, None, reason="reset")

    assert await _seqs(bus, _TABLE) == [1, 2, 3, int(token.rpartition(":")[2])]


@pytest.mark.asyncio
async def test_the_sources_raise_bound_passes_its_declared_bound_and_the_flag_through() -> None:
    bus = FakeNatsClient()
    await EpochGenerationSource(bus).advance_with_change(_TABLE, [ChangedRow(ids=["m1"])])
    assert _log(bus).max_bytes == 64 * _MIB
    larger = EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_bytes=128 * _MIB))

    await larger.raise_bound(rollups=False)

    assert _log(bus).max_bytes == 128 * _MIB
    with pytest.raises(KvRollupRefusedError):
        await _log(bus).append(f"_all.{_TABLE}.e", b"x", msg_id="probe", supersedes=True)

    await larger.raise_bound(rollups=True)

    assert await _log(bus).append(f"_all.{_TABLE}.e", b"x", msg_id="probe-2", supersedes=True) > 0
    assert len(await _seqs(bus, _TABLE)) == 1
