"""Integration test: a change log append naming its key's last record (plan 2 T7b, option B), against a real server.

Pins the server behaviour the chain leans on:

- ``Nats-Expected-Last-Subject-Sequence`` is compared against the append's own subject only: another key's records
  never refuse it, ``0`` lands only on a key holding none, and a wrong one stores nothing and is answered as
  :class:`~threetears.nats.errors.ChangeLogKeyMovedError`;
- it holds beside ``Nats-TTL: never`` and ``Nats-Rollup: sub``;
- a direct get of a key's last record says whether it was kept (:attr:`ChangeLogEntry.kept`).

And the shipped double (:class:`threetears.core.testing.kv.FakeChangeLog`) answers the same script the same way.

Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.nats import ChangeLogKeyMovedError, NatsChangeLog, NatsClient, set_default_namespace

pytestmark = pytest.mark.integration

_MIB = 1024 * 1024


@asynccontextmanager
async def _client(url: str) -> AsyncIterator[NatsClient]:
    namespace = f"chain{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    async with await NatsClient.connect(nats_url=url, nats_subject_namespace=namespace, client_name="chain") as nc:
        yield nc


async def _script(change_log: NatsChangeLog | FakeChangeLog) -> None:
    """the same appends against either log, asserting the same answers."""
    first = await change_log.append("a", b"a1", msg_id="a1", expected_last=0)
    other = await change_log.append("b", b"b1", msg_id="b1", expected_last=0)
    assert (first, other) == (1, 2)
    with pytest.raises(ChangeLogKeyMovedError):
        await change_log.append("a", b"a-wrong", msg_id="a-wrong", expected_last=0)
    with pytest.raises(ChangeLogKeyMovedError):
        await change_log.append("a", b"a-wrong", msg_id="a-wrong-2", expected_last=other)
    assert await change_log.append("a", b"a2", msg_id="a2", expected_last=first) == 3, "another key's never refuses"
    kept = await change_log.append("a", b"a3", msg_id="a3", expected_last=3, keep=True)
    last = await change_log.last("a")
    assert last is not None and (last.seq, last.kept) == (kept, True)
    reset = await change_log.append("a", b"reset", msg_id="a-reset", expected_last=kept, supersedes=True)
    last = await change_log.last("a")
    assert last is not None and (last.seq, last.kept) == (reset, False)
    assert [entry.seq for entry in await change_log.records_after("a", 0, reset)] == [reset]


async def test_an_append_lands_only_on_the_key_s_last_record_it_names(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        change_log = nc.change_log("changes")
        await change_log.declare(max_age=timedelta(hours=24), max_bytes=64 * _MIB, replicas=None)
        await change_log.raise_bound(64 * _MIB, rollups=True, keep_records=True)
        await _script(change_log)


async def test_the_fake_answers_the_same_script() -> None:
    change_log = FakeNatsClient().change_log("changes")
    await change_log.declare(max_age=timedelta(hours=24), max_bytes=64 * _MIB, replicas=None)
    await change_log.raise_bound(64 * _MIB, rollups=True, keep_records=True)
    await _script(change_log)
