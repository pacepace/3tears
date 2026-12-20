"""A checkpoint L2 entry that cannot be refreshed is deleted, never left holding an older checkpoint.

The saver's L2 key is per thread and namespace, not per checkpoint. A put that does not land
therefore leaves the PREVIOUS checkpoint under the key, and every worker whose L1 misses is served
that older state from L2 without reaching L3. Production hit it on 2026-10-23: three checkpoint
writes for one turn were over the NATS server's ``max_payload`` and each left the last one cached.

These tests use an in-memory L2 and a mocked executor, so they run in CI; the end-to-end case
against a real NATS server and Postgres is ``integration/test_checkpoint_l2_oversize_live.py``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from prometheus_client import REGISTRY

from packages.langgraph.tests.checkpoint_support import make_checkpoint
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import Checkpoint
from threetears.langgraph.checkpoint import (
    CheckpointPurgeIncompleteError,
    ThreeTierCheckpointSaver,
)
from threetears.langgraph.checkpoint_scope import CheckpointScope
from threetears.langgraph.protocols import CheckpointL2Cache, CheckpointL2RevisionCache, CheckpointL2ValueLimit

_UNSCOPED = CheckpointScope.unscoped(reason="tests pin the un-tenanted keyspace")

_BUCKET = "checkpoints"


def _checkpoint(checkpoint_id: str) -> Checkpoint:
    """a minimal LangGraph checkpoint carrying ``checkpoint_id``.

    :param checkpoint_id: the checkpoint's id
    :ptype checkpoint_id: str
    :return: the checkpoint mapping
    :rtype: Checkpoint
    """
    return make_checkpoint(checkpoint_id, ts="2026-10-23T06:06:55Z")


def _make_executor() -> Any:
    """an executor stand-in whose reads find nothing.

    :return: mock executor with async fetch/fetchrow/execute
    :rtype: Any
    """
    executor = MagicMock()
    executor.fetch = AsyncMock(return_value=[])
    executor.fetchrow = AsyncMock(return_value=None)
    executor.execute = AsyncMock(return_value="INSERT 0 1")
    return executor


def _answer_latest(executor: Any, answer: Any) -> None:
    """the thread's newest checkpoint -- read as a page of one through ``fetch`` -- answers ``answer`` (a row, None, or
    an async callable taking the statement and its parameters); the checkpoint's writes, read after it, answer none.

    :param executor: the mock executor
    :ptype executor: Any
    :param answer: the row, None, or an async callable answering it
    :ptype answer: Any
    :return: nothing
    :rtype: None
    """

    async def fetch(sql: str, *params: Any) -> list[Any]:
        if "checkpoint_writes" in sql:
            return []
        row = await answer(sql, *params) if callable(answer) else answer
        return [] if row is None else [row]

    executor.fetch = AsyncMock(side_effect=fetch)


def _fresh(exc: Exception) -> Exception:
    """a new exception like ``exc``, so each raise starts its own traceback.

    raising one stored instance again appends every new raise's frames to its traceback, and a
    logged failure then formats a longer one each time: 4,097 raises took hours.

    :param exc: the configured failure
    :ptype exc: Exception
    :return: a fresh instance of the same type and arguments
    :rtype: Exception
    """
    return type(exc)(*exc.args)


class _DictL2Cache(CheckpointL2Cache):
    """an exact-key L2 over a dict whose put and delete can be made to fail, recording every call.

    Every call suspends once before it answers, as a NATS round trip does. A double that answers without suspending
    runs a test's thousands of failed writes in one event-loop turn, which no real cache can: the loop-stall guard
    failed the 4,096-key bypass tests on that turn (2-3 s of CPU, the contained WARNINGs' tracebacks and the L3 reads
    of 4,096+ writes in a row), not on any one write.
    """

    def __init__(self) -> None:
        """start empty, with nothing failing.

        :return: nothing
        :rtype: None
        """
        self.store: dict[str, bytes] = {}
        self.fail_put: Exception | None = None
        self.fail_delete: Exception | None = None
        self.puts: list[str] = []
        self.gets: list[str] = []

    async def get(self, bucket: str, key: str) -> bytes | None:
        """read a value, or None on a miss.

        :param bucket: bucket name
        :ptype bucket: str
        :param key: cache key
        :ptype key: str
        :return: stored bytes or None
        :rtype: bytes | None
        """
        await asyncio.sleep(0)
        self.gets.append(key)
        return self.store.get(key)

    async def put(self, bucket: str, key: str, value: bytes) -> None:
        """write a value, or raise the configured failure.

        :param bucket: bucket name
        :ptype bucket: str
        :param key: cache key
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :return: nothing
        :rtype: None
        :raises Exception: the configured put failure
        """
        await asyncio.sleep(0)
        self.puts.append(key)
        if self.fail_put is not None:
            raise _fresh(self.fail_put)
        self.store[key] = value

    async def delete(self, bucket: str, key: str) -> None:
        """drop one key, or raise the configured failure.

        :param bucket: bucket name
        :ptype bucket: str
        :param key: cache key
        :ptype key: str
        :return: nothing
        :rtype: None
        :raises Exception: the configured delete failure
        """
        await asyncio.sleep(0)
        if self.fail_delete is not None:
            raise _fresh(self.fail_delete)
        self.store.pop(key, None)


class _LimitedL2Cache(_DictL2Cache, CheckpointL2ValueLimit):
    """a dict L2 that states the largest value it accepts, as a NATS bucket's ``max_payload`` does."""

    def __init__(self, limit: int | None) -> None:
        """start empty with ``limit`` as the stated maximum.

        :param limit: the largest value accepted, or None for unknown
        :ptype limit: int | None
        :return: nothing
        :rtype: None
        """
        super().__init__()
        self.limit = limit

    @property
    def max_value_bytes(self) -> int | None:
        """the stated limit.

        :return: the limit, or None when unknown
        :rtype: int | None
        """
        return self.limit


class _RevisionDictL2Cache(_DictL2Cache, CheckpointL2RevisionCache):
    """a dict L2 that keeps a revision per key, a deletion included, as a NATS KV bucket does."""

    def __init__(self) -> None:
        """start empty at revision 0.

        :return: nothing
        :rtype: None
        """
        super().__init__()
        self.revisions: dict[str, int] = {}
        self.sequence = 0
        self.updates: list[tuple[str, int, bool]] = []
        self.fail_get_latest: Exception | None = None
        self.fail_update: Exception | None = None

    def _bump(self, key: str) -> int:
        """advance the bucket's sequence and make it ``key``'s revision.

        :param key: the key written or deleted
        :ptype key: str
        :return: the new revision
        :rtype: int
        """
        self.sequence += 1
        self.revisions[key] = self.sequence
        return self.sequence

    async def put(self, bucket: str, key: str, value: bytes) -> None:
        """write a value at a new revision.

        :param bucket: bucket name
        :ptype bucket: str
        :param key: cache key
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :return: nothing
        :rtype: None
        """
        await super().put(bucket, key, value)
        self._bump(key)

    async def delete(self, bucket: str, key: str) -> None:
        """drop a key, leaving a deletion at a new revision.

        :param bucket: bucket name
        :ptype bucket: str
        :param key: cache key
        :ptype key: str
        :return: nothing
        :rtype: None
        """
        await super().delete(bucket, key)
        self._bump(key)

    async def get_latest(self, bucket: str, key: str) -> tuple[bytes | None, int]:
        """the value and the key's latest revision.

        :param bucket: bucket name
        :ptype bucket: str
        :param key: cache key
        :ptype key: str
        :return: value or None, and the revision (0 for a key never written)
        :rtype: tuple[bytes | None, int]
        :raises Exception: the configured read failure
        """
        self.gets.append(key)
        if self.fail_get_latest is not None:
            raise _fresh(self.fail_get_latest)
        return self.store.get(key), self.revisions.get(key, 0)

    async def update(self, bucket: str, key: str, value: bytes, revision: int) -> int | None:
        """write only while the key's revision is ``revision``.

        :param bucket: bucket name
        :ptype bucket: str
        :param key: cache key
        :ptype key: str
        :param value: bytes to store
        :ptype value: bytes
        :param revision: the expected current revision
        :ptype revision: int
        :return: the new revision, or None when the key changed
        :rtype: int | None
        :raises Exception: the configured write failure
        """
        if self.fail_update is not None:
            raise _fresh(self.fail_update)
        landed = self.revisions.get(key, 0) == revision
        self.updates.append((key, revision, landed))
        if not landed:
            return None
        self.store[key] = value
        return self._bump(key)


def _row(saver: ThreeTierCheckpointSaver, checkpoint_id: str) -> dict[str, Any]:
    """an L3 checkpoint row for ``checkpoint_id``, serialized the way aput stores it.

    :param saver: the saver whose serde encodes the row
    :ptype saver: ThreeTierCheckpointSaver
    :param checkpoint_id: the checkpoint's id
    :ptype checkpoint_id: str
    :return: the row as the executor returns it
    :rtype: dict[str, Any]
    """
    cp_type, cp_blob = saver.serde.dumps_typed(_checkpoint(checkpoint_id))
    _md_type, md_blob = saver.serde.dumps_typed({})
    return {
        "checkpoint_id": checkpoint_id,
        "parent_checkpoint_id": None,
        "type": cp_type,
        "checkpoint": cp_blob,
        "metadata_": md_blob,
    }


class TestAnOversizedBlobIsNotCached:
    """a blob over the cache's stated limit deletes the entry instead of attempting a doomed put."""

    async def test_the_entry_is_deleted_and_no_put_is_attempted(self, caplog: pytest.LogCaptureFixture) -> None:
        l2 = _LimitedL2Cache(limit=10)
        l2.store["t-1"] = b"older checkpoint"
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)

        with caplog.at_level(logging.WARNING):
            await saver.l2_put("t-1", "", b"x" * 11)

        assert "t-1" not in l2.store, "the older checkpoint is still cached under the key"
        assert l2.puts == []
        warnings = [r for r in caplog.records if "over the cache's value limit" in r.getMessage()]
        assert len(warnings) == 1
        assert (vars(warnings[0])["size_bytes"], vars(warnings[0])["max_value_bytes"]) == (11, 10)

    async def test_a_blob_at_the_limit_is_cached(self) -> None:
        l2 = _LimitedL2Cache(limit=10)
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)

        await saver.l2_put("t-1", "", b"x" * 10)

        assert l2.store["t-1"] == b"x" * 10

    async def test_an_unknown_limit_attempts_the_put(self) -> None:
        l2 = _LimitedL2Cache(limit=None)
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)

        await saver.l2_put("t-1", "", b"x" * 100)

        assert l2.store["t-1"] == b"x" * 100

    async def test_an_oversized_checkpoint_leaves_the_next_worker_nothing_old_to_read(self) -> None:
        """through aput: the newer checkpoint is in L3, so L2 must not still answer with the older one."""
        l2 = _LimitedL2Cache(limit=None)
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        config: RunnableConfig = {"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}}
        await saver.aput(config, _checkpoint("cp-1"), {}, {})
        assert "t-1" in l2.store

        l2.limit = 1
        await saver.aput(config, _checkpoint("cp-2"), {}, {})

        assert "t-1" not in l2.store


class TestAFailedPutDeletesTheEntry:
    """any other put failure deletes the entry too, and only a failed delete bypasses the cache."""

    async def test_the_older_checkpoint_is_deleted(self) -> None:
        l2 = _DictL2Cache()
        l2.store["t-1"] = b"older checkpoint"
        l2.fail_put = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)

        await saver.l2_put("t-1", "", b"newer checkpoint")

        assert "t-1" not in l2.store

    async def test_a_deleted_entry_does_not_take_the_thread_off_the_cache(self) -> None:
        """the delete was the fix, so the thread keeps reading L2 (a miss there, then L3)."""
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l2_cache=l2, scope=_UNSCOPED)
        await saver.l2_put("t-1", "", b"newer checkpoint")

        await saver.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})

        assert l2.gets == ["t-1"]

    async def test_a_failed_delete_reads_the_thread_from_l3(self) -> None:
        l2 = _DictL2Cache()
        l2.store["t-1"] = b"older checkpoint"
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l2_cache=l2, scope=_UNSCOPED)
        await saver.l2_put("t-1", "", b"newer checkpoint")

        await saver.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})

        assert l2.gets == [], "the thread read the older checkpoint still cached in L2"
        executor.fetch.assert_awaited_once()
        # only that thread: another still reads its cache
        await saver.aget_tuple({"configurable": {"thread_id": "t-2", "checkpoint_ns": ""}})
        assert l2.gets == ["t-2"]

    async def test_an_oversized_blob_whose_delete_fails_reads_the_thread_from_l3(self) -> None:
        l2 = _LimitedL2Cache(limit=1)
        l2.store["t-1"] = b"older checkpoint"
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        await saver.l2_put("t-1", "", b"newer checkpoint")

        await saver.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})

        assert l2.gets == []


class TestAPinnedReadDoesNotWarmTheCache:
    """the cache keys are read as "latest", so only a read of the latest checkpoint may fill them."""

    async def test_a_read_pinned_to_an_older_checkpoint_leaves_latest_cached(self) -> None:
        l2 = _RevisionDictL2Cache()
        await l2.put(_BUCKET, "t-1", b"latest checkpoint")
        l2.puts.clear()
        l1 = AsyncMock()
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l1_cache=l1, l2_cache=l2, scope=_UNSCOPED)
        pinned = _row(saver, "cp-1")

        async def _fetch(sql: str, *args: object) -> list[dict[str, Any]]:
            # the pinned read is a keyed point read of the checkpoint (threetears.core.keyed.read_row), through fetch
            return (
                [pinned] if sql.startswith('SELECT t."checkpoint_id", ') and ' FROM "checkpoints" AS t ' in sql else []
            )

        executor.fetch.side_effect = _fetch

        tup = await saver.aget_tuple(
            {"configurable": {"thread_id": "t-1", "checkpoint_ns": "", "checkpoint_id": "cp-1"}}
        )

        assert tup is not None and tup.checkpoint["id"] == "cp-1"
        assert l2.store["t-1"] == b"latest checkpoint"
        assert l2.puts == [] and l2.updates == []
        l1.put.assert_not_awaited()

    async def test_a_read_of_the_latest_checkpoint_warms_both_caches(self) -> None:
        """the counterpart: the guard stops the pinned read only, not every warm."""
        l2 = _RevisionDictL2Cache()
        l1 = AsyncMock()
        l1.get.return_value = None
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l1_cache=l1, l2_cache=l2, scope=_UNSCOPED)
        _answer_latest(executor, _row(saver, "cp-2"))

        tup = await saver.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})

        assert tup is not None and tup.checkpoint["id"] == "cp-2"
        assert saver.deserialize_checkpoint_tuple(l2.store["t-1"])["checkpoint"]["id"] == "cp-2"
        l1.put.assert_awaited_once()


class TestARefillCannotReplaceANewerCheckpoint:
    """a refill from an L3 read lands only if nothing reached the key since the revision read before it."""

    async def test_an_older_refill_landing_after_a_newer_put_leaves_the_newer_one(self) -> None:
        """the race, made deterministic: the newer put lands while the reader's query is running."""
        l2 = _RevisionDictL2Cache()
        reader_l1 = AsyncMock()
        reader_l1.get.return_value = None
        executor = _make_executor()
        writer = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        reader = ThreeTierCheckpointSaver(executor=executor, l1_cache=reader_l1, l2_cache=l2, scope=_UNSCOPED)
        config: RunnableConfig = {"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}}
        older_row = _row(reader, "cp-1")

        async def _query_then_a_newer_write_lands(*_args: object) -> dict[str, Any]:
            await writer.aput(config, _checkpoint("cp-2"), {}, {})
            return older_row

        _answer_latest(executor, _query_then_a_newer_write_lands)

        tup = await reader.aget_tuple(config)

        assert tup is not None and tup.checkpoint["id"] == "cp-1", "the reader answers with what it read"
        assert reader.deserialize_checkpoint_tuple(l2.store["t-1"])["checkpoint"]["id"] == "cp-2", (
            "the older refill replaced the newer checkpoint in L2"
        )
        reader_l1.put.assert_not_awaited()
        fresh = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        fresh_tup = await fresh.aget_tuple(config)
        assert fresh_tup is not None and fresh_tup.checkpoint["id"] == "cp-2"

    async def test_a_refill_after_a_deletion_since_the_read_writes_nothing(self) -> None:
        """a delete (a failed put's, a purge's) since the read refuses the refill too: create-if-absent would not."""
        l2 = _RevisionDictL2Cache()
        executor = _make_executor()
        reader = ThreeTierCheckpointSaver(executor=executor, l2_cache=l2, scope=_UNSCOPED)
        older_row = _row(reader, "cp-1")

        async def _query_then_the_key_is_deleted(*_args: object) -> dict[str, Any]:
            await l2.put(_BUCKET, "t-1", b"newer")
            await l2.delete(_BUCKET, "t-1")
            return older_row

        _answer_latest(executor, _query_then_the_key_is_deleted)

        await reader.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})

        assert "t-1" not in l2.store

    async def test_a_cache_that_cannot_fence_is_not_refilled_from_a_read(self) -> None:
        """without get_latest/update only aput writes L2; L1 is still warmed."""
        l2 = _DictL2Cache()
        l1 = AsyncMock()
        l1.get.return_value = None
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l1_cache=l1, l2_cache=l2, scope=_UNSCOPED)
        _answer_latest(executor, _row(saver, "cp-1"))

        await saver.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})

        assert l2.puts == [] and l2.store == {}
        l1.put.assert_awaited_once()

    async def test_an_oversized_refill_writes_nothing_and_deletes_nothing(self) -> None:
        l2 = _RevisionLimitedL2Cache(limit=1)
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l2_cache=l2, scope=_UNSCOPED)
        _answer_latest(executor, _row(saver, "cp-1"))

        await saver.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})

        assert l2.updates == [] and l2.revisions == {}


class _RevisionLimitedL2Cache(_RevisionDictL2Cache, CheckpointL2ValueLimit):
    """a fencing dict L2 with a stated value limit."""

    def __init__(self, limit: int | None) -> None:
        """start empty with ``limit`` as the stated maximum.

        :param limit: the largest value accepted, or None for unknown
        :ptype limit: int | None
        :return: nothing
        :rtype: None
        """
        super().__init__()
        self.limit = limit

    @property
    def max_value_bytes(self) -> int | None:
        """the stated limit.

        :return: the limit, or None when unknown
        :rtype: int | None
        """
        return self.limit


def _contained(site: str, exc_type: str) -> float:
    """how many errors ``contain()`` has counted at ``site``.

    :param site: the containing function's site label
    :ptype site: str
    :param exc_type: the contained exception's type name
    :ptype exc_type: str
    :return: the count so far
    :rtype: float
    """
    labels = {"site": f"threetears.langgraph.checkpoint:ThreeTierCheckpointSaver.{site}", "exc_type": exc_type}
    return REGISTRY.get_sample_value("contained_errors_total", labels) or 0.0


class TestAFencedCacheThatFails:
    """a fenced cache's failed revision read or failed refill degrades; neither fails the read."""

    _CONFIG: RunnableConfig = {"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}}

    async def test_a_failed_revision_read_is_answered_from_l3_and_counted(self) -> None:
        l2 = _RevisionDictL2Cache()
        assert isinstance(l2, CheckpointL2RevisionCache), "the double must reach the fenced branch"
        l2.fail_get_latest = RuntimeError("nats: timeout")
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l2_cache=l2, scope=_UNSCOPED)
        _answer_latest(executor, _row(saver, "cp-1"))
        before = _contained("_l2_read_with_revision", "CheckpointCacheError")

        tup = await saver.aget_tuple(self._CONFIG)

        assert tup is not None and tup.checkpoint["id"] == "cp-1", "the durable store answered"
        assert _contained("_l2_read_with_revision", "CheckpointCacheError") - before == 1
        assert l2.updates == [], "no revision was read, so nothing is refilled"

    async def test_a_failed_refill_still_answers_and_still_warms_l1(self) -> None:
        l2 = _RevisionDictL2Cache()
        assert isinstance(l2, CheckpointL2RevisionCache), "the double must reach the fenced branch"
        l2.fail_update = RuntimeError("nats: timeout")
        l1 = AsyncMock()
        l1.get.return_value = None
        executor = _make_executor()
        saver = ThreeTierCheckpointSaver(executor=executor, l1_cache=l1, l2_cache=l2, scope=_UNSCOPED)
        _answer_latest(executor, _row(saver, "cp-1"))
        before = _contained("_refill_l2", "RuntimeError")

        tup = await saver.aget_tuple(self._CONFIG)

        assert tup is not None and tup.checkpoint["id"] == "cp-1"
        assert _contained("_refill_l2", "RuntimeError") - before == 1
        assert l2.store == {}
        l1.put.assert_awaited_once()


class TestAWriteBypassLiftsWhenTheKeyIsWrittenAgain:
    """an outage's bypass ends with the next write that lands; a purge's bypass does not."""

    _CONFIG: RunnableConfig = {"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}}

    async def test_an_outage_bypasses_the_key_and_the_next_landed_put_lifts_it(self) -> None:
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        await saver.l2_put("t-1", "", b"cp-1")
        await saver.aget_tuple(self._CONFIG)
        assert l2.gets == [], "during the outage the key is read from L3"

        l2.fail_put = l2.fail_delete = None
        await saver.l2_put("t-1", "", b"cp-2")
        await saver.aget_tuple(self._CONFIG)

        assert l2.gets == ["t-1"], "the key holds the newest checkpoint again, so it is read from cache"

    async def test_a_landed_delete_lifts_it_too(self) -> None:
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        await saver.l2_put("t-1", "", b"cp-1")

        l2.fail_delete = None
        await saver.l2_put("t-1", "", b"cp-2")
        await saver.aget_tuple(self._CONFIG)

        assert l2.gets == ["t-1"]

    async def test_a_landed_l2_delete_lifts_it(self) -> None:
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        await saver.l2_put("t-1", "", b"cp-1")

        l2.fail_delete = None
        await saver.l2_delete("t-1", "")
        await saver.aget_tuple(self._CONFIG)

        assert l2.gets == ["t-1"], "the key holds nothing older now, so it is read from cache again"

    async def test_the_bypass_is_per_namespace(self) -> None:
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        await saver.l2_put("t-1", "sub", b"cp-1")

        await saver.aget_tuple(self._CONFIG)

        assert l2.gets == ["t-1"], "the root namespace was never bypassed"

    async def test_a_purge_bypass_survives_a_landed_put(self) -> None:
        l2 = _DictL2Cache()
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        with pytest.raises(CheckpointPurgeIncompleteError):
            await saver.adelete_thread("t-1")

        l2.fail_delete = None
        await saver.l2_put("t-1", "", b"written after the purge")
        await saver.aget_tuple(self._CONFIG)

        assert l2.gets == [], "an erased thread is read from L3 until a purge of it succeeds"

    async def test_the_write_bypass_is_bounded_oldest_first(self, caplog: pytest.LogCaptureFixture) -> None:
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        limit = 4096  # the bound the saver documents; the full count runs, so the real bound is what is tested
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)

        with caplog.at_level(logging.WARNING):
            for n in range(limit + 1):
                await saver.l2_put(f"t-{n}", "", b"cp")

        full = [r for r in caplog.records if "write bypass is full" in r.getMessage()]
        assert len(full) == 1 and vars(full[0])["l2_key"] == "t-0" and vars(full[0])["limit"] == limit
        await saver.aget_tuple({"configurable": {"thread_id": "t-0", "checkpoint_ns": ""}})
        await saver.aget_tuple({"configurable": {"thread_id": f"t-{limit}", "checkpoint_ns": ""}})
        assert l2.gets == ["t-0"], "the oldest key was dropped from the bypass; the newest is still on it"

    async def test_a_key_bypassed_again_moves_to_the_newest_end_held_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        limit = 4096
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)

        with caplog.at_level(logging.WARNING):
            for n in range(limit):
                await saver.l2_put(f"t-{n}", "", b"cp")
            await saver.l2_put("t-0", "", b"cp")  # again: newest now, and still one entry
            await saver.l2_put(f"t-{limit}", "", b"cp")

        full = [r for r in caplog.records if "write bypass is full" in r.getMessage()]
        assert [vars(r)["l2_key"] for r in full] == ["t-1"], "t-0 moved to the newest end, so t-1 is the oldest"
        await saver.aget_tuple({"configurable": {"thread_id": "t-0", "checkpoint_ns": ""}})
        await saver.aget_tuple({"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}})
        assert l2.gets == ["t-1"]

    async def test_the_bypass_keeps_every_key_oldest_first_through_lifts_and_drops(self) -> None:
        """across chunk merges, lifts and drops the bypass holds exactly what an oldest-first set would."""
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
        expected: list[str] = []  # the model: test-local, oldest first

        for n in range(5000):
            thread = f"t-{(n * 7919) % 4500}"
            if n % 5 == 4:
                l2.fail_put = None  # this write lands, lifting its key
                await saver.l2_put(thread, "", b"cp")
                l2.fail_put = RuntimeError("nats: timeout")
                key = saver.l2_key(thread, "")
                expected = [k for k in expected if k != key]
                continue
            await saver.l2_put(thread, "", b"cp")
            key = saver.l2_key(thread, "")
            expected = [*(k for k in expected if k != key), key][-4096:]
            if n % 997 == 0:
                assert saver.l2_write_bypass == tuple(expected)
        assert saver.l2_write_bypass == tuple(expected)

    @pytest.mark.loop_timing
    async def test_failed_writes_and_checks_cost_the_same_with_a_full_bypass_as_with_an_empty_one(self) -> None:
        """the speed budget: 4096 keys through repeated failed writes, each a write and a read check.

        Timed against the same writes and reads cycling over 8 keys, on the same machine in the same run, so the
        ratio is what the bypass's size costs. A bypass whose write or check walks every key (the one-key-per-chunk
        tuple, 1.74 s for 12,288 failed writes) runs far past it; O(log keys) chunks stay within it.
        """

        async def run(keys: int) -> float:
            l2 = _DictL2Cache()
            l2.fail_put = RuntimeError("nats: timeout")
            l2.fail_delete = RuntimeError("nats: timeout")
            saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)
            started = time.perf_counter()
            for n in range(3 * 4096):
                thread = f"t-{n % keys}"
                await saver.l2_put(thread, "", b"cp")
                await saver.aget_tuple({"configurable": {"thread_id": thread, "checkpoint_ns": ""}})
            return time.perf_counter() - started

        # the failure logs are not what is timed: each failed write logs two WARNINGs with tracebacks
        logging.disable(logging.CRITICAL)
        try:
            small = min([await run(8) for _ in range(2)])
            full = min([await run(4096) for _ in range(2)])
        finally:
            logging.disable(logging.NOTSET)
        assert full < 2 * small, f"{full:.3f}s with 4096 keys bypassed against {small:.3f}s with 8"

    async def test_a_reused_failure_does_not_grow_its_traceback(self) -> None:
        l2 = _DictL2Cache()
        l2.fail_put = RuntimeError("nats: timeout")
        l2.fail_delete = RuntimeError("nats: timeout")
        saver = ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=l2, scope=_UNSCOPED)

        for n in range(50):
            await saver.l2_put(f"t-{n}", "", b"cp")

        assert l2.fail_put.__traceback__ is None, "the stored failure is never raised itself"


class TestACacheThatCannotFence:
    """a cache without the revision protocol is never refilled from a read, and the saver says so once."""

    def test_the_saver_says_so_once_when_it_is_built(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO):
            ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=_DictL2Cache(), scope=_UNSCOPED)

        said = [r for r in caplog.records if "cannot fence a refill" in r.getMessage()]
        assert len(said) == 1 and vars(said[0])["l2_cache"] == "_DictL2Cache"

    def test_a_cache_that_can_fence_is_not_mentioned(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO):
            ThreeTierCheckpointSaver(executor=_make_executor(), l2_cache=_RevisionDictL2Cache(), scope=_UNSCOPED)

        assert not [r for r in caplog.records if "cannot fence a refill" in r.getMessage()]
