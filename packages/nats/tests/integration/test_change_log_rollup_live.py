"""Integration test: a change log's superseding append and its owner's in-place bound, against a real server.

Pins the server behaviour the "change log stays under its bound" design leans on
(``docs/design-change-log-stays-under-its-bound.md``, "How the log stays under its bound"), each read in nats-server
v2.12.6:

- ``Nats-Rollup: sub`` keeps the new record and drops every older record of its subject only;
- dropping the stream's oldest record moves ``first_seq`` to the next one held (``memstore.go:2004``);
- the record is stored first and the purge runs after (``stream.go:6158-6199``), so under ``discard: new`` a
  superseding append at ``max_bytes`` is refused like any other and frees nothing (``memstore.go:224``);
- a stream without ``allow_rollup_hdrs`` answers "rollup not permitted" and stores nothing (``stream.go:5837-5841``);
- turning ``allow_rollup_hdrs`` on and raising ``max_bytes`` are accepted on a live stream, every other setting kept.

And the shipped double (:class:`threetears.core.testing.kv.FakeChangeLog`) answers the same script the same way.

Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest

from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.nats import KvFullError, KvRollupRefusedError, NatsChangeLog, NatsClient, set_default_namespace

pytestmark = pytest.mark.integration

_MIB = 1024 * 1024


@asynccontextmanager
async def _client(url: str) -> AsyncIterator[NatsClient]:
    namespace = f"roll{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    async with await NatsClient.connect(nats_url=url, nats_subject_namespace=namespace, client_name="rollup") as nc:
        yield nc


async def _declared(nc: NatsClient, *, max_bytes: int) -> NatsChangeLog:
    change_log = nc.change_log("changes")
    await change_log.declare(max_age=timedelta(hours=24), max_bytes=max_bytes, replicas=None)
    return change_log


async def _config(nc: NatsClient, change_log: NatsChangeLog) -> dict[str, Any]:
    info = await nc.jetstream_context().stream_info(f"KV_{change_log.bucket}")
    return dataclasses.asdict(info.config)


async def _fill(change_log: NatsChangeLog | FakeChangeLog, key: str, *, size: int) -> None:
    """append ``size``-byte records under ``key`` until the log refuses one for its bound."""
    for index in range(10_000):
        try:
            await change_log.append(key, b"f" * size, msg_id=f"{key}-fill-{index}")
        except KvFullError:
            return
    raise AssertionError("the log never reached its bound")


async def test_a_superseding_append_drops_only_its_own_subjects_older_records(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        change_log = await _declared(nc, max_bytes=64 * _MIB)
        await change_log.raise_bound(64 * _MIB, rollups=True)
        for index, key in enumerate(("a", "b", "a", "b")):
            await change_log.append(key, f"{key}{index}".encode(), msg_id=f"m{index}")

        seq = await change_log.append("a", b"reset", msg_id="a-reset", supersedes=True)

        assert seq == 5
        # a filtered consumer on the subject sees only the survivor; the other subject keeps both
        assert [entry.seq for entry in await change_log.records_after("a", 0, seq)] == [5]
        assert [entry.seq for entry in await change_log.records_after("b", 0, seq)] == [2, 4]
        # a direct get of the subject's last record returns the survivor
        last = await change_log.last("a")
        assert last is not None and (last.seq, last.value) == (5, b"reset")
        state = await change_log.state()
        assert state is not None and (state.first_seq, state.last_seq) == (2, 5)


async def test_a_superseding_append_at_the_bound_is_refused_and_frees_nothing(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        change_log = await _declared(nc, max_bytes=8192)
        await change_log.raise_bound(8192, rollups=True)
        await change_log.append("a", b"x" * 1000, msg_id="a1")
        await _fill(change_log, "b", size=1000)
        full = await change_log.state()
        assert full is not None

        with pytest.raises(KvFullError):
            await change_log.append("a", b"z" * 1000, msg_id="a-reset", supersedes=True)

        after = await change_log.state()
        assert after == full
        assert [entry.value for entry in await change_log.records_after("a", 0, after.last_seq)] == [b"x" * 1000]


async def test_a_superseding_append_without_rollups_is_refused_typed(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        change_log = await _declared(nc, max_bytes=64 * _MIB)
        await change_log.append("a", b"a1", msg_id="a1")

        with pytest.raises(KvRollupRefusedError) as refused:
            await change_log.append("a", b"reset", msg_id="a-reset", supersedes=True)

        assert "rollup not permitted" in str(refused.value)
        # JSStreamRollupFailedErrF, as nats-server v2.12.6 numbers it
        assert refused.value.server_error_code == 10111
        assert [entry.seq for entry in await change_log.records_after("a", 0, 10)] == [1]


async def test_raise_bound_changes_only_the_bound_and_rollups_and_never_lowers(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        change_log = await _declared(nc, max_bytes=64 * _MIB)
        await change_log.append("a", b"a1", msg_id="a1")
        before = await _config(nc, change_log)
        assert before["allow_rollup_hdrs"] is False

        changes = await change_log.raise_bound(128 * _MIB, rollups=True)

        assert changes == {"max_bytes": (64 * _MIB, 128 * _MIB), "allow_rollup_hdrs": (False, True)}
        after = await _config(nc, change_log)
        assert after == {**before, "max_bytes": 128 * _MIB, "allow_rollup_hdrs": True}
        assert await change_log.raise_bound(128 * _MIB, rollups=True) == {}
        assert await change_log.raise_bound(64 * _MIB, rollups=True) == {}
        assert await _config(nc, change_log) == after
        # the record held before the update is still held
        assert [entry.seq for entry in await change_log.records_after("a", 0, 10)] == [1]

    async with _client(nats_container) as nc:
        larger = await _declared(nc, max_bytes=512 * _MIB)
        assert await larger.raise_bound(128 * _MIB, rollups=False) == {}
        assert (await _config(nc, larger))["max_bytes"] == 512 * _MIB


async def _script(change_log: NatsChangeLog | FakeChangeLog) -> list[object]:
    """one run of every behaviour the design leans on, as observations that do not depend on byte counts."""
    seen: list[object] = []

    async def outcome(key: str, value: bytes, msg_id: str, *, supersedes: bool = False) -> object:
        try:
            return await change_log.append(key, value, msg_id=msg_id, supersedes=supersedes)
        except (KvFullError, KvRollupRefusedError) as exc:
            return type(exc).__name__

    async def held() -> tuple[object, ...]:
        state = await change_log.state()
        assert state is not None
        return (
            state.first_seq,
            state.last_seq,
            state.max_bytes,
            [entry.seq for entry in await change_log.records_after("a", 0, state.last_seq)],
            [entry.seq for entry in await change_log.records_after("b", 0, state.last_seq)],
        )

    await change_log.declare(max_age=timedelta(hours=24), max_bytes=16 * 1024, replicas=None)
    for index, key in enumerate(("a", "b", "a", "a")):
        seen.append(await outcome(key, f"{key}{index}".encode(), f"m{index}"))
    seen.append(await outcome("a", b"reset", "refused-reset", supersedes=True))
    seen.append(await held())
    seen.append(await change_log.raise_bound(32 * 1024, rollups=True))
    seen.append(await change_log.raise_bound(32 * 1024, rollups=True))
    seen.append(await change_log.raise_bound(8 * 1024, rollups=False))
    seen.append(await outcome("a", b"reset", "reset", supersedes=True))
    seen.append(await held())
    await _fill(change_log, "c", size=1000)
    seen.append(await outcome("a", b"r" * 1000, "full-reset", supersedes=True))
    last = await change_log.last("a")
    seen.append(None if last is None else (last.seq, last.value))
    return seen


async def test_the_double_answers_the_script_as_the_server_does(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        real = await _script(nc.change_log("changes"))
    fake = await _script(FakeNatsClient().change_log("changes"))

    assert real == fake
    # and the script saw what the design leans on, not two equal wrong answers
    assert real[4] == "KvRollupRefusedError"
    assert real[9] == 5
    assert real[10] == (2, 5, 32 * 1024, [5], [2])
    assert real[11] == "KvFullError"
    assert real[12] == (5, b"reset")
