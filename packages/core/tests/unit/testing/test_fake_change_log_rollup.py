"""the shipped change log double rolls a key up as the server's ``Nats-Rollup: sub`` does, and raises its bound.

A reset record that supersedes its table's older records frees them only if the log's owner has permitted rollups,
and never on a full log: the server stores first and purges after (nats-server v2.12.6 ``stream.go:6158-6199``,
``memstore.go:224``). A consumer's test of either path runs on this double, so it must refuse where the server
refuses. ``packages/nats/tests/integration/test_change_log_rollup_live.py`` runs the same script on both.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.nats import KvFullError, KvRollupRefusedError

_MIB = 1024 * 1024


async def _declared(max_bytes: int = 64 * _MIB) -> FakeChangeLog:
    """a fresh log, declared as the generation source declares it."""
    change_log = FakeNatsClient().change_log("changes")
    await change_log.declare(max_age=timedelta(hours=24), max_bytes=max_bytes, replicas=None)
    return change_log


@pytest.mark.asyncio
async def test_a_superseding_append_drops_only_its_own_keys_older_records() -> None:
    change_log = await _declared()
    await change_log.raise_bound(64 * _MIB, rollups=True)
    await change_log.append("a", b"a1", msg_id="a1")
    await change_log.append("b", b"b1", msg_id="b1")
    await change_log.append("a", b"a2", msg_id="a2")
    await change_log.append("b", b"b2", msg_id="b2")

    seq = await change_log.append("a", b"reset", msg_id="a-reset", supersedes=True)

    assert seq == 5
    assert [entry.seq for entry in await change_log.records_after("a", 0, seq)] == [5]
    assert [entry.seq for entry in await change_log.records_after("b", 0, seq)] == [2, 4]
    last = await change_log.last("a")
    assert last is not None and last.value == b"reset"
    state = await change_log.state()
    assert state is not None and state.last_seq == 5


@pytest.mark.asyncio
async def test_the_first_sequence_moves_when_the_head_is_superseded() -> None:
    change_log = await _declared()
    await change_log.raise_bound(64 * _MIB, rollups=True)
    await change_log.append("a", b"a1", msg_id="a1")
    await change_log.append("b", b"b1", msg_id="b1")
    before = await change_log.state()
    assert before is not None and before.first_seq == 1

    await change_log.append("a", b"reset", msg_id="a-reset", supersedes=True)

    after = await change_log.state()
    assert after is not None and after.first_seq == 2
    # the superseded record's room is freed: what it holds is the survivor of ``b`` and the reset
    assert after.bytes == before.bytes - (len("a") + len(b"a1") + 16) + (len("a") + len(b"reset") + 16)


@pytest.mark.asyncio
async def test_a_superseding_append_is_refused_at_the_bound_and_frees_nothing() -> None:
    change_log = await _declared(max_bytes=200)
    await change_log.raise_bound(200, rollups=True)
    await change_log.append("a", b"x" * 100, msg_id="a1")
    with pytest.raises(KvFullError):
        await change_log.append("b", b"y" * 100, msg_id="b1")

    with pytest.raises(KvFullError):
        await change_log.append("a", b"z" * 100, msg_id="a-reset", supersedes=True)

    held = await change_log.records_after("a", 0, 10)
    assert [entry.value for entry in held] == [b"x" * 100]


@pytest.mark.asyncio
async def test_a_superseding_append_is_refused_typed_while_rollups_are_not_permitted() -> None:
    change_log = await _declared()
    await change_log.append("a", b"a1", msg_id="a1")

    with pytest.raises(KvRollupRefusedError):
        await change_log.append("a", b"reset", msg_id="a-reset", supersedes=True)

    assert [entry.seq for entry in await change_log.records_after("a", 0, 10)] == [1]
    assert await change_log.append("a", b"reset", msg_id="a-plain") == 2


@pytest.mark.asyncio
async def test_raise_bound_raises_a_lower_bound_permits_rollups_and_is_idempotent() -> None:
    change_log = await _declared(max_bytes=64 * _MIB)

    changes = await change_log.raise_bound(128 * _MIB, rollups=True)

    assert changes == {"max_bytes": (64 * _MIB, 128 * _MIB), "allow_rollup_hdrs": (False, True)}
    state = await change_log.state()
    assert state is not None and state.max_bytes == 128 * _MIB
    assert await change_log.raise_bound(128 * _MIB, rollups=True) == {}


@pytest.mark.asyncio
async def test_raise_bound_never_lowers_a_larger_live_bound() -> None:
    change_log = await _declared(max_bytes=512 * _MIB)

    changes = await change_log.raise_bound(128 * _MIB, rollups=False)

    assert changes == {}
    state = await change_log.state()
    assert state is not None and state.max_bytes == 512 * _MIB
    with pytest.raises(KvRollupRefusedError):
        await change_log.append("a", b"reset", msg_id="a-reset", supersedes=True)
